#!/usr/bin/env python3
"""插件仓库核心性能感知检查：
- --mode python：逐插件独立子进程测冷导入耗时（防止顶层重型 import 拖慢 gateway 启动），任何导入失败或超时均报错。
- --mode web：统计已构建插件 Web 入口（web_module/plugin_ui/runner_ui/message_ui）及 static 资源的 raw/gzip 体积并执行预算门禁。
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
DEFAULT_IMPORT_TIMEOUT_S = 15.0
DEFAULT_WEB_GZIP_BUDGET_KIB = 100.0
ENTRY_ASSETS = ("web_module.js", "plugin_ui.js", "runner_ui.js", "message_ui.js")
# 基于当前实测总 gzip 体积 +15% 设定预算上限（含入口与 static 资源）。
WEB_GZIP_BUDGET_OVERRIDES_KIB: dict[str, float] = {
    # 两个首次作为独立包交付的完整应用，迁移实测 3023 / 144 KiB。
    "akashic_clients": 3480.0,
    "ui": 166.0,
    "design": 7000.0,
    "file_viewer": 4800.0,
    "kubai_icons": 660.0,
    "terminal": 180.0,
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
    if not plugin_names:
        print("未发现可测量的插件 plugin.py", file=sys.stderr)
        return 1
    env = {**os.environ, "PYTHONPATH": os.pathsep.join((str(synth), str(synth / "sdk/python/src")))}
    rows: list[tuple[str, float, str]] = []
    errors: list[str] = []
    failed = False
    for name in plugin_names:
        code = (
            "import importlib, time\n"
            "t0 = time.perf_counter()\n"
            f"importlib.import_module('plugins.{name}.plugin')\n"
            "print(f'{(time.perf_counter() - t0) * 1000:.1f}')\n"
        )
        t0 = time.perf_counter()
        try:
            proc = subprocess.run(
                [sys.executable, "-c", code],
                cwd=synth,
                check=False,
                env=env,
                capture_output=True,
                text=True,
                timeout=DEFAULT_IMPORT_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired:
            failed = True
            rows.append((name, DEFAULT_IMPORT_TIMEOUT_S * 1000, "🔴 超时"))
            errors.append(f"{name}: 冷导入超时 (>{DEFAULT_IMPORT_TIMEOUT_S:.0f}s)")
            continue
        if proc.returncode != 0:
            elapsed = (time.perf_counter() - t0) * 1000
            failed = True
            err_line = (proc.stderr or proc.stdout).strip().splitlines()[-1] if (proc.stderr or proc.stdout).strip() else f"exit {proc.returncode}"
            rows.append((name, elapsed, f"🔴 导入失败 (exit {proc.returncode})"))
            errors.append(f"{name}: {err_line}")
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
        f"单插件冷导入预算：`<= {budget_ms:.0f} ms`（有效测量 {len(rows) - len(errors)}/{len(rows)} 个插件）。",
        "",
        "| 插件 | 冷导入耗时 | 状态 |",
        "|---|---:|---|",
    ]
    for name, ms, status in rows[:15]:
        lines.append(f"| `{name}` | {ms:.1f} ms | {status} |")
    if errors:
        lines += ["", "#### 冷导入失败列表", ""] + [f"- `{item}`" for item in errors]
    append_summary(lines)
    return 1 if failed else 0


def _collect_plugin_web_assets(pdir: Path) -> list[Path]:
    assets: list[Path] = []
    for name in ENTRY_ASSETS:
        target = pdir / name
        if target.is_file():
            assets.append(target)
    static_dir = pdir / "static"
    if static_dir.is_dir():
        for path in sorted(static_dir.rglob("*")):
            if path.is_file() and path.suffix in {".js", ".mjs", ".css", ".wasm"}:
                assets.append(path)
    return assets


def check_web_bundles(synth: Path, extra: Path, default_budget_kib: float) -> int:
    plugin_names = sorted(p.name for p in (extra / "plugins").iterdir() if p.is_dir())
    rows: list[tuple[str, int, float, float, float, str]] = []
    failed = False
    for name in plugin_names:
        pdir = synth / "plugins" / name
        if not pdir.is_dir():
            continue
        assets = _collect_plugin_web_assets(pdir)
        if not assets:
            continue
        raw_total = 0
        gz_total = 0
        for asset in assets:
            raw = asset.read_bytes()
            raw_total += len(raw)
            gz_total += len(gzip.compress(raw, compresslevel=9))
        raw_kib = raw_total / 1024
        gz_kib = gz_total / 1024
        budget = WEB_GZIP_BUDGET_OVERRIDES_KIB.get(name, default_budget_kib)
        over = gz_kib > budget
        if over:
            failed = True
        rows.append((name, len(assets), raw_kib, gz_kib, budget, "🔴 超预算" if over else "🟢 OK"))

    if not rows:
        print("未发现任何已构建的插件 Web 产物（可能构建未产出）", file=sys.stderr)
        return 1

    rows.sort(key=lambda item: item[3], reverse=True)
    lines = [
        "### 插件 Web 产物体积汇总（含入口与 static 资源，按 gzip 排序）",
        "",
        "| 插件 | 文件数 | Raw 总计 | Gzip 总计 | 预算 | 状态 |",
        "|---|---:|---:|---:|---:|---|",
    ]
    for name, count, raw_kib, gz_kib, budget, status in rows:
        lines.append(f"| `{name}` | {count} | {raw_kib:.1f} KiB | {gz_kib:.1f} KiB | {budget:.0f} KiB | {status} |")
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
