"""Phone 工具组定义：按需经 load_tools 解锁，零前缀缓存污染。"""
from __future__ import annotations

import difflib
import json
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from core.common.file_io import run_file_io
from plugins.ledger.contract import (
    ARTIFACT_IMPORT,
    AttachmentKind,
    ContentPart,
    Input,
    Message,
    Output,
    ToolCall,
    json_value,
)
from plugins.tools.contract import CallSource, Result
from plugins.turn_projection.contract import TurnProjection

from .bridge import PhoneBridge, PhoneNodeError
from .contract import PhoneActionKind, PhoneApp, PhoneDisplayTarget, PhoneScreenSnapshot
from .events import (
    PhoneEventStore,
    PhoneSubscriptionRule,
    QueryAdapter,
)
from .pipeline import (
    BUILTIN_DIGEST_ID,
    BUILTIN_WATCH_SESSIONS_ID,
    FILTERED_VIEW_ID,
    ModuleRole,
    ModuleRuntime,
    StreamPipeline,
    normalize_input_adapters,
)
from .safety import format_screen_snapshot


class PhoneDevicesInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


_OBSERVE_DISPLAY_DOC = (
    '目标屏幕："auto"（默认：手机已开启后台虚拟屏时走后台，未开启虚拟屏时自动走前台）、'
    '"background"（强制后台虚拟屏，不可用时报错不降级）、'
    '"foreground"（显式观察亮屏主屏，熄屏时报错不主动亮屏；亮屏锁屏时可观察并标注锁屏状态）。'
)

_ACTION_DISPLAY_DOC = (
    '目标屏幕："auto"（默认：手机已开启后台虚拟屏时走后台，未开启虚拟屏时自动走前台）、'
    '"background"（强制后台虚拟屏，不可用时报错不降级）、'
    '"foreground"（显式操控亮屏主屏，熄屏或锁屏时均报错，不主动亮屏或解锁）。'
)


class PhoneObserveInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    device_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        description="目标手机设备 ID；仅一台手机在线时可省略。",
    )
    display: PhoneDisplayTarget = Field(default="auto", description=_OBSERVE_DISPLAY_DOC)
    include_screenshot: bool = Field(
        default=False,
        description="强制附上截图。默认不需要：界面读不到控件文字时会自动附图，只有要看颜色、图片、布局等视觉细节时才设 true。",
    )
    timeout_ms: int = Field(default=20_000, ge=100, le=110_000)


_ACTION_DOC = (
    "动作类型：launch_app（在目标屏启动应用）、tap（按 target 点击，界面读不到控件时才用 x/y）、"
    "type_text（设置输入框全文，覆盖原有内容，无需先清空；需检查返回结果与字段内容）、"
    "clear_text、scroll（up/down/left/right）、swipe、press_key（前台额外支持 HOME/RECENTS/NOTIFICATIONS/QUICK_SETTINGS）、back、"
    "open_link、share_text、wait、hand_to_user（将后台虚拟屏应用移交手机主屏幕）、"
    "resume_from_user（用户完成主屏幕操作后收回后台虚拟屏继续）。"
)


