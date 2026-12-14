"""在实际消息账本与聊天 HTTP 接口之间核对轮次边界、双向游标和快照。"""

from contextlib import closing

from fastapi.testclient import TestClient

from plugins.akashic_clients.chat_api import create_chat_app
from plugins.akashic_clients.web_chat import WebChatChannel
from plugins.ledger.contract import (
    TURN_PAGE_MAX_MESSAGES, CallRef, ContentPart, ContentReferences, Input, Output, ToolCall, ToolResult,
)
from plugins.ledger.log import MessageLog


def test_turn_history(tmp_path):
    """一百步的本轮和五十步的上轮各自一次取全，反向阅读同一快照不重不漏。"""
    with closing(MessageLog(tmp_path / "sessions.db")) as log:
        log.save_binding("lookup", {"artifact": "test"})

        def writer(author, kind, ref=None):
            return log.writer("s", author=author, source="conversation", body_types=(kind,),
                              content={"text": lambda _: ContentReferences()}, check_call=lambda _: None, call_ref=ref)

        user = writer("user", Input)
        agent = writer("assistant", Output)
        for turn, count in [(1, 50), (2, 100)]:
            user.append(f"q{turn}", Input((ContentPart("text", "查找"),)))
            for step in range(count):
                name = f"call-{turn}-{step}"
                agent.append(name, Output((ToolCall("lookup", {"description": name}),), "continue"))
                ref = CallRef(name, 0)
                writer("tool", ToolResult, ref).append(
                    f"{name}-out", ToolResult(ref, "success", (ContentPart("text", name),)))
            agent.append(f"a{turn}", Output((ContentPart("text", "结论"),), "complete"))

        app = create_chat_app(workspace=tmp_path, channel=WebChatChannel(), messages=log.catalog())
        with TestClient(app) as client:
            def read(**params):
                response = client.get("/api/chat/sessions/s/messages", params=params)
                response.raise_for_status()
                return response.json()

            assert len(read()["items"]) == 50
            tail = read(align_turns=True)
            assert tail["before_seq"] == 102 and tail["through_seq"] == 303
            assert tail["items"][0]["id"] == "q2" and tail["items"][-1]["id"] == "a2"
            user.append("q3", Input((ContentPart("text", "新问题"),)))
            older = read(align_turns=True, before_seq=tail["before_seq"], through_seq=tail["through_seq"])
            assert not older["has_more"] and older["before_seq"] is None
            assert older["items"][0]["id"] == "q1" and older["items"][-1]["id"] == "a1"
            assert [x["seq"] for x in older["items"] + tail["items"]] == list(range(304))
            first = read(align_turns=True, after_seq=-1, through_seq=303)
            assert first["has_more"] and first["items"] == older["items"]
            second = read(align_turns=True, after_seq=101, through_seq=303)
            assert not second["has_more"] and second["items"] == tail["items"]
            assert not read(align_turns=True, before_seq=0)["items"]


def test_automatic_inputs_do_not_split_a_turn(tmp_path):
    """后台追加不冒充提问，超长轮次从实际截点继续，不会无界扫描。"""
    with closing(MessageLog(tmp_path / "sessions.db")) as log:
        for author, count in [("user", 1), ("scheduler", TURN_PAGE_MAX_MESSAGES + 1)]:
            writer = log.writer("s", author=author, source="conversation", body_types=(Input,),
                                content={"text": lambda _: ContentReferences()})
            for number in range(count):
                writer.append(f"{author}-{number}", Input((ContentPart("text", str(number)),)))
        app = create_chat_app(workspace=tmp_path, channel=WebChatChannel(), messages=log.catalog())
        with TestClient(app) as client:
            url = "/api/chat/sessions/s/messages"
            tail = client.get(url, params={"align_turns": True}).json()
            assert tail["before_seq"] == 2 and len(tail["items"]) == TURN_PAGE_MAX_MESSAGES
            first = client.get(url, params={"align_turns": True, "before_seq": tail["before_seq"]}).json()
            assert [row["id"] for row in first["items"]] == ["user-0", "scheduler-0"]
            assert not first["has_more"]
