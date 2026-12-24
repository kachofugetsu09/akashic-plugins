"""Exercise the UI registry's asset boundary with real modules and on-disk facts."""

import sys
from pathlib import Path

import pytest

from plugins.ui.web import resolve_web_module

ENTRY = "web_module.js"
ACTIVATE = "export function activate(ctx) {}"


@pytest.mark.parametrize(
    ("source", "error"),
    [
        ("export function activate(){ return () => import('react') }", "不得动态 import"),
        ("if (true) { import 'unknown' } " + ACTIVATE, "只能 import Host SDK"),
        ("if (true) { export * from 'react' } " + ACTIVATE, "不得从其他 module 导出"),
        ("export async function activate() {}", "一个同步 activate"),
        ("export default function activate() {}", "一个同步 activate"),
        ("export const other = 1", "一个同步 activate"),
        (ACTIVATE + ACTIVATE, "一个同步 activate"),
        ("export { activate } from 'react'", "不得从其他 module 导出"),
    ],
)
def test_invalid_entry(tmp_path: Path, source: str, error: str) -> None:
    (tmp_path / ENTRY).write_text(source, encoding="utf-8")
    with pytest.raises(RuntimeError, match=error):
        resolve_web_module(tmp_path, ENTRY)


def test_utf8_export_alias(tmp_path: Path) -> None:
    source = "/* 中文 */ import 'react'; export { 启动 as activate }; const 启动 = () => {}"
    (tmp_path / ENTRY).write_text(source, encoding="utf-8")
    asset = resolve_web_module(tmp_path, ENTRY)
    assert asset is not None and asset.module_bytes == len(source.encode())


@pytest.fixture
def chunk(tmp_path: Path) -> Path:
    (tmp_path / ENTRY).write_text("import './static/web/a.js'; " + ACTIVATE, encoding="utf-8")
    (tmp_path / "web_module.json").write_text('{"kind":"bundle"}', encoding="utf-8")
    folder = tmp_path / "static/web"
    folder.mkdir(parents=True)
    (folder / "a.js").write_bytes(b"export const a = 1")
    return folder / "a.js"


def test_bundle_facts(tmp_path: Path, chunk: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Check cache reuse, content changes and removal of a direct entry dependency."""
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    facts = tmp_path / "facts"

    # 1. Reuse both successful checks without replacing their files.
    first = resolve_web_module(tmp_path, ENTRY, fact_root=facts)
    assert first is not None and first.bundle is not None
    saved = {p: p.stat().st_ino for p in facts.rglob("*.json")}
    assert len(saved) == 2
    assert resolve_web_module(tmp_path, ENTRY, fact_root=facts) == first
    assert {p: p.stat().st_ino for p in facts.rglob("*.json")} == saved

    # 2. Even a change outside the entry's imports invalidates both facts.
    other = chunk.with_name("other.mjs")
    other.write_bytes(b"const x = 1")
    changed = resolve_web_module(tmp_path, ENTRY, fact_root=facts)
    assert changed is not None and changed.bundle is not None
    assert changed.bundle.digest != first.bundle.digest
    assert len(list(facts.rglob("*.json"))) == 4
    other.write_bytes(b"const x = 2")
    updated = resolve_web_module(tmp_path, ENTRY, fact_root=facts)
    assert updated is not None and updated.bundle is not None
    assert updated.bundle.digest != changed.bundle.digest
    assert len(list(facts.rglob("*.json"))) == 6

    # 3. The unchanged entry must fail once its dependency disappears.
    chunk.unlink()
    with pytest.raises(RuntimeError, match="只能 import Host SDK"):
        resolve_web_module(tmp_path, ENTRY, fact_root=facts)


@pytest.mark.parametrize(
    ("body", "error"),
    [
        (b"const = ;", "无效的 Web 分块"),
        (b"function load(p){return import(p)}", "动态导入必须使用字面量"),
        (b"import('../outside.js')", "导入越界或缺失"),
        (b"export * from './missing.js'", "导入越界或缺失"),
        (b"import './missing.js'", "导入越界或缺失"),
    ],
)
def test_invalid_chunk(tmp_path: Path, chunk: Path, body: bytes, error: str) -> None:
    chunk.with_name("b.mjs").write_bytes(body)
    with pytest.raises(RuntimeError, match=error):
        resolve_web_module(tmp_path, ENTRY)
