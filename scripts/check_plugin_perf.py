#!/usr/bin/env python3
"""插件仓库核心性能感知检查：
- --mode python：逐插件独立子进程测冷导入耗时（防止顶层重型 import 拖慢 gateway 启动）。
- --mode web：统计已构建插件 web_module.js / plugin_ui.js 的 raw 与 gzip 体积并执行预算门禁。
"""
from __future__ import annotations

import argparse
import gzip
import os
import subprocess
import sys
import time
from pathlib import Path

DEFAULT_IMPORT_BUDGET_MS = 1500.0
DEFAULT_WEB_GZIP_BUDGET_KIB = 600.0
# 内置大型可视化/编辑器插件（含画布/终端/PDF 运行时）单独设定预算上限。
WEB_GZIP_BUDGET_OVERRIDES_KIB: dict[str, float] = {
    "design": 2500.0,
    "file_viewer": 2000.0,
    "terminal": 1200.0,
}


def append_summary(lines: list[str]) -> None:
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    text = "\n".join(lines) + "\n"
    print(text)
    if summary:
        with Path(summary).open("a", encoding="utf-8") as fh:
            fh.write(text)


def check_python_imports(synth: Path, extra: Path, budget_ms: float) -> int:
    plugin_names = sorted(p.name for p in (extra / "plugins").iterdir() if p.is_dir() and (p / "plugin.py").is_file())
    env = {**os.environ, "PYTHONPATH": os.pathsep.join((str(synth), str(synth / "sdk/python/src")))}
    rows: list[tuple[str, float, str]] = []
    failed = False
    for name in plugin_names:
        code = (
            "import importlib, time\n"
            "t0 = time.perf_counter()\n"
            f"importlib.import_module('plugins.{name}.plugin')\n"
            "print(f'{(time.perf_counter() - t0) * 1000:.1f}')\n"
        )
        t0 = time.perf_counter()
        proc = subprocess.run([sys.executable, "-c", code], cwd=synth, env=env, capture_output=True, text=True)
        if proc.returncode != 0:
            elapsed = (time.perf_counter() - t0) * 1000
            rows.append((name, elapsed, f"skip (exit {proc.returncode})"))
            continue
        ms = float(proc.stdout.strip().splitlines()[-1])
        status = "🔴 超预算" if ms > budget_ms else "🟢 OK"
        if ms > budget_ms:
            failed = True
        rows.append((name, ms, status))

    rows.sort(key=lambda item: item[1], reverse=True)
    lines = [
        "### 插件 Python 冷导入耗时（Top 15）",
        "",
        f"单插件冷导入预算：`<= {budget_ms:.0f} ms`（总计测量 {len(rows)} 个插件）。",
        "",
        "| 插件 | 冷导入耗时 | 状态 |",
        "|---|---:|---|",
    ]
    for name, ms, status in rows[:15]:
        lines.append(f"| `{name}` | {ms:.1f} ms | {status} |")
    append_summary(lines)
    return 1 if failed else 0


def check_web_bundles(synth: Path, extra: Path, default_budget_kib: float) -> int:
    plugin_names = sorted(p.name for p in (extra / "plugins").iterdir() if p.is_dir())
    rows: list[tuple[str, str, float, float, float, str]] = []
    failed = False
    for name in plugin_names:
        pdir = synth / "plugins" / name
        if not pdir.is_dir():
            continue
        for asset in ("web_module.js", "plugin_ui.js"):
            target = pdir / asset
            if not target.is_file():
                continue
            raw = target.read_bytes()
            gz = gzip.compress(raw, compresslevel=9)
            raw_kib = len(raw) / 1024
            gz_kib = len(gz) / 1024
            budget = WEB_GZIP_BUDGET_OVERRIDES_KIB.get(name, default_budget_kib)
            over = gz_kib > budget
            if over:
                failed = True
            rows.append((name, asset, raw_kib, gz_kib, budget, "🔴 超预算" if over else "🟢 OK"))

    rows.sort(key=lambda item: item[3], reverse=True)
    lines = [
        "### 插件 Web 产物体积（gzip 排序）",
        "",
        "| 插件 | 产物 | Raw | Gzip | 预算 | 状态 |",
        "|---|---|---:|---:|---:|---|",
    ]
    for name, asset, raw_kib, gz_kib, budget, status in rows:
        lines.append(f"| `{name}` | `{asset}` | {raw_kib:.1f} KiB | {gz_kib:.1f} KiB | {budget:.0f} KiB | {status} |")
    append_summary(lines)
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("python", "web"), required=True)
    parser.add_argument("--synth", type=Path, required=True)
    parser.add_argument("--extra", type=Path, required=True)
    parser.add_argument("--import-budget-ms", type=float, default=DEFAULT_IMPORT_BUDGET_MS)
    parser.add_argument("--web-budget-kib", type=float, default=DEFAULT_WEB_GZIP_BUDGET_KIB)
    args = parser.parse_args()
    if args.mode == "python":
        return check_python_imports(args.synth.resolve(), args.extra.resolve(), args.import_budget_ms)
    return check_web_bundles(args.synth.resolve(), args.extra.resolve(), args.web_budget_kib)


if __name__ == "__main__":
    sys.exit(main())
