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


@pytest.mark.asyncio
async def test_selection_only_survives_a_committed_batch(tmp_path):
    with closing(MessageLog(tmp_path / "sessions.db")) as log:
        writer = log.writer("s", author="user", source="chat", body_types=(Input,), content={})
        a, _, c = (writer.append(key, Input(())) for key in "abc")
        state = log.owner("delivery")
        records = DeliveryRecords(state, "policy")
        reader = log.reader("s")
        # The second read sees a in the same transaction. The gap then rolls it back.
        with pytest.raises(MessageConflict):
            await records.consume_batch_async(reader, ((a, ()), (a, ()), (c, ())))
        assert records.selection("a") is None
        selected = await DeliveryRecords(state, "other").reject_async(reader, a, "no route")
        assert records.selection("a") == selected
        with pytest.raises(PermissionError, match="另一个恢复 owner"):
            await records.prepare_async(reader, a, ())


def test_old_unknown_receipt_read_keeps_original_row(tmp_path):
    from plugins.delivery.records import read_delivery

    with closing(MessageLog(tmp_path / "sessions.db")) as log:
        state = log.owner("delivery")
        old = {"phase": "unknown", "sink": {"name": "s", "binding_id": "b", "address": "a"},
               "receipt": {"status": "unknown", "provider_ids": ["id"]}}
        row = state.transact(lambda tx: tx.save("old", old, expected_version=None))
        delivery = read_delivery(row.value)
        assert delivery.phase == "failed" and delivery.receipt.status == "failed"
        assert delivery.receipt.provider_ids == ("id",)
        assert state.read("old") == row and row.value["phase"] == "unknown"
        with pytest.raises(ValueError, match="旧发送阶段"):
            read_delivery({**old, "receipt": {"status": "delivered"}})


@pytest.mark.asyncio
async def test_first_route_and_destination_cannot_be_replaced(tmp_path):
    from plugins.delivery.api import Sink

    with closing(MessageLog(tmp_path / "sessions.db")) as log:
        writer = log.writer("s", author="user", source="chat", body_types=(Input,), content={})
        msg = writer.append("a", Input(()))
        records = DeliveryRecords(log.owner("delivery"), "policy")
        reader = log.reader("s")
        sink = Sink(name="out", binding_id="first", address="a")
        selected = await records.prepare_async(reader, msg, (sink,))
        assert await records.prepare_async(reader, msg, ()) == selected
        with pytest.raises(MessageConflict, match="原发送不能更换"):
            await records.add_async("a", sink.model_copy(update={"binding_id": "other"}))
        assert records.read("a", "out")[1].sink == sink
        assert DeliveryRecords(log.owner("delivery"), "policy").selection("a") == selected


@pytest.mark.asyncio
async def test_conflicting_destination_does_not_publish_rolled_back_selection(tmp_path):
    from plugins.delivery.api import Sink
    from plugins.delivery.records import Delivery, delivery_key

    with closing(MessageLog(tmp_path / "sessions.db")) as log:
        writer = log.writer("s", author="user", source="chat", body_types=(Input,), content={})
        msg = writer.append("a", Input(()))
        state = log.owner("delivery")
        records = DeliveryRecords(state, "policy")
        sink = Sink(name="out", binding_id="first", address="a")
        prior = Delivery(sink=sink, phase="prepared")
        state.transact(lambda tx: tx.save(delivery_key("a", "out"), prior.model_dump(mode="json"),
                                          expected_version=None))
        with pytest.raises(MessageConflict, match="原发送不能更换"):
            await records.prepare_async(log.reader("s"), msg, (sink.model_copy(update={"address": "b"}),))
        assert records.selection("a") is None
