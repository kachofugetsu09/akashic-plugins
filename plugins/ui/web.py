from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from importlib import metadata as importlib_metadata
from pathlib import Path
from types import MappingProxyType
from typing import cast

import tree_sitter_javascript
from tree_sitter import Language, Node, Parser, Query, QueryCursor

from plugins.ui.contract import WebModuleAsset, WebModuleDescriptor, WebUiCatalog

HOST_PROTOCOL_VERSION = 4
WEB_MODULE_MAX_BYTES = 4 * 1024 * 1024
WEB_STYLESHEET_MAX_BYTES = 1024 * 1024
WEB_CATALOG_MAX_BYTES = 16 * 1024 * 1024

_CSS_URL = re.compile(r"url\(\s*(['\"]?)(.*?)\1\s*\)", re.IGNORECASE | re.DOTALL)
_CSS_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
_CSS_UNSCOPED_AT_RULE = re.compile(
    r"@(?:font-face|property|counter-style|layer|(?:-webkit-)?keyframes)\b",
    re.IGNORECASE,
)
_JAVASCRIPT = Language(tree_sitter_javascript.language())
_WEB_MODULE_IMPORTS = frozenset(
    {
        "react",
        "react/jsx-runtime",
        "react-dom/client",
        "@akashic/web-ui-v1",
        "@akashic/chat-app-v1",  # 过渡期只供尚未升级的模块使用。
    }
)


@dataclass(frozen=True)
class WebBundle:
    digest: str
    style_digest: str | None
    files: Mapping[str, bytes]

    @property
    def base(self) -> str:
        return f"/dashboard/modules/{self.digest}/"


@dataclass(frozen=True)
class BrowserAsset(WebModuleAsset):
    """仅供浏览器目录读取。保持进程级 UI 服务合同与旧版相同。"""

    theme_only: bool = False
    bundle: WebBundle | None = None


def _module_kind(entry: Path) -> str:
    config = entry.with_suffix(".json")
    if not config.exists():
        return "module"
    if config.is_symlink() or not config.is_file():
        raise RuntimeError("界面模块声明必须为同目录普通文件")
    raw = json.loads(_read_text(config, 1024, "web module metadata"))
    if raw not in ({"kind": "theme"}, {"kind": "bundle"}):
        raise RuntimeError("界面模块声明只支持 theme 和 bundle")
    return raw["kind"]


MEDIA_TYPES = {
    ".js": "text/javascript", ".mjs": "text/javascript", ".css": "text/css",
    ".woff": "font/woff", ".woff2": "font/woff2", ".ttf": "font/ttf",
    ".svg": "image/svg+xml", ".png": "image/png", ".webp": "image/webp",
    ".json": "application/json", ".txt": "text/plain", ".wasm": "application/wasm",
}
_FILE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_MAX_BUNDLE_BYTES = 64 * 1024 * 1024


def _validate_bundle_styles(files: Mapping[str, bytes]) -> None:
    """共享样式可引用本包资源和宿主字体，禁止导入其他样式或跨包取文件。"""
    for name, body in files.items():
        if not name.endswith(".css"):
            continue
        css = _CSS_COMMENT.sub("", body.decode("utf-8"))
        # 先还原 CSS 标识符中的转义，否则 @\69mport 和 u\72l 可绕开资源检查。
        css = re.sub(r"\\([0-9a-fA-F]{1,6})\s?|\\([^\r\n\f])",
                     lambda m: chr(min(int(m[1], 16), 0x10FFFF)) if m[1] else m[2], css)
        if re.search(r"@import\b|(?:image-set|src)\s*\(", css, re.IGNORECASE):
            raise RuntimeError(f"分块样式不能导入外部资源: {name}")
        for _, raw in _CSS_URL.findall(css):
            url = raw.strip()
            if url.startswith(("data:", "#")):
                continue
            if re.fullmatch(r"/dashboard/assets/[\w.-]+\.(?:woff2?|ttf)", url):
                continue
            if not url.startswith("./") or "static/web/" + url[2:] not in files:
                raise RuntimeError(f"分块样式引用越界或缺失: {name} -> {url[:100]}")


