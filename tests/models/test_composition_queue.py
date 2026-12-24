"""构成统计异步写入，读与关闭都要等已有任务。"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import threading

import pytest

from plugins.models.composition import CompositionLog, Parts, _MAX_PENDING


@pytest.mark.parametrize("read", ["first", "since", "get", "close"])
def test_pending_writes_visible(tmp_path: Path, read: str):
    path = tmp_path / "composition.db"
    threads = set(threading.enumerate())
    data = {str(i): {"user": {"": i}} for i in range(20)}
    with closing(CompositionLog(path)) as log:
        with ThreadPoolExecutor(max_workers=4) as senders:
            def send(key: str):
                log.enqueue(key, lambda: data[key])

            list(senders.map(send, data))
        if read == "first":
            assert log.first()
        elif read == "since":
            assert dict(log.since("", 20)) == data
        elif read == "get":
            assert log.get(data) == data
    assert not [t for t in set(threading.enumerate()) - threads if t.name.startswith("model-composition")]
    with closing(CompositionLog(path)) as reopened:
        assert reopened.get(data) == data


def test_bounded_fifo_and_failure_isolation(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    release = threading.Event()
    started = threading.Event()
    order: list[int] = []

    def record(i: int) -> Parts:
        order.append(i)
        if i == 0:
            started.set()
            assert release.wait(5)
        if i == 1:
            raise ValueError("private-prompt")
        if i == 2:
            raise asyncio.CancelledError("private-prompt")
        return {"user": {"": i}}

    with closing(CompositionLog(tmp_path / "composition.db")) as log:
        try:
            log.enqueue("0", lambda: record(0))
            assert started.wait(5)
            for i in range(1, _MAX_PENDING + 1):
                log.enqueue(str(i), lambda i=i: record(i))
            assert order == [0]
        finally:
            release.set()
        assert len(log.since("", 1000)) == _MAX_PENDING - 2
        assert order == list(range(_MAX_PENDING))
    log.enqueue("private-prompt", lambda: record(-1))
    assert "private-prompt" not in caplog.text
    assert "queue full" in caplog.text and "ValueError" in caplog.text and "CancelledError" in caplog.text
    assert -1 not in order