class _StepFields(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    app: str | None = Field(
        default=None, min_length=1, max_length=100,
        description="launch_app 的目标：应用显示名（如 \"支付宝\"、\"Clash\"）或包名；不必先查包名。",
    )
    package_name: str | None = Field(default=None, min_length=1, max_length=256)
    target: str | None = Field(
        default=None, min_length=1, max_length=200,
        description=(
            '要操作的元素：快照里的 "@12"（同一控件跨快照不变，可直接沿用）、可见文字如 "我的"'
            '（忽略大小写的子串匹配；两端再加一层引号则精确匹配）、或 "id=search_box"（resource-id）。'
            "tap / type_text / clear_text / scroll 可用；匹配到多个时会列出候选。"
        ),
    )
    node_id: int | None = Field(default=None, ge=1, description="旧写法，等同 target=\"@node_id\"。")
    x: int | None = Field(default=None, ge=0, le=10_000)
    y: int | None = Field(default=None, ge=0, le=10_000)
    end_x: int | None = Field(default=None, ge=0, le=10_000)
    end_y: int | None = Field(default=None, ge=0, le=10_000)
    duration_ms: int = Field(default=300, ge=10, le=10_000)
    text: str | None = Field(default=None, max_length=16_384)
    direction: Literal["up", "down", "left", "right"] | None = None
    key_code: str | None = Field(default=None, min_length=1, max_length=64)
    uri: str | None = Field(default=None, min_length=1, max_length=4096)
    wait_for: str | None = Field(
        default=None, min_length=1, max_length=100,
        description="动作后等待界面出现含这段文字的元素（最多约 8 秒），用于加载慢的页面；出现即返回。",
    )



class PhoneStepInput(_StepFields):
    action: PhoneActionKind = Field(description=_ACTION_DOC)

    @model_validator(mode="after")
    def _validate_step(self) -> PhoneStepInput:
        _check_action_fields(self, self.action)
        return self


class PhoneActionInput(_StepFields):
    description: str = Field(
        min_length=1,
        max_length=60,
        description="简短中文说明本步操作，例如：在后台虚拟屏打开微信、点击搜索框。",
    )
    action: PhoneActionKind | None = Field(default=None, description=_ACTION_DOC)
    steps: list[PhoneStepInput] | None = Field(
        default=None, min_length=1, max_length=10,
        description=(
            "一次顺序执行多步（与 action 二选一），如 打开应用→点搜索→输入。任一步失败即停下，"
            "返回失败原因与当时的界面；只返回最后一步的快照。下一步依赖本步结果才能决定时不要合并。"
        ),
    )
    device_id: str | None = Field(default=None, min_length=1, max_length=128)
    display: PhoneDisplayTarget = Field(default="auto", description=_ACTION_DISPLAY_DOC)
    snapshot_ref: str | None = Field(default=None, min_length=1, max_length=128, description="已不需要，可省略。")
    reason: str | None = Field(default=None, min_length=1, max_length=500)
    include_screenshot: bool = Field(
        default=False,
        description="强制附上截图。默认不需要：界面读不到控件文字或动作后界面没变化时会自动附图。",
    )
    timeout_ms: int = Field(default=30_000, ge=100, le=110_000)

    @model_validator(mode="after")
    def _validate_request(self) -> PhoneActionInput:
        if (self.action is None) == (self.steps is None):
            raise ValueError("action 与 steps 必须且只能提供一个")
        stray = sorted(self.model_fields_set & set(_StepFields.model_fields)) if self.steps is not None else []
        if stray:
            raise ValueError(f"使用 steps 时 {', '.join(stray)} 要写进各步里，不能放在顶层")
        if self.action is not None:
            _check_action_fields(self, self.action)
        if self.action == "hand_to_user" and not self.reason:
            raise ValueError("hand_to_user 必须提供 reason 说明移交原因")
        for index, step in enumerate(self.steps or (), start=1):
            if step.action in ("hand_to_user", "resume_from_user"):
                raise ValueError(f"第 {index} 步：{step.action} 需单独调用，不能放进 steps")
        return self


def _check_action_fields(step: _StepFields, act: PhoneActionKind) -> None:
    if step.target is not None and step.node_id is not None:
        raise ValueError("target 与 node_id 只能二选一")
    if step.app is not None and step.package_name is not None:
        raise ValueError("app 与 package_name 只能二选一")
    if step.target is not None:
        _ = parse_target(step.target)
    if act == "launch_app" and not (step.app or step.package_name):
        raise ValueError("launch_app 必须提供 app（应用名或包名）")
    if act == "tap" and step.target is None and step.node_id is None and (step.x is None or step.y is None):
        raise ValueError("tap 必须提供 target，或在界面读不到控件时同时提供 (x, y) 坐标")
    if act == "type_text" and (step.text is None or step.text == ""):
        raise ValueError("type_text 必须提供非空 text")
    if act == "scroll" and step.direction is None:
        raise ValueError("scroll 必须提供 direction (up/down/left/right)")
    if act == "swipe" and any(v is None for v in (step.x, step.y, step.end_x, step.end_y)):
        raise ValueError("swipe 必须提供起点 (x, y) 与终点 (end_x, end_y)")
    if act == "press_key" and not step.key_code:
        raise ValueError("press_key 必须提供 key_code")
    if act == "open_link" and not step.uri:
        raise ValueError("open_link 必须提供 uri")
    if act == "share_text" and (not (step.package_name or step.app) or not step.text):
        raise ValueError("share_text 必须同时提供目标应用（app 或 package_name）与 text")


def resolve_app(apps: Sequence[PhoneApp], query: str) -> str:
    """按显示名或包名找唯一应用：精确 > 前缀 > 包含；找不到或不唯一时给出候选。"""
    wanted = query.strip().casefold()
    by_package = [app for app in apps if app.package.casefold() == wanted]
    if by_package:
        return by_package[0].package
    for rule in (
        lambda label: label == wanted,
        lambda label: label.startswith(wanted),
        lambda label: wanted in label,
    ):
        hits = [app for app in apps if rule(app.label.casefold())]
        if len(hits) == 1:
            return hits[0].package
        if len(hits) > 1:
            listed = "；".join(f"{app.label}（{app.package}）" for app in hits[:8])
            raise ValueError(f"\"{query}\" 匹配到多个应用：{listed}，请写全名或包名")
    if "." in wanted and " " not in wanted:
        return query.strip()
    close = difflib.get_close_matches(wanted, [app.label.casefold() for app in apps], n=5, cutoff=0.4)
    names = [app.label for app in apps if app.label.casefold() in close]
    hint = f"；相近的有：{'、'.join(names)}" if names else "；可用 phone_devices 查看已装应用"
    raise ValueError(f"手机上没有名为 \"{query}\" 的应用{hint}")


def format_apps(apps: Sequence[PhoneApp]) -> str:
    return "、".join(app.label for app in sorted(apps, key=lambda app: app.label.casefold()))


def parse_target(target: str) -> dict[str, object]:
    """把 target 写法转成端侧线格式：@编号走 node_id，其余走语义 selector。"""
    raw = target.strip()
    if raw.startswith("@") and raw[1:].isdigit() and int(raw[1:]) > 0:
        return {"node_id": int(raw[1:])}
    if raw.startswith("id="):
        resource_id = raw[3:].strip()
        if not resource_id:
            raise ValueError("id= 后面需要资源名")
        return {"selector": {"resource_id": resource_id}}
    text = raw[5:].strip() if raw.startswith("text=") else raw
    exact = len(text) >= 2 and text[0] == text[-1] and text[0] in ("\"", "'")
    if exact:
        text = text[1:-1]
    if not text:
        raise ValueError("target 不能为空")
    return {"selector": {"text": text, "exact": exact}}


def extract_turn_identity(
    source: CallSource | None, projection: TurnProjection
) -> dict[str, str]:
    """提取已提交 Message 的稳定 Turn 身份，供 Turn 闭合自动释放虚拟屏。"""
    if source is None:
        raise ValueError("Phone 工具只能由已提交 Message 调用")
    target = _call_message(source)
    turns = projection.project(source.messages, target.source)
    matched = [
        turn for turn in turns if turn.status == "open" and target.message_id in turn.message_ids
    ]
    if len(matched) != 1:
        raise ValueError("Phone ToolCall 不属于唯一 open Turn")
    by_id = {message.message_id: message for message in source.messages}
    inputs = [
        message
        for message in (by_id[item] for item in matched[0].message_ids)
        if isinstance(message.body, Input) and message.seq <= target.seq
    ]
    if not inputs:
        raise ValueError("Phone Turn 缺少前置 Input")
    return {
        "session_id": target.session_id,
        "source": target.source,
        "turn_input_id": inputs[0].message_id,
    }


def _call_message(source: CallSource) -> Message:
    target = next(
        (message for message in source.messages if message.message_id == source.call_ref.message_id),
        None,
    )
    if target is None or not isinstance(target.body, Output):
        raise ValueError("Phone CallRef 缺少 Output")
    if source.call_ref.part_index >= len(target.body.parts):
        raise ValueError("Phone CallRef 超出 Output")
    if not isinstance(target.body.parts[source.call_ref.part_index], ToolCall):
        raise ValueError("Phone CallRef 不指向 ToolCall")
    if target.seq != source.messages[-1].seq:
        raise ValueError("Phone CallRef 不是 source 前缀末端")
    return target


async def snapshot_to_parts(
    ctx,
    snapshot: PhoneScreenSnapshot,
    *,
    prefix_text: str = "",
) -> tuple[ContentPart, ...]:
    text = format_screen_snapshot(snapshot)
    if prefix_text:
        text = f"{prefix_text}\n\n{text}"
    parts: list[ContentPart] = [ContentPart("text", text)]
    if snapshot.screenshot_png:
        with TemporaryDirectory(prefix="akashic-phone-image-") as folder:
            path = Path(folder) / "phone_screen.png"
            raw = snapshot.screenshot_png
            _ = await run_file_io(lambda: path.write_bytes(raw))
            ref = await ctx.require(ARTIFACT_IMPORT).import_source(str(path), AttachmentKind.IMAGE)
        if ref.kind is not AttachmentKind.IMAGE:
            raise ValueError("Phone 截图返回的附件类型不是 IMAGE")
        parts.append(ContentPart("artifact_ref", ref.artifact_id))
    return tuple(parts)


class PhoneDevicesTool:
    """列出当前通过无线调试/Shell Bridge 连入的在线手机设备。"""

    idempotent = True

    def __init__(self, bridge: PhoneBridge) -> None:
        self._bridge = bridge

    async def prepare(
        self, arguments: Mapping[str, object], source: CallSource | None = None
    ) -> Mapping[str, object] | str:
        _ = source
        try:
            return PhoneDevicesInput.model_validate(json_value(arguments)).model_dump(mode="json")
        except ValidationError as error:
            return str(error)

    async def invoke(self, key: str, arguments: Mapping[str, object]) -> Result:
        _ = (key, arguments)
        devices = self._bridge.list_devices()
        if not devices:
            return Result(
                "success",
                (
                    ContentPart(
                        "text",
                        "当前没有在线的 Android 手机端侧设备（0 devices online）。"
                        "请确认手机上的 Akashic Shell 已连接服务器并完成无线调试后台控制配对。",
                    ),
                ),
            )
        lines = [f"Online Android Devices ({len(devices)}):"]
        app_lines: list[str] = []
        for dev in devices:
            vd = f"#{dev.virtual_display_id}" if dev.virtual_display_id is not None else "lazy (not created yet)"
            focus_info = (
                "own_focus=true, steal_top_focus_disabled=true"
                if dev.own_focus and dev.steal_top_focus_disabled
                else f"own_focus={dev.own_focus}, steal_top_focus_disabled={dev.steal_top_focus_disabled}"
            )
            pkgs = ", ".join(dev.active_packages) if dev.active_packages else "none"
            fg_info = ""
            if dev.supports_foreground:
                if dev.main_screen_interactive is False:
                    screen_state = "off"
                elif dev.main_screen_locked is True:
                    screen_state = "on/locked"
                elif dev.main_screen_interactive is True and dev.main_screen_locked is False:
                    screen_state = "on/unlocked"
                elif dev.main_screen_interactive is True:
                    screen_state = "on"
                else:
                    screen_state = "unknown"
                if dev.main_foreground_package:
                    screen_state += f" ({dev.main_foreground_package})"
                fg_info = (
                    f" | default_target={dev.default_display_target}"
                    f" | foreground_allowed={str(dev.foreground_allowed).lower()}"
                    f" | main_screen={screen_state}"
                )
            line = (
                f"- device_id={dev.device_id!r} ({dev.device_name}, {dev.model}, Android SDK {dev.sdk_int}, "
                f"Shell {dev.shell_version}) | mode={dev.display_mode} | virtual_display={vd} ({focus_info}) | "
                f"pip={dev.pip_state} | active_packages=[{pkgs}]{fg_info}"
            )
            if dev.takeover_reason:
                line += f" | TAKEOVER_PENDING={dev.takeover_reason!r}"
            lines.append(line)
            if self._bridge.supports_apps(dev.device_id):
                try:
                    apps = await self._bridge.launcher_apps(dev.device_id, refresh=True)
                except PhoneNodeError as error:
                    app_lines.append(f"{dev.device_id} 已装应用：暂时读不到（{error}）")
                else:
                    app_lines.append(
                        f"{dev.device_id} 已装应用（{len(apps)} 个，launch_app 直接写 app=显示名）：{format_apps(apps)}"
                    )
        return Result("success", (ContentPart("text", "\n".join([*lines, *app_lines])),))

    async def query(self, key: str) -> Result | None:
        _ = key
        return None


class PhoneEventsInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=False)
    action: Literal[
        "recent_events",
        "app_sessions",
        "current_state",
        "curated",
        "digest",
        "watch_events",
        "raw_range",
    ] = Field(
        default="recent_events",
        description=(
            "recent_events（查询最近原始事件）、app_sessions（前台应用会话时长）、current_state（最近一次前台/媒体/设备状态）、"
            "curated（读取已落库保存的过滤/投影事件，未过滤或未落库的新增尾部事件自动回退返回原始 event）、"
            "digest（经已启用 Filter+Adapter 实时降噪压缩后的 Agent 专用视图，附 source_event_ids 血缘）、"
            "watch_events（只读预览 Watch 宽类型事件产出，不投递）、"
            "raw_range（按 start_id/end_id 或 event_ids 回查原始流原文）"
        ),
    )
    adapter: QueryAdapter | None = Field(
        default=None,
        description="按采集适配器过滤：notification / foreground / appops / media / device / interaction（交互流）",
    )
    package_name: str | None = Field(default=None, min_length=1, max_length=256)
    device_id: str | None = Field(default=None, min_length=1, max_length=128)
    since_hours: float = Field(default=24.0, gt=0, le=720.0)
    limit: int = Field(default=30, ge=1, le=100)
    view_id: str | None = Field(
        default=None,
        min_length=2,
        max_length=64,
        description="curated 读取的落库视图 ID（默认 'filtered'，也可填已落库的 Adapter ID 如 'builtin.session_digest'）",
    )
    auto_materialize: bool = Field(
        default=False,
        description="curated：是否在读取前顺带把增量原始事件落库同步到 curated_events（默认 false，未落库部分自动回退原始流）",
    )
    view_adapter: str | None = Field(
        default=None,
        min_length=2,
        max_length=64,
        description="digest / watch_events 使用的投影 Adapter ID（默认 builtin.session_digest / builtin.watch_sessions）",
    )
    filter_ids: list[str] | None = Field(
        default=None,
        description="可选：显式指定要运行的 Filter ID 列表；省略则按 order 运行全部已启用的 Filter",
    )
    start_id: int | None = Field(default=None, ge=1, description="raw_range：起始原始事件自增 id（含）")
    end_id: int | None = Field(default=None, ge=1, description="raw_range：结束原始事件自增 id（含）")
    event_ids: list[int] | None = Field(default=None, description="raw_range：显式指定原始事件自增 id 列表（最多 200 个）")
    before_ts_ms: int | None = Field(
        default=None,
        ge=1,
        description="digest / watch_events 向前翻页：仅查询 ts_ms <= before_ts_ms（配合 before_id 时严格早于该复合游标）的事件，可传上次返回的 coverage.next_before_ts_ms",
    )
    before_id: int | None = Field(
        default=None,
        ge=1,
        description="digest / watch_events 同毫秒向前翻页复合游标，配合 before_ts_ms 使用（传上次返回的 coverage.next_before_id）",
    )
    max_events: int | None = Field(
        default=None,
        ge=1,
        le=50_000,
        description="digest / watch_events 单次读取的原始事件上限（默认 15000，按最新优先截取）",
    )


class DeviceSubscribeInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=False)
    action: Literal["list", "upsert", "remove", "enable", "disable"] = Field(
        description="list（查看规则）、upsert（新增或覆盖规则并立即下发手机）、remove（删除规则）、enable/disable（启停规则）"
    )
    rule_id: str | None = Field(default=None, min_length=1, max_length=100, description="remove / enable / disable 时必填；upsert 时可写在 rule.id")
    rule: PhoneSubscriptionRule | None = Field(default=None, description="upsert 时的完整订阅规则对象（支持 package 通配/白名单、exclude_packages 黑名单以及 match.title_regex/text_regex）")
    ttl_seconds: int | None = Field(default=None, ge=60, le=30 * 86_400, description="可选：给 upsert 规则设置有效期（秒），到期自动失效")

    @model_validator(mode="after")
    def _validate_subscribe(self) -> DeviceSubscribeInput:
        if self.action == "upsert" and self.rule is None:
            raise ValueError("upsert 必须提供 rule 对象")
        if self.action in ("remove", "enable", "disable") and not self.rule_id:
            raise ValueError(f"{self.action} 必须提供 rule_id")
        return self


class PhoneEventsTool:
    """按需只读查询手机端侧原始事件流、降噪 Agent 视图、Watch 预览与最新状态。"""

    idempotent = True

    def __init__(self, store: PhoneEventStore, pipeline: StreamPipeline | None = None) -> None:
        self._store = store
        self._pipeline = pipeline

    async def prepare(
        self, arguments: Mapping[str, object], source: CallSource | None = None
    ) -> Mapping[str, object] | str:
        _ = source
        try:
            return PhoneEventsInput.model_validate(json_value(arguments)).model_dump(mode="json")
        except ValidationError as error:
            return str(error)

    async def invoke(self, key: str, arguments: Mapping[str, object]) -> Result:
        _ = key
        action = str(arguments.get("action") or "recent_events")
        raw_since = arguments.get("since_hours")
        since_hours = float(raw_since) if isinstance(raw_since, (int, float)) and not isinstance(raw_since, bool) else 24.0
        raw_limit = arguments.get("limit")
        limit = raw_limit if isinstance(raw_limit, int) and not isinstance(raw_limit, bool) else 30
        adapter_arg = arguments.get("adapter")
        adapter = adapter_arg if isinstance(adapter_arg, str) else None
        pkg_arg = arguments.get("package_name")
        package_name = pkg_arg if isinstance(pkg_arg, str) else None
        dev_arg = arguments.get("device_id")
        device_id = dev_arg if isinstance(dev_arg, str) else None
        view_arg = arguments.get("view_adapter")
        view_adapter = view_arg if isinstance(view_arg, str) else None
        raw_fids = arguments.get("filter_ids")
        filter_ids = [str(x) for x in raw_fids] if isinstance(raw_fids, list) else None

        if action == "recent_events":
            data: Mapping[str, object] = await run_file_io(
                lambda: self._store.query_recent_events(
                    adapter=adapter,
                    package_name=package_name,
                    device_id=device_id,
                    since_hours=since_hours,
                    limit=limit,
                )
            )
        elif action == "app_sessions":
            data = await run_file_io(
                lambda: self._store.query_app_sessions(
                    package_name=package_name,
                    device_id=device_id,
                    since_hours=since_hours,
                    limit=limit,
                )
            )
        elif action == "raw_range":
            raw_start = arguments.get("start_id")
            start_id = raw_start if isinstance(raw_start, int) and not isinstance(raw_start, bool) else None
            raw_end = arguments.get("end_id")
            end_id = raw_end if isinstance(raw_end, int) and not isinstance(raw_end, bool) else None
            raw_eids = arguments.get("event_ids")
            event_ids = (
                [int(x) for x in raw_eids if isinstance(x, int) and not isinstance(x, bool)]
                if isinstance(raw_eids, list)
                else None
            )
            data = await run_file_io(
                lambda: self._store.query_raw_range(
                    start_id=start_id,
                    end_id=end_id,
                    event_ids=event_ids,
                    adapter=adapter,
                    package_name=package_name,
                    device_id=device_id,
                    limit=limit,
                )
            )
        elif action == "curated":
            if self._pipeline is None:
                return Result("error", (ContentPart("text", "当前实例未初始化流式降噪管线"),))
            view_id_arg = arguments.get("view_id")
            target_view = view_id_arg if isinstance(view_id_arg, str) else FILTERED_VIEW_ID
            auto_mat = bool(arguments.get("auto_materialize", False))
            pipeline = self._pipeline
            data = await run_file_io(
                lambda: pipeline.read_curated(
                    self._store,
                    view_id=target_view,
                    adapter=adapter,
                    package_name=package_name,
                    device_id=device_id,
                    since_hours=since_hours,
                    limit=limit,
                    auto_materialize=auto_mat,
                )
            )
        elif action in ("digest", "watch_events"):
            if self._pipeline is None:
                return Result("error", (ContentPart("text", "当前实例未初始化流式降噪管线"),))
            target_adapter = view_adapter or (
                BUILTIN_WATCH_SESSIONS_ID if action == "watch_events" else BUILTIN_DIGEST_ID
            )
            pipeline = self._pipeline

            raw_before = arguments.get("before_ts_ms")
            before_ts_ms = raw_before if isinstance(raw_before, int) and not isinstance(raw_before, bool) else None
            raw_before_id = arguments.get("before_id")
            before_id = raw_before_id if isinstance(raw_before_id, int) and not isinstance(raw_before_id, bool) else None
            raw_max = arguments.get("max_events")
            max_events = raw_max if isinstance(raw_max, int) and not isinstance(raw_max, bool) else 15_000

            def _run_view() -> dict[str, object]:
                target_meta = pipeline.get_module(target_adapter)
                if target_meta is None or target_meta.role != "adapter":
                    return {"ok": False, "error": f"未找到 adapter {target_adapter!r}"}
                subscribed = target_meta.resolved_input_adapters()
                if adapter is not None:
                    if adapter not in subscribed:
                        return {
                            "ok": False,
                            "error": (
                                f"adapter {target_adapter!r} 订阅的是 {list(subscribed)}，"
                                f"不支持传入未订阅的 adapter={adapter!r}"
                            ),
                        }
                    view_adapters: tuple[str, ...] = (adapter,)
                else:
                    view_adapters = subscribed
                raw, coverage = self._store.query_stream_window(
                    adapters=view_adapters,
                    package_name=package_name,
                    device_id=device_id,
                    since_hours=since_hours,
                    until_ms=before_ts_ms,
                    before_id=before_id,
                    max_events=max_events,
                )
                return pipeline.run_view(
                    raw,
                    adapter_id=target_adapter,
                    adapter_meta=target_meta,
                    filter_ids=filter_ids,
                    tz_name=self._store.tz.key,
                    window_hours=since_hours,
                    coverage=coverage,
                )

            data = await run_file_io(_run_view)
        else:
            data = await run_file_io(
                lambda: self._store.query_current_state(
                    device_id=device_id,
                )
            )
        ok = data.get("ok", True) is not False
        return Result(
            "success" if ok else "error",
            (ContentPart("text", json.dumps(data, ensure_ascii=False, indent=2)),),
        )

    async def query(self, key: str) -> Result | None:
        _ = key
        return None


class PhonePipelineInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=False)

    action: Literal[
        "list",
        "test",
        "save",
        "show",
        "history",
        "configure",
        "remove",
        "materialize",
        "storage",
        "dispatch_watch",
    ] = Field(
        description=(
            "list（列出全部内置与自定义 Filter/Adapter）、"
            "test（用真实历史原始流在隔离进程试跑 code，返回压缩比与样例）、"
            "save（先试跑通过再保存为新版本并生效）、"
            "show（查看源码）、history（版本历史）、"
            "configure（启停 enabled、调优先级 order、切换 emit_to_watch 或回滚 version）、"
            "remove（删除自定义模块）、"
            "materialize（将过滤后事件或指定 Adapter 产出持久化落库到 curated_events，支持增量与 rebuild）、"
            "storage（查看原始流与 curated_events 落库统计和水位线）、"
            "dispatch_watch（将 watch_event Adapter 产出投递到 Watch，支持 dry_run 预览）"
        )
    )
    module_id: str | None = Field(
        default=None,
        min_length=2,
        max_length=64,
        description="模块 ID（save/show/history/configure/remove/dispatch_watch 必填；自定义不能以 builtin. 开头）",
    )
    view_id: str | None = Field(
        default=None,
        min_length=2,
        max_length=64,
        description="materialize 目标视图 ID（默认 'filtered' 保存过滤后事件；也可填 Adapter ID 如 'builtin.session_digest'）",
    )
    rebuild: bool = Field(
        default=False,
        description="materialize：是否清空旧落库并按 since_hours 全量重算（默认 false 走增量水位线）",
    )
    role: ModuleRole | None = Field(
        default=None,
        description="test/save 必填：filter（Raw->Raw'）或 adapter（Raw'->Typed）",
    )
    runtime: ModuleRuntime | None = Field(
        default=None,
        description="test/save 可选：python（默认；更新已有模块省略时沿用原 runtime）或 shell（类似 feed 脚本，最后一行打印 JSON，可用 $PHONE_EVENTS_INPUT / $PHONE_EVENTS_DB）",
    )
    code: str | None = Field(
        default=None,
        description="test/save 必填：完整 Python 模块源码或 Shell 脚本内容",
    )
    order: int | None = Field(default=None, ge=0, le=10_000, description="执行顺序，越小越先执行（默认 200）")
    output_kind: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        description="adapter 输出类型：session_digest / watch_event / 任意自定义类型（如 habit_trace）",
    )
    auto_materialize: bool | None = Field(
        default=None,
        description="save/configure（仅 adapter）：手机事件入库时是否自动流式增量落盘到 curated_events",
    )
    emit_to_watch: bool | None = Field(
        default=None,
        description="仅 output_kind=watch_event 的 adapter 可设为 true，默认 false",
    )
    watch_source: str | None = Field(default=None, max_length=100, description="投递 Watch 时的默认 source 名")
    enabled: bool | None = Field(default=None, description="configure：启停模块")
    version: int | None = Field(default=None, ge=1, description="show/configure：指定查看或回滚的版本号")
    description: str | None = Field(default=None, max_length=400, description="save：模块用途说明")
    note: str | None = Field(default=None, max_length=200, description="save：本版本变更备注")
    raw_input: bool | None = Field(default=None, description="Adapter 直接处理原始交互，绕过阅读 Filter")
    input_adapters: list[QueryAdapter] | None = Field(
        default=None,
        description=(
            "仅 Adapter：消费的原始手机事件类型列表（interaction / notification / media / foreground / appops / device）；"
            "省略时默认仅 interaction（更新已有 Adapter 时沿用原配置，传 ['interaction'] 可改回）。"
        ),
    )
    since_hours: float = Field(default=6.0, gt=0, le=720.0, description="回放窗口小时数，指定 start_ms 时忽略")
    start_ms: int | None = Field(default=None, ge=0, description="回放开始时间，Unix 毫秒，含")
    end_ms: int | None = Field(default=None, ge=0, description="回放结束时间，Unix 毫秒，含")
    batch_size: int = Field(default=5000, ge=1, le=5000, description="test/save/dispatch_watch 按入库顺序分批执行")
    package_name: str | None = Field(default=None, min_length=1, max_length=256)
    device_id: str | None = Field(default=None, min_length=1, max_length=128)
    dry_run: bool = Field(default=True, description="dispatch_watch：默认 true 仅预览，设 false 才真正写入 Watch")

    @model_validator(mode="after")
    def _validate_pipeline(self) -> PhonePipelineInput:
        if self.start_ms is not None and self.end_ms is not None and self.start_ms > self.end_ms:
            raise ValueError("start_ms 不能晚于 end_ms")
        if self.role == "filter" and self.raw_input:
            raise ValueError("raw_input 只适用于 Adapter")
        if self.role == "filter" and normalize_input_adapters(self.input_adapters) is not None:
            raise ValueError("input_adapters 只适用于 Adapter（Filter 仅处理 interaction 流）")
        if self.action in ("test", "save"):
            if self.role is None:
                raise ValueError(f"{self.action} 必须提供 role（filter 或 adapter）")
            if not self.code or not self.code.strip():
                raise ValueError(f"{self.action} 必须提供非空 code")
        if self.action in ("save", "show", "history", "configure", "remove", "dispatch_watch") and not self.module_id:
            raise ValueError(f"{self.action} 必须提供 module_id")
        return self