def _read_bundle(root: Path, module: bytes) -> WebBundle:
    """冻结同包分块。路由只查这份字节表，不拼接请求路径或重读磁盘。"""
    folder = root / "static/web"
    if folder.is_symlink() or folder.parent.is_symlink() or not folder.is_dir():
        raise RuntimeError("插件 web 分块目录无效")
    files = {"web_module.js": module}
    remaining = _MAX_BUNDLE_BYTES
    for path in sorted(folder.iterdir()):
        if (not _FILE_NAME.fullmatch(path.name) or path.suffix not in MEDIA_TYPES
                or path.is_symlink() or not path.is_file()):
            raise RuntimeError(f"插件 web 分块无效: {path.name}")
        if path.stat().st_size > remaining or len(files) > 1024:
            raise RuntimeError("插件 web 分块超过预算")
        data = path.read_bytes()
        remaining -= len(data)
        if remaining < 0:
            raise RuntimeError("插件 web 分块超过预算")
        files[f"static/web/{path.name}"] = data
    _validate_bundle_styles(files)
    # 独立样式有自己的内容地址。只换样式不使旧 JS 的懒加载路径失效。
    style = files.pop("static/web/style.css", None)
    style_digest = hashlib.sha256(style).hexdigest() if style is not None else None
    digest = hashlib.sha256()
    for name, content in files.items():
        digest.update(name.encode() + b"\0" + hashlib.sha256(content).digest())
    if style is not None:
        path_key = f"static/web/style-{style_digest}.css"
        if path_key in files:
            raise RuntimeError("分块占用了共享样式地址")
        files[path_key] = style
    return WebBundle(digest.hexdigest(), style_digest, MappingProxyType(files))


_MODULE_STATEMENTS = Query(_JAVASCRIPT, """
    [(import) (import_statement) (export_statement)] @statement
""")

_IMPORTS = Query(_JAVASCRIPT, """
    (import_statement source: (string) @source)
    (export_statement source: (string) @source)
    (call_expression function: (import) arguments: (arguments) @dynamic)
""")


def _validate_chunks(bundle: WebBundle, fact_root: Path | None) -> None:
    """按整包摘要复用校验。懒加载与静态引用都只能指向本包文件或公开 SDK。"""
    key = b"bundle:" + bundle.digest.encode()
    if _validation_fact_verified(key, fact_root):
        return
    parser = Parser(_JAVASCRIPT)
    cursor = QueryCursor(_IMPORTS)
    for name, body in bundle.files.items():
        if not name.startswith("static/web/") or not name.endswith((".js", ".mjs")):
            continue
        tree = parser.parse(body)
        if tree.root_node.has_error:
            raise RuntimeError(f"无效的 Web 分块: {name}")
        if b"import" not in body and b"export" not in body:
            continue
        refs = cursor.captures(tree.root_node)
        sources = refs.get("source", [])
        for args in refs.get("dynamic", []):
            if args.named_child_count != 1 or args.named_children[0].type != "string":
                raise RuntimeError(f"Web 分块动态导入必须使用字面量: {name}")
            sources.append(args.named_children[0])
        for node in sources:
            path = body[node.start_byte + 1:node.end_byte - 1].decode()
            if path in _WEB_MODULE_IMPORTS or path in ("react-dom", "@akashic/chat-ui-v1/loader"):
                continue
            if not (path.startswith("./") and path.endswith((".js", ".mjs"))
                    and f"static/web/{path[2:]}" in bundle.files):
                raise RuntimeError(f"Web 分块导入越界或缺失: {name} -> {path}")
    _record_validation_fact(key, fact_root)


