from contextlib import closing
from dataclasses import replace

import pytest

from plugins.delivery.records import DeliveryRecords
from plugins.ledger.contract import Input, MessageConflict
from plugins.ledger.log import MessageLog


@pytest.mark.asyncio
async def test_batch_checks_every_message_before_advancing_cursor(tmp_path):
    with closing(MessageLog(tmp_path / "sessions.db")) as log:
        writer = log.writer("s", author="user", source="chat", body_types=(Input,), content={})
        a, b, c = (writer.append(key, Input(())) for key in "abc")
        records = DeliveryRecords(log.owner("delivery"), "policy")
        reader = log.reader("s")
        for sinks in ((), None):
            with pytest.raises(MessageConflict):
                await records.consume_batch_async(reader, ((a, sinks), (c, sinks)))
            with pytest.raises(ValueError):
                await records.consume_batch_async(reader, ((a, sinks), (replace(b, author="other"), sinks)))
            assert records.cursor("s") == -1
            assert records.selection("a") is None
        items = ((a, ()), (b, None), (c, ()))
        selected = await records.consume_batch_async(reader, items)
        assert selected[0] is not None and selected[1] is None and selected[2] is not None
        assert records.cursor("s") == 2
        assert await records.consume_batch_async(reader, items) == selected
        with pytest.raises(ValueError, match="原消息"):
            await records.consume_async(reader, replace(a, source="other"), ())