class PhonePipelineTool:
    """管理面向 Agent 与 Watch 的手机事件流 Filter / Adapter 责任链。"""

    idempotent = False

    def __init__(
        self,
        store: PhoneEventStore,
        pipeline: StreamPipeline,
        watch_emit_getter: Callable[[], Callable[..., Awaitable[str]] | None] | None = None,
    ) -> None:
        self._store = store
        self._pipeline = pipeline
        self._watch_emit_getter = watch_emit_getter

    async def prepare(
        self, arguments: Mapping[str, object], source: CallSource | None = None
    ) -> Mapping[str, object] | str:
        _ = source
        try:
            return PhonePipelineInput.model_validate(json_value(arguments)).model_dump(mode="json")
        except ValidationError as error:
            return str(error)

    async def invoke(self, key: str, arguments: Mapping[str, object]) -> Result:
        _ = key
        params = PhonePipelineInput.model_validate(json_value(arguments))
        action = params.action

        if action == "list":
            res = await run_file_io(self._pipeline.list_modules)
            return Result("success", (ContentPart("text", json.dumps(res, ensure_ascii=False, indent=2)),))

        if action == "show":
            ok, text = await run_file_io(
                lambda: self._pipeline.show_code(cast(str, params.module_id), params.version)
            )
            return Result("success" if ok else "error", (ContentPart("text", text),))

        if action == "history":
            ok, data = await run_file_io(lambda: self._pipeline.history(cast(str, params.module_id)))
            return Result(
                "success" if ok else "error",
                (ContentPart("text", json.dumps(data, ensure_ascii=False, indent=2)),),
            )

        if action == "configure":
            res = await run_file_io(
                lambda: self._pipeline.configure_module(
                    cast(str, params.module_id),
                    enabled=params.enabled,
                    order=params.order,
                    auto_materialize=params.auto_materialize,
                    raw_input=params.raw_input,
                    input_adapters=params.input_adapters,
                    emit_to_watch=params.emit_to_watch,
                    watch_source=params.watch_source,
                    version=params.version,
                )
            )
            return Result(
                "success" if res.get("ok") else "error",
                (ContentPart("text", json.dumps(res, ensure_ascii=False, indent=2)),),
            )

        if action == "remove":
            res = await run_file_io(lambda: self._pipeline.remove_module(cast(str, params.module_id)))
            return Result(
                "success" if res.get("ok") else "error",
                (ContentPart("text", json.dumps(res, ensure_ascii=False, indent=2)),),
            )

        if action == "storage":
            def _storage_report() -> dict[str, object]:
                view_adapters_map: dict[str, Sequence[str]] = {FILTERED_VIEW_ID: ("interaction",)}
                for mod in self._pipeline._read_modules():
                    if mod.role == "adapter":
                        view_adapters_map[mod.id] = mod.resolved_input_adapters()
                stats = self._store.curated_storage_stats(view_adapters=view_adapters_map)
                views = stats.get("materialized_views")
                if isinstance(views, list):
                    for item in views:
                        if isinstance(item, dict):
                            vid = str(item.get("view_id") or "")
                            cur_hash = self._pipeline.pipeline_hash(vid)
                            item["current_pipeline_hash"] = cur_hash
                            item["up_to_date"] = str(item.get("pipeline_hash") or "") == cur_hash and bool(
                                item.get("tail_caught_up")
                            )
                stats["has_active_filters"] = self._pipeline.has_active_filters()
                return stats

            res = await run_file_io(_storage_report)
            return Result("success", (ContentPart("text", json.dumps(res, ensure_ascii=False, indent=2)),))

        if action == "materialize":
            target_view = params.view_id or params.module_id or FILTERED_VIEW_ID
            res = await run_file_io(
                lambda: self._pipeline.materialize(
                    self._store,
                    view_id=target_view,
                    since_hours=params.since_hours,
                    rebuild=params.rebuild,
                    package_name=params.package_name,
                    device_id=params.device_id,
                )
            )
            return Result(
                "success" if res.get("ok") else "error",
                (ContentPart("text", json.dumps(res, ensure_ascii=False, indent=2)),),
            )

        res = await self._replay(params)
        if action == "save" and res.get("ok"):
            expected_rev = cast(tuple[object, ...] | None, res.pop("_expected_revision", None))
            expected_filter_rev = cast(tuple[object, ...] | None, res.pop("_expected_filter_revision", None))
            report = res
            res = await run_file_io(
                lambda: self._pipeline.save_module(
                    module_id=cast(str, params.module_id), role=cast(ModuleRole, params.role),
                    code=cast(str, params.code), raw_events=[], test_report=report,
                    expected_revision=expected_rev,
                    expected_filter_revision=expected_filter_rev,
                    raw_input=params.raw_input, input_adapters=params.input_adapters,
                    runtime=params.runtime,
                    order=params.order,
                    output_kind=params.output_kind, auto_materialize=params.auto_materialize,
                    emit_to_watch=params.emit_to_watch, watch_source=params.watch_source,
                    description=params.description or "", note=params.note or "",
                )
            )
        else:
            res.pop("_expected_revision", None)
            res.pop("_expected_filter_revision", None)
        return Result(
            "success" if res.get("ok") else "error",
            (ContentPart("text", json.dumps(res, ensure_ascii=False, indent=2)),),
        )

    def _prepare_replay_plan(
        self, params: PhonePipelineInput
    ) -> tuple[
        dict[str, object] | None,
        tuple[str, ...],
        bool,
        str,
        str | None,
        ModuleRuntime,
        Any,
        tuple[object, ...] | None,
        tuple[object, ...] | None,
        tuple[object, ...] | None,
        tuple[Any, ...],
    ]:
        """解析本次 test/save/dispatch_watch 的一致配置，在读库与写入前先做参数与角色校验。"""
        with self._pipeline._registry_lock:
            modules = self._pipeline._read_modules()
            active_filters = tuple(m for m in modules if m.role == "filter" and m.enabled)
            filter_chain_rev = self._pipeline._filter_chain_revision(modules)
            if params.action == "dispatch_watch":
                meta = next((m for m in modules if m.id == cast(str, params.module_id)), None)
                mod_rev = self._pipeline._module_revision(cast(str, params.module_id), meta)
                delivery_rev = self._pipeline._delivery_revision(meta, modules=modules) if meta is not None else None
            else:
                meta = next((m for m in modules if m.id == params.module_id), None) if params.module_id else None
                mod_rev = self._pipeline._module_revision(params.module_id, meta) if params.module_id else None
                delivery_rev = None

        if params.action == "dispatch_watch":
            if meta is None or meta.role != "adapter":
                return (
                    {"ok": False, "error": f"未找到 adapter {params.module_id!r}"},
                    ("interaction",),
                    False,
                    "watch_event",
                    None,
                    "python",
                    None,
                    None,
                    None,
                    None,
                    (),
                )
            subscribed = meta.resolved_input_adapters()
            if params.input_adapters is not None:
                norm_req = normalize_input_adapters(params.input_adapters)
                req_tuple = tuple(norm_req) if norm_req else ("interaction",)
                if set(req_tuple) != set(subscribed):
                    return (
                        {
                            "ok": False,
                            "error": (
                                f"dispatch_watch 传入的 input_adapters={list(req_tuple)} 与模块 {meta.id!r} "
                                f"已保存的订阅 {list(subscribed)} 不一致；请省略 input_adapters 或先修改模块配置。"
                            ),
                        },
                        subscribed,
                        meta.raw_input,
                        meta.output_kind,
                        meta.watch_source,
                        meta.runtime,
                        meta,
                        mod_rev,
                        delivery_rev,
                        None,
                        active_filters,
                    )
            return (
                None,
                subscribed,
                meta.raw_input,
                meta.output_kind,
                meta.watch_source,
                meta.runtime,
                meta,
                mod_rev,
                delivery_rev,
                None,
                active_filters,
            )

        existing = meta
        if existing is not None and params.role is not None and existing.role != params.role:
            return (
                {"ok": False, "error": f"已存在同 ID 但不同 role（{existing.role}）的模块"},
                ("interaction",),
                False,
                "custom",
                None,
                "python",
                None,
                None,
                None,
                None,
                (),
            )
        eff_runtime: ModuleRuntime = (
            params.runtime if params.runtime is not None else (existing.runtime if existing else "python")
        )
        if params.role == "filter":
            return None, ("interaction",), False, "raw_events", None, eff_runtime, existing, mod_rev, None, None, ()

        if params.input_adapters is not None:
            norm = normalize_input_adapters(params.input_adapters)
            adapters: tuple[str, ...] = tuple(norm) if norm else ("interaction",)
        elif existing is not None:
            adapters = existing.resolved_input_adapters()
        else:
            adapters = ("interaction",)

        raw_input = params.raw_input if params.raw_input is not None else (existing.raw_input if existing else False)
        output_kind = params.output_kind if params.output_kind is not None else (existing.output_kind if existing else "custom")
        watch_source = params.watch_source if params.watch_source is not None else (existing.watch_source if existing else None)
        expected_filter_rev = (
            filter_chain_rev
            if self._pipeline._uses_interaction_filters("adapter", raw_input, adapters)
            else None
        )
        return (
            None,
            adapters,
            raw_input,
            output_kind,
            watch_source,
            eff_runtime,
            existing,
            mod_rev,
            None,
            expected_filter_rev,
            active_filters,
        )

    async def _replay(self, params: PhonePipelineInput) -> dict[str, object]:
        # 冻结尾部，自增 ID 分页避免同毫秒及补传漏读，批内按事件时间运行，历史回放不碰在线进度。
        (
            plan_err,
            adapters,
            eff_raw_input,
            eff_output_kind,
            eff_watch_source,
            eff_runtime,
            target_meta,
            expected_rev,
            delivery_rev,
            expected_filter_rev,
            frozen_filters,
        ) = await run_file_io(lambda: self._prepare_replay_plan(params))
        if plan_err is not None:
            return plan_err
        tail = await run_file_io(self._store.stream_tail)
        end = params.end_ms if params.end_ms is not None else int(time.time() * 1000)
        start = params.start_ms if params.start_ms is not None else end - int(params.since_hours * 3_600_000)
        if start > end:
            return {"ok": False, "error": "start_ms 不能晚于回放终点"}
        hours = (end - start) / 3_600_000
        cursor = batches = emitted = 0
        lo: int | None = None
        hi: int | None = None
        daily: Counter[str] = Counter()
        totals: Counter[str] = Counter()
        sample: list[dict[str, Any]] = []
        result: dict[str, object] = {}
        dispatch = params.action == "dispatch_watch"
        while True:
            batch = await run_file_io(lambda: self._store.query_stream_events(
                adapters=adapters, package_name=params.package_name, device_id=params.device_id,
                since_ms=start, until_ms=end, after_id=cursor, through_id=tail,
                max_events=params.batch_size, order_by_id=True,
            ))
            if not batch and batches:
                break
            if batch:
                cursor = cast(int, batch[-1]["id"])
                batch.sort(key=lambda r: (cast(int, r["ts_ms"]), cast(int, r["id"])))
                low, high = cast(int, batch[0]["ts_ms"]), cast(int, batch[-1]["ts_ms"])
                lo = low if lo is None else min(lo, low)
                hi = high if hi is None else max(hi, high)
                batches += 1
            if dispatch:
                result = await self._pipeline.dispatch_watch_events(
                    adapter_id=cast(str, params.module_id),
                    adapter_meta=target_meta,
                    filter_modules=frozen_filters,
                    raw_events=batch,
                    watch_emit=self._watch_emit_getter() if self._watch_emit_getter else None,
                    dry_run=params.dry_run,
                    tz_name=self._store.tz.key,
                    window_hours=hours,
                    still_valid=(
                        (
                            lambda snap=target_meta, rev=delivery_rev: self._pipeline._is_delivery_unchanged(
                                snap, expected_rev=rev
                            )
                        )
                        if (not params.dry_run and target_meta is not None and delivery_rev is not None)
                        else None
                    ),
                )
            else:
                result = await run_file_io(lambda: self._pipeline.test_code(
                    role=cast(ModuleRole, params.role), code=cast(str, params.code), raw_events=batch,
                    raw_input=eff_raw_input, runtime=eff_runtime, output_kind=eff_output_kind,
                    watch_source=eff_watch_source, filter_modules=frozen_filters,
                    tz_name=self._store.tz.key, window_hours=hours,
                ))
            if not result.get("ok"):
                return {**result, "batch": batches, "through_id": cursor, "previously_emitted": emitted}
            for key, value in cast(dict[str, Any], result["stats"]).items():
                if key != "size_ratio_pct":
                    totals[key] += value
            daily.update(cast(dict[str, int], result["daily"]))
            emitted += cast(int, result.get("emitted", 0))
            sample.extend(cast(list[dict[str, Any]], result["items" if dispatch else "sample"])[:max(0, 5 - len(sample))])
            if len(batch) < params.batch_size or cursor >= tail:
                break

        stats: dict[str, float] = dict(totals)
        stats["size_ratio_pct"] = round(100 * totals["output_bytes"] / max(1, totals["raw_bytes"]), 2)
        stats["output_per_day"] = round(totals["output_count"] / max(1, hours / 24), 2)
        report: dict[str, object] = {
            **result,
            "_expected_revision": expected_rev,
            "_expected_filter_revision": expected_filter_rev,
            "input_adapters": list(adapters),
            "stats": stats,
            "sample": sample,
            "daily": dict(sorted(daily.items())),
            "coverage": {
                "start_ms": start, "end_ms": end, "first_ts_ms": lo, "last_ts_ms": hi,
                "through_id": cursor, "batches": batches, "raw_truncated": False,
            },
        }
        if dispatch:
            report["items"] = sample
            report["would_emit" if params.dry_run else "emitted"] = totals["output_count"] if params.dry_run else emitted
        return report

    async def query(self, key: str) -> Result | None:
        _ = key
        return None