def resolve_web_module(
    plugin_dir: Path,
    declared: str | None,
    *,
    plugin_id: str | None = None,
    requires: tuple[str, ...] = (),
    provides: tuple[str, ...] = (),
    contract_digests: tuple[tuple[str, str], ...] = (),
    fact_root: Path | None = None,
) -> BrowserAsset | None:
    """Freeze one browser module and its Host SDK imports inside the artifact."""

    if declared is None:
        return None
    root = plugin_dir.resolve(strict=False)
    raw_module = plugin_dir / declared
    module_path = raw_module.resolve(strict=False)
    if not raw_module.exists():
        # 界面模块是构建产物，不入库；内置插件从源码运行前要先构建。
        raise RuntimeError(f"插件 web module 不存在: {declared}（内置插件从源码运行前先执行 npm run build）")
    if (
        not module_path.is_relative_to(root)
        or raw_module.suffix != ".js"
        or not module_path.is_file()
    ):
        raise RuntimeError(f"插件 web module 无效: {declared}")
    module = _read_text(module_path, WEB_MODULE_MAX_BYTES, "web module")
    # COMPAT_V3_BRIDGE 保留一个发布周期。记录仍使用旧入口的已安装插件。
    if plugin_id and "@akashic/chat-app-v1" in module:
        logging.getLogger(__name__).warning("deprecated_web_sdk sdk=chat-app-v1 plugin=%s", plugin_id)
    kind = _module_kind(raw_module)
    theme_only = kind == "theme"
    source_bytes = module.encode("utf-8")
    bundle = _read_bundle(root, source_bytes) if kind == "bundle" else None
    if bundle and declared != "web_module.js":
        raise RuntimeError("分块只能属于普通 web_module.js")
    _validate_javascript_module(source_bytes, fact_root=fact_root, bundle=bundle)
    if bundle:
        _validate_chunks(bundle, fact_root)

    stylesheet_path = raw_module.with_suffix(".css")
    stylesheet = ""
    stylesheet_sha256: str | None = None
    stylesheet_bytes = 0
    if stylesheet_path.exists():
        if theme_only:
            raise RuntimeError("纯配色模块不能携带样式表")
        resolved_stylesheet = stylesheet_path.resolve(strict=False)
        if not resolved_stylesheet.is_relative_to(root) or not resolved_stylesheet.is_file():
            raise RuntimeError(f"插件 web stylesheet 无效: {stylesheet_path.name}")
        stylesheet = _read_text(
            resolved_stylesheet,
            WEB_STYLESHEET_MAX_BYTES,
            "web stylesheet",
        )
        if re.search(r"@import\b", stylesheet, re.IGNORECASE):
            raise RuntimeError("插件 web stylesheet 不得导入其他资源")
        if any(
            not value.strip().lower().startswith(("data:", "#"))
            for _, value in _CSS_URL.findall(stylesheet)
        ):
            raise RuntimeError("插件 web stylesheet 只能引用内联资源")
        _validate_stylesheet_namespace(stylesheet)
        stylesheet_bytes = len(stylesheet.encode("utf-8"))
        stylesheet_sha256 = _sha256_text(stylesheet)

    contract = json.dumps(
        {
            **({"bundleSha256": bundle.digest} if bundle else {}),
            **({"themeOnly": True} if theme_only else {}),
            "contractDigests": dict(contract_digests),
            "provides": provides,
            "requires": requires,
        },
        separators=(",", ":"),
        sort_keys=True,
    )
    return BrowserAsset(
        module=module,
        module_sha256=hashlib.sha256(source_bytes).hexdigest(),
        module_bytes=len(source_bytes),
        stylesheet=stylesheet,
        stylesheet_sha256=stylesheet_sha256,
        stylesheet_bytes=stylesheet_bytes,
        requires=requires,
        provides=provides,
        contract_digests=contract_digests,
        contract_sha256=_sha256_text(contract),
        theme_only=theme_only,
        bundle=bundle,
    )


