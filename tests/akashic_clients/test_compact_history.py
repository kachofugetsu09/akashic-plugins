"""工具密集会话的可选历史表示、单条展开与跨页游标。"""
from contextlib import closing
from typing import Any, cast

from fastapi.testclient import TestClient

from plugins.akashic_clients.chat_api import create_chat_app
from plugins.akashic_clients.web_chat import WebChatChannel
from plugins.ledger.contract import CallRef, ContentPart, ContentReferences, Input, Output, ToolCall, ToolResult
from plugins.ledger.log import MessageLog


def test_compact_history(tmp_path):
    with closing(MessageLog(tmp_path / "sessions.db")) as log:
        log.save_binding("read", {"artifact": "test"})

        def writer(author, kind, ref=None):
            return log.writer("test:s", author=author, source="conversation", body_types=(kind,),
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
            url = "/api/chat/sessions/test:s/messages"

            def page(**params):
                response = client.get(url, params={"align_turns": True, **params})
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
            assert client.get(url + "/out-89").json() == original["items"][-2]
            assert client.get(url + "/absent").status_code == 404
            assert client.get("/api/chat/sessions/other/messages/out-89").status_code == 404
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
            assert forward == reverse
            small = page(compact_tools=True, page_size=3, before_seq=96)
            assert small["items"][0]["id"] == "q45"
            assert small["before_seq"] == 91