class DeviceSubscribeTool:
    """动态管理手机端侧事件订阅规则，变更后立即持久化并推送到在线手机。"""

    idempotent = False

    def __init__(self, store: PhoneEventStore, bridge: PhoneBridge) -> None:
        self._store = store
        self._bridge = bridge

    async def prepare(
        self, arguments: Mapping[str, object], source: CallSource | None = None
    ) -> Mapping[str, object] | str:
        _ = source
        try:
            return DeviceSubscribeInput.model_validate(json_value(arguments)).model_dump(mode="json")
        except ValidationError as error:
            return str(error)

    async def invoke(self, key: str, arguments: Mapping[str, object]) -> Result:
        _ = key
        action = str(arguments["action"])
        if action == "list":
            payload = await run_file_io(self._store.list_rules)
            return Result("success", (ContentPart("text", json.dumps(payload, ensure_ascii=False, indent=2)),))

        if action == "upsert":
            rule = PhoneSubscriptionRule.model_validate(arguments["rule"])
            ttl = arguments.get("ttl_seconds")
            if isinstance(ttl, (int, float)) and not isinstance(ttl, bool):
                rule = rule.model_copy(update={"expires_at": time.time() + float(ttl)})
            payload = await run_file_io(lambda: self._store.upsert_rule(rule))
        elif action == "remove":
            rule_id = str(arguments["rule_id"])
            found, payload = await run_file_io(lambda: self._store.remove_rule(rule_id))
            if not found:
                return Result("error", (ContentPart("text", f"未找到订阅规则 {rule_id!r}"),))
        else:
            rule_id = str(arguments["rule_id"])
            enabled = action == "enable"
            found, payload = await run_file_io(lambda: self._store.set_rule_enabled(rule_id, enabled))
            if not found:
                return Result("error", (ContentPart("text", f"未找到订阅规则 {rule_id!r}"),))

        pushed = await self._bridge.push_rules(payload)
        summary = {
            "ok": True,
            "pushed_devices": pushed,
            "rules_version": payload["rules_version"],
            "rules": payload["rules"],
        }
        return Result("success", (ContentPart("text", json.dumps(summary, ensure_ascii=False, indent=2)),))

    async def query(self, key: str) -> Result | None:
        _ = key
        return None


class PhoneShellInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    command: str = Field(
        min_length=1,
        max_length=8000,
        description="要在手机上以 UID 2000 (shell，等价 adb shell) 执行的命令，如 settings / cmd / svc / dumpsys / pm / am / logcat -d / ls。",
    )
    timeout_s: int = Field(default=15, ge=1, le=60, description="命令超时时间（秒），默认 15，最大 60。")
    device_id: str | None = Field(default=None, description="目标设备 ID；仅一台在线时可省略。")


class PhoneShellTool:
    def __init__(self, bridge: PhoneBridge) -> None:
        self._bridge = bridge

    @property
    def idempotent(self) -> bool:
        return False

    async def prepare(
        self, arguments: Mapping[str, object], source: CallSource | None = None
    ) -> Mapping[str, object] | str:
        _ = source
        try:
            _ = PhoneShellInput.model_validate(json_value(arguments))
            return arguments
        except ValidationError as error:
            return str(error)

    async def invoke(self, key: str, arguments: Mapping[str, object]) -> Result:
        _ = key
        return await self.execute(arguments)

    async def query(self, key: str) -> Result | None:
        _ = key
        return None

    async def execute(self, arguments: Mapping[str, object]) -> Result:
        params = PhoneShellInput.model_validate(json_value(arguments))
        try:
            res = await self._bridge.exec_shell(
                params.device_id,
                params.command,
                timeout_ms=params.timeout_s * 1000,
            )
        except PhoneNodeError as error:
            return Result(parts=(ContentPart("text", f"手机命令执行失败：{error}"),), outcome="error")

        code = res.get("exit_code")
        timed_out = bool(res.get("timed_out"))
        truncated = bool(res.get("truncated"))
        elapsed = res.get("elapsed_ms")
        output = str(res.get("output") or "")
        header = f"exit_code={code} elapsed_ms={elapsed}"
        if timed_out:
            header += " [TIMED_OUT]"
        if truncated:
            header += " [TRUNCATED]"
        body = f"{header}\n{output}" if output else header
        outcome = "success" if (code == 0 and not timed_out) else "error"
        return Result(parts=(ContentPart("text", body),), outcome=outcome)


class PhoneFileInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["pull", "push"] = Field(description="pull：从手机拉取文件到服务器；push：把服务器文件推送到手机。")
    remote_path: str = Field(
        min_length=1,
        description="手机端绝对路径（仅允许 /sdcard/...、/storage/emulated/0/... 或 /data/local/tmp/...）。",
    )
    local_path: str = Field(min_length=1, description="服务器本地绝对路径。")
    device_id: str | None = Field(default=None, description="目标设备 ID；仅一台在线时可省略。")


class PhoneFileTool:
    MAX_FILE_BYTES = 20 * 1024 * 1024
    CHUNK_BYTES = 262_144

    def __init__(self, bridge: PhoneBridge) -> None:
        self._bridge = bridge

    @property
    def idempotent(self) -> bool:
        return False

    async def prepare(
        self, arguments: Mapping[str, object], source: CallSource | None = None
    ) -> Mapping[str, object] | str:
        _ = source
        try:
            _ = PhoneFileInput.model_validate(json_value(arguments))
            return arguments
        except ValidationError as error:
            return str(error)

    async def invoke(self, key: str, arguments: Mapping[str, object]) -> Result:
        _ = key
        return await self.execute(arguments)

    async def query(self, key: str) -> Result | None:
        _ = key
        return None

    async def execute(self, arguments: Mapping[str, object]) -> Result:
        import base64
        from pathlib import Path
        from core.common.file_io import run_file_io

        params = PhoneFileInput.model_validate(json_value(arguments))
        local = Path(params.local_path)
        if not local.is_absolute():
            return Result(parts=(ContentPart("text", "local_path 必须是服务器上的绝对路径"),), outcome="error")

        try:
            if params.action == "pull":
                offset = 0
                chunks: list[bytes] = []
                total = 0
                while True:
                    res = await self._bridge.read_file_chunk(
                        params.device_id, params.remote_path, offset=offset, max_bytes=self.CHUNK_BYTES
                    )
                    raw_size = res.get("size")
                    size = raw_size if isinstance(raw_size, int) and not isinstance(raw_size, bool) else 0
                    if size > self.MAX_FILE_BYTES:
                        return Result(
                            parts=(ContentPart("text", f"手机文件过大（{size} bytes，上限 20MB）"),),
                            outcome="error",
                        )
                    b64 = str(res.get("base64") or "")
                    data = base64.b64decode(b64) if b64 else b""
                    if data:
                        chunks.append(data)
                        total += len(data)
                        offset += len(data)
                    if bool(res.get("eof")) or not data:
                        break
                payload = b"".join(chunks)

                def _write_local() -> None:
                    local.parent.mkdir(parents=True, exist_ok=True)
                    local.write_bytes(payload)

                await run_file_io(_write_local)
                return Result(
                    parts=(ContentPart("text", f"已从手机拉取 {params.remote_path} → {local}（{total} 字节）"),),
                    outcome="success",
                )
            else:
                def _read_local() -> bytes:
                    if not local.is_file():
                        raise FileNotFoundError(f"本地文件不存在: {local}")
                    raw = local.read_bytes()
                    if len(raw) > self.MAX_FILE_BYTES:
                        raise ValueError(f"本地文件过大（{len(raw)} bytes，上限 20MB）")
                    return raw

                raw_bytes = await run_file_io(_read_local)
                if not raw_bytes:
                    await self._bridge.write_file_chunk(params.device_id, params.remote_path, "", append=False)
                else:
                    pos = 0
                    first = True
                    while pos < len(raw_bytes):
                        chunk = raw_bytes[pos : pos + self.CHUNK_BYTES]
                        b64 = base64.b64encode(chunk).decode("ascii")
                        await self._bridge.write_file_chunk(
                            params.device_id, params.remote_path, b64, append=not first
                        )
                        pos += len(chunk)
                        first = False
                return Result(
                    parts=(ContentPart("text", f"已推送 {local} → 手机 {params.remote_path}（{len(raw_bytes)} 字节）"),),
                    outcome="success",
                )
        except (PhoneNodeError, OSError, ValueError) as error:
            return Result(parts=(ContentPart("text", f"手机文件传输失败：{error}"),), outcome="error")