def build_web_ui_catalog(modules: tuple[WebModuleDescriptor, ...]) -> WebUiCatalog:
    """校验当前注册并生成无副作用的浏览器目录投影。"""

    modules = tuple(sorted(modules, key=lambda item: item.plugin_id))
    _validate_web_contracts(modules)
    total_bytes = sum(
        item.asset.module_bytes + item.asset.stylesheet_bytes for item in modules
    )
    if total_bytes > WEB_CATALOG_MAX_BYTES:
        raise RuntimeError(
            f"插件 web catalog 超过 {WEB_CATALOG_MAX_BYTES} bytes: {total_bytes}"
        )
    identity_source = json.dumps(
        [
            (
                item.plugin_id,
                item.registration_uuid,
                item.generation_id,
                item.asset.module_sha256,
                item.asset.stylesheet_sha256 or "",
                item.asset.contract_sha256,
                asset.bundle.style_digest if asset.bundle else "",
            )
            for item in modules
            for asset in (cast(BrowserAsset, item.asset),)
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    identity = hashlib.sha256(identity_source.encode("utf-8")).hexdigest()
    return WebUiCatalog(identity=identity, modules=modules)


def encode_web_ui_bootstrap(catalog: WebUiCatalog, snapshot_id: str, *, assistant_name: str = "Akashic") -> bytes:
    """内联单文件入口，分块由已批准的地址提供。"""

    payload = {
        "schemaVersion": 1,
        "hostProtocolVersion": HOST_PROTOCOL_VERSION,
        "snapshotId": snapshot_id,
        "catalogId": catalog.identity,
        "assistantName": assistant_name,
        "modules": [
            {
                "pluginId": item.plugin_id,
                "generationId": item.generation_id,
                "themeOnly": asset.theme_only,
                "bundleStyleSha256": asset.bundle.style_digest if asset.bundle else None,
                "bundleSha256": asset.bundle.digest if asset.bundle else None,
                # v3 在判断协议版本并刷新前先验证字段类型。分块的入口字节只从摘要路径获取。
                "module": "" if asset.bundle else asset.module,
                "moduleSha256": item.asset.module_sha256,
                "moduleBytes": item.asset.module_bytes,
                "stylesheet": item.asset.stylesheet,
                "stylesheetSha256": item.asset.stylesheet_sha256,
                "stylesheetBytes": item.asset.stylesheet_bytes,
                "requires": list(item.asset.requires),
                "provides": list(item.asset.provides),
                "contractDigests": dict(item.asset.contract_digests),
                "contractSha256": item.asset.contract_sha256,
            }
            for item in catalog.modules
            for asset in (cast(BrowserAsset, item.asset),)
        ],
    }
    return json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    ).encode("utf-8")


def _validate_web_contracts(modules: tuple[WebModuleDescriptor, ...]) -> None:
    providers: dict[str, tuple[str, str | None]] = {
        "web.root.v1": ("core", None)
    }
    for item in modules:
        digests = dict(item.asset.contract_digests)
        for contract in item.asset.provides:
            previous = providers.get(contract)
            if previous is not None:
                raise RuntimeError(
                    f"Web contract 重复提供: {contract}: {previous[0]}, {item.plugin_id}"
                )
            providers[contract] = (item.plugin_id, digests.get(contract))
    for item in modules:
        digests = dict(item.asset.contract_digests)
        mismatched = tuple(
            contract
            for contract in item.asset.requires
            if contract in providers
            if digests.get(contract) != providers[contract][1]
            and (digests.get(contract) is not None or providers[contract][1] is not None)
        )
        if mismatched:
            raise RuntimeError(
                f"Web module contract digest 不匹配: {item.plugin_id}: {', '.join(mismatched)}"
            )


def _read_text(path: Path, limit: int, label: str) -> str:
    size = path.stat().st_size
    if size <= 0 or size > limit:
        raise RuntimeError(f"插件 {label} 大小无效: {size} bytes")
    try:
        content = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as error:
        raise RuntimeError(f"插件 {label} 必须是 UTF-8") from error
    if "\x00" in content:
        raise RuntimeError(f"插件 {label} 不得包含 NUL")
    actual_size = len(content.encode("utf-8"))
    if actual_size > limit:
        raise RuntimeError(f"插件 {label} 超过 {limit} bytes: {actual_size}")
    return content


def _sha256_text(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _validate_stylesheet_namespace(stylesheet: str) -> None:
    """Keep document-global CSS names out of otherwise scoped plugin styles."""

    source = _CSS_COMMENT.sub("", stylesheet)
    if _CSS_UNSCOPED_AT_RULE.search(source):
        raise RuntimeError("插件 web stylesheet 不得声明全局命名 at-rule")


# 校验事实按内容寻址：同一源码只在算法与语法版本不变时复用"校验通过"结论。
@lru_cache(maxsize=1)
def _validation_fingerprint() -> str | None:
    try:
        algorithm = Path(__file__).read_bytes()
        grammar = importlib_metadata.version("tree-sitter-javascript").encode()
        runtime = importlib_metadata.version("tree-sitter").encode()
    except (OSError, importlib_metadata.PackageNotFoundError):
        return None
    return hashlib.sha256(runtime + b"\0" + grammar + b"\0" + algorithm).hexdigest()[:16]


def _validation_fact_path(source: bytes, fact_root: Path | None) -> Path | None:
    fingerprint = _validation_fingerprint()
    if fingerprint is None or fact_root is None:
        return None
    return fact_root / fingerprint / f"{hashlib.sha256(source).hexdigest()}.json"


def _validation_fact_verified(source: bytes, fact_root: Path | None) -> bool:
    """同一算法与语法版本是否已校验通过这份源码；只读事实。"""
    path = _validation_fact_path(source, fact_root)
    if path is None:
        return False
    try:
        return path.read_bytes() == b"1"
    except OSError:
        return False


# 只读数据目录或并发写失败时静默放弃缓存,校验仍然每次现算。
def _record_validation_fact(source: bytes, fact_root: Path | None) -> None:
    path = _validation_fact_path(source, fact_root)
    if path is None or sys.dont_write_bytecode:
        return
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = temporary.write_bytes(b"1")
        os.replace(temporary, path)
    except OSError:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _validate_javascript_module(source_bytes: bytes, *, fact_root: Path | None = None, bundle: WebBundle | None = None) -> None:
    """Require one synchronous activate export and only Host SDK imports."""

    # 1. A bundle entry can import chunks, so its fact also depends on their names and bytes.
    key = b"bundle-entry:" + bundle.digest.encode() if bundle else source_bytes
    if _validation_fact_verified(key, fact_root):
        return
    tree = Parser(_JAVASCRIPT).parse(source_bytes)
    if tree.root_node.has_error:
        raise RuntimeError("插件 web module 不是有效的 JavaScript ESM")

    # 2. Export clauses can refer to later top-level declarations.
    local_sync_functions = frozenset(
        name
        for node in tree.root_node.named_children
        for name in _sync_function_names(node, source_bytes)
    )
    activate_exports = 0
    # 3. Check nested statements too, keeping the old right-to-left error order.
    refs = QueryCursor(_MODULE_STATEMENTS).captures(tree.root_node)
    for node in sorted(refs.get("statement", []), key=lambda n: (-n.end_byte, n.start_byte)):
        if node.type == "import":
            raise RuntimeError("插件 web module 不得动态 import")
        if node.type == "import_statement":
            module = node.child_by_field_name("source")
            raw_module = _node_text(module, source_bytes) if module is not None else ""
            if (
                len(raw_module) < 2
                or raw_module[0] not in "\"'"
                or raw_module[-1] != raw_module[0]
                or (raw_module[1:-1] not in _WEB_MODULE_IMPORTS and not (
                    bundle and raw_module.startswith(('"./static/web/', "'./static/web/"))
                    and raw_module[3:-1].endswith((".js", ".mjs"))
                    and raw_module[3:-1] in bundle.files
                ))
            ):
                raise RuntimeError("插件 web module 只能 import Host SDK")
        if node.type == "export_statement":
            if node.child_by_field_name("source") is not None:
                raise RuntimeError("插件 web module 不得从其他 module 导出")
            activate_exports += _is_sync_activate_export(node, source_bytes)
            if _exports_sync_activate(node, local_sync_functions, source_bytes):
                activate_exports += 1

    if activate_exports != 1:
        raise RuntimeError("插件 web module 必须导出一个同步 activate(ctx)")
    _record_validation_fact(key, fact_root)


def _is_sync_activate_export(node: Node, source: bytes) -> int:
    declaration = node.child_by_field_name("declaration")
    if declaration is None or any(child.type == "default" for child in node.children):
        return 0
    return int("activate" in _sync_function_names(declaration, source))


def _sync_function_names(node: Node, source: bytes) -> tuple[str, ...]:
    if node.type == "function_declaration":
        name = node.child_by_field_name("name")
        if name is not None and not any(child.type == "async" for child in node.children):
            return (_node_text(name, source),)
        return ()
    if node.type != "lexical_declaration":
        return ()
    names: list[str] = []
    for item in node.named_children:
        name = item.child_by_field_name("name")
        value = item.child_by_field_name("value")
        if (
            name is not None
            and value is not None
            and value.type in {"arrow_function", "function_expression"}
            and not any(child.type == "async" for child in value.children)
        ):
            names.append(_node_text(name, source))
    return tuple(names)


def _exports_sync_activate(
    node: Node,
    local_sync_functions: frozenset[str],
    source: bytes,
) -> bool:
    clause = next(
        (child for child in node.named_children if child.type == "export_clause"),
        None,
    )
    if clause is None:
        return False
    for child in clause.named_children:
        if child.type != "export_specifier":
            continue
        name = child.child_by_field_name("name")
        alias = child.child_by_field_name("alias")
        if (
            name is not None
            and _node_text(name, source) in local_sync_functions
            and _node_text(alias or name, source) == "activate"
        ):
            return True
    return False


def _node_text(node: Node, source: bytes) -> str:
    return source[node.start_byte : node.end_byte].decode("utf-8")
