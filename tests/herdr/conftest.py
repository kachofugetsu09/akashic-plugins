"""Herdr 测试不接管用户正在使用的本机桥接。"""

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def herdr_test_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """轻桥按 HOME 绑定默认 socket，子进程也必须继承独立目录。"""
    monkeypatch.setenv("HOME", str(tmp_path))
