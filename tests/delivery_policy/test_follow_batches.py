"""用真实日志与投递事务验证追赶时的唤醒。"""
import asyncio
from contextlib import asynccontextmanager

import pytest

from agent.plugin_composition import CompositionRoot
from agent.plugin_composition.tasks import Tasks
from plugins.delivery.execution import Deliveries
from plugins.delivery.records import DeliveryRecords
from plugins.delivery_policy.follow import follow
from plugins.ledger.contract import Output
from plugins.ledger.log import MessageLog, MessageReader


@pytest.mark.asyncio
async def test_output_during_commit_and_page_boundary(tmp_path, monkeypatch):
    log = MessageLog(tmp_path / "sessions.db")
    root = CompositionRoot("delivery-batch")
    tasks = Tasks()
    records = DeliveryRecords(log.owner("delivery"), "policy")
    entered, release, caught_up = asyncio.Event(), asyncio.Event(), asyncio.Event()
    batches, reads = [], []

    @asynccontextmanager
    async def unused(binding):
        pytest.fail("零目标选择不能触发发送")
        yield

    delivery = Deliveries(records, log.catalog(), tasks, unused, task_key="delivery")
    writer = log.writer("s", author="assistant", source="conversation", body_types=(Output,), content={})
    consume = delivery.consume_batch_async
    read = MessageReader.read

    def observe_read(self, **kwargs):
        # drive 追赶无序号上界，事务内的顺序校验也可能刚好读满 100 条。
        if kwargs.get("limit") == 100 and kwargs.get("through_seq") is None:
            reads.append(kwargs["after_seq"])
        return read(self, **kwargs)

    async def observe_commit(reader, items, **kwargs):
        if not batches:
            entered.set()
            await release.wait()
        selected = await consume(reader, items, **kwargs)
        batches.append(len(items))
        if records.cursor("s") == 101:
            caught_up.set()
        return selected

    monkeypatch.setattr(MessageReader, "read", observe_read)
    monkeypatch.setattr(delivery, "consume_batch_async", observe_commit)
    writer.append("0", Output((), "complete"))
    job = asyncio.create_task(follow(root.context, log.catalog(), lambda: delivery, lambda r, m: ()))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        for i in range(1, 102):
            writer.append(str(i), Output((), "complete"))
        release.set()
        await asyncio.wait_for(caught_up.wait(), 5)
        assert batches == [1, 100, 1]
        assert reads == [-1, 0, 100]
        assert DeliveryRecords(log.owner("delivery"), "policy").cursor("s") == 101
    finally:
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)
        await tasks.close()
        await root.dispose()
        log.close()
