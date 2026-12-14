"""临时账本上的聊天查找，覆盖正文、工具位置和分页快照。"""

from contextlib import closing

from fastapi.testclient import TestClient

from plugins.akashic_clients.chat_api import create_chat_app
from plugins.akashic_clients.web_chat import WebChatChannel
from plugins.ledger.contract import ContentPart, ContentReferences, Output, ToolCall
from plugins.ledger.log import MessageLog


def test_search_scope_and_earlier_results(tmp_path):
    """正文格式、原文和工具说明都可定位，续页不被新消息挤走。"""
    with closing(MessageLog(tmp_path / "sessions.db")) as log:
        log.save_binding("tool", {"artifact": "test"})
        writer = log.writer("s", author="assistant", source="conversation", body_types=(Output,),
                            content={"text": lambda _: ContentReferences()}, check_call=lambda _: None)
        writer.append("old", Output((ContentPart("text", "**模型**：**66.7%** 与 `a**b`"),), "complete"))
        writer.append("calls", Output((ToolCall("tool", {"command": "仅参数"}),
                                       ToolCall("tool", {"description": "查看模型 JSON 字段"})), "continue"))
        writer.append("new", Output((ContentPart("text", "模型与模型"),), "complete"))
        app = create_chat_app(workspace=tmp_path, channel=WebChatChannel(), messages=log.catalog())
        with TestClient(app) as client:
            def search(q, **params):
                response = client.get("/api/chat/sessions/s/search", params={"q": q, **params})
                response.raise_for_status()
                return response.json()

            first = search("模型", limit=1)
            assert first["total"] == 2 and first["items"][0]["count"] == 2
            assert search("模型：66.7%")["items"][0]["match"] == "模型：66.7%"
            assert search("模型**：**66.7%")["items"][0]["kind"] == "source"
            assert search("a**b")["items"][0]["kind"] == "output"
            assert search("JSON 字段")["total"] == search("仅参数", tools=True)["total"] == 0
            assert search("查看模型 JSON 字段", tools=True)["items"][0]["part_index"] == 1
            writer.append("latest", Output((ContentPart("text", "模型"),), "complete"))
            page = search("模型", offset=1, limit=1, through_seq=first["through_seq"])
            assert page["total"] == 2 and page["items"][0]["message_id"] == "old"
