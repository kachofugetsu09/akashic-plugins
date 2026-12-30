"""工具密集会话的可选历史表示、单条展开与跨页游标。"""
from contextlib import closing
from typing import Any, cast

from fastapi.testclient import TestClient

from plugins.akashic_clients.chat_api import create_chat_app
from plugins.akashic_clients.chat_service import _compact_rows
from plugins.akashic_clients.web_chat import WebChatChannel
from plugins.ledger.contract import CallRef, ContentPart, ContentReferences, Input, Output, SessionAttributes, ToolCall, ToolResult
from plugins.ledger.log import MessageLog


def test_compact_history(tmp_path):
    with closing(MessageLog(tmp_path / "sessions.db")) as log:
        log.save_binding("read", {"artifact": "test"})

        def writer(author, kind, ref=None):
            return log.writer("akashic:demo/messages/one", author=author, source="conversation", body_types=(kind,),
                              content={"text": lambda _: ContentReferences()}, check_call=lambda _: None, call_ref=ref)

        user = writer("user", Input)
        agent = writer("assistant", Output)
        for step in range(90):
            if step % 45 == 0:
                user.append(f"q{step}", Input((ContentPart("text", "查看日志"),)))
            name = f"call-{step}"
            agent.append(name, Output((ToolCall("read", {}),), "continue"))
            ref = CallRef(name, 0)
            text = "短结果" if step == 88 else f"{step}：" + "日志" * 1800
            writer("tool", ToolResult, ref).append(f"out-{step}", ToolResult(ref, "success", (ContentPart("text", text),)))
        agent.append("final", Output((ContentPart("text", "完成" * 9000),), "complete"))

        app = create_chat_app(workspace=tmp_path, channel=WebChatChannel(), messages=cast(Any, log.catalog()))
        with TestClient(app) as client:
            session = "/api/chat/sessions/akashic:demo/messages/one"
            detail = session + "/message"

            def page(**params):
                response = client.get(session + "/messages", params={"align_turns": True, **params})
                response.raise_for_status()
                return response.json()

            original = page()
            assert original == page(compact_tools=False)
            assert len(original["items"]) == 92
            tail = page(compact_tools=True)
            assert 8 <= len(tail["items"]) < 80
            assert tail["items"][-1] == original["items"][-1]
            assert tail["items"][-4] == original["items"][-4]
            preview = tail["items"][-2]["body"]
            assert preview["truncated"] and preview["original_bytes"] > 10000
            assert preview["parts"][0]["value"].startswith("89：")
            assert client.get(detail, params={"message_id": "out-89"}).json() == original["items"][-2]
            assert client.get(detail, params={"message_id": "absent"}).status_code == 404
            assert client.get(detail).status_code == 422
            assert len(page(compact_tools=True, page_size=10, align_turns=False)["items"]) == 10

            reverse = tail["items"]
            while tail["has_more"]:
                assert tail["before_seq"] == tail["items"][0]["seq"]
                tail = page(compact_tools=True, before_seq=tail["before_seq"], through_seq=tail["through_seq"])
                reverse = tail["items"] + reverse
            assert [row["seq"] for row in reverse] == list(range(183))
            forward = []
            while True:
                part = page(compact_tools=True, after_seq=forward[-1]["seq"] if forward else -1)
                forward.extend(part["items"])
                if not part["has_more"]:
                    break
            # 调用被分页边界隔开时不能排除任务卡，保留全文。两向分页还原后必须一致。
            for newer, older in zip(forward, reverse, strict=True):
                if newer == older:
                    continue
                assert newer["id"] == older["id"]
                preview, full = (newer, older) if newer["body"].get("truncated") else (older, newer)
                assert preview["body"]["truncated"]
                assert client.get(detail, params={"message_id": full["id"]}).json() == full
            small = page(compact_tools=True, page_size=3, before_seq=96)
            assert small["items"][0]["id"] == "q45"
            assert small["before_seq"] == 91


def test_message_visibility_and_paths(tmp_path):
    with closing(MessageLog(tmp_path / "sessions.db")) as log:
        key = "akashic:demo/messages/search"
        message_id = "m/messages/1?x=&中文"
        for session in (key, "other:demo", "akashic:hidden"):
            if session == "akashic:hidden":
                log.ensure_session(session, SessionAttributes(visibility="internal"))
            writer = log.writer(session, author="user", source="conversation", body_types=(Input,),
                                content={"text": lambda _: ContentReferences()})
            writer.append(message_id if session == key else session, Input((ContentPart("text", "测试正文"),)))
        app = create_chat_app(workspace=tmp_path, channel=WebChatChannel(), messages=cast(Any, log.catalog()))
        with TestClient(app) as client:
            def detail(session):
                return client.get(f"/api/chat/sessions/{session}/message",
                                  params={"message_id": message_id if session == key else session})

            assert detail("other:demo").status_code == 400
            assert detail("akashic:hidden").status_code == 404
            assert detail("akashic:missing").status_code == 404
            page = client.get(f"/api/chat/sessions/{key}/messages").json()
            assert detail(key).json() == page["items"][0]
            assert detail(key).json()["id"] == message_id
            search = client.get(f"/api/chat/sessions/{key}/search", params={"q": "测试正文"})
            assert search.json()["items"][0]["message_id"] == message_id


def test_preserve_part_indices_and_task_receipts():
    text = {"kind": "text", "value": '{"pending":true,"detail":"' + "待确认" * 600 + '"}'}

    def compact(call, parts, attachments=()):
        output = {"id": "c", "actor": "assistant", "body": {"kind": "output", "parts": [
            {"kind": "text", "value": "开始"}, {"kind": "tool_call", **call}]}}
        result = {"id": "r", "actor": "tool", "attachments": list(attachments),
                  "body": {"kind": "tool_result", "parts": parts, "call_ref": {"message_id": "c", "part_index": 1}}}
        rows = _compact_rows([output, result], target=50, forward=False)
        return cast(dict, rows[-1]["body"])

    assert compact({"owner": "read"}, [text])["truncated"]
    for part in ({"kind": "artifact_ref", "value": "img-1-2"}, {"kind": "other", "value": 123},
                 {**text, "display": "data"}, {**text, "rendered": {"ok": True}}):
        assert compact({}, [text, part])["parts"] == [text, part]
    assert compact({}, [text], [{"kind": "image"}])["parts"] == [text]
    for call in ({"owner": "herdr"}, {"owner": "jobs"}, {"name": "herdr_follow"},
                 {"task_summary": {"title": "子任务"}}, {"name": "spawn"}):
        assert compact(call, [text])["parts"] == [text]
    task = {"kind": "text", "value": "已创建后台任务「" + "结果" * 600 + "」（job_id=aaa）"}
    assert compact({"owner": "subagent"}, [task])["parts"] == [task]
