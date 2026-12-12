#!/usr/bin/env python3
"""官方插件的合成门禁、独立前端构建、确定性 release/index 和带租约发布。"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import time
import tomllib


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from extra_index import build_index  # noqa: E402
from release_package import stage_tree  # noqa: E402


# 运行命令；失败直接抛出，输出透传。
def run(*args: str, cwd: Path | None = None, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(args, cwd=cwd, env={**os.environ, **(env or {})}, check=True,
                            stdout=subprocess.PIPE, text=True)
    return result.stdout.strip()


# extra 里的插件名：plugins/ 下的子目录。
def plugin_names(root: Path = ROOT) -> list[str]:
    return sorted(p.name for p in (root / "plugins").iterdir() if p.is_dir() and not p.name.startswith((".", "_")))


# 仅借用固定的 SDK、测试环境和门禁；Core 中可能仍有旧版同名目录，不能合并。
def compose(core: Path, ref: str, out: Path) -> None:
    out.mkdir(parents=True)
    archive = subprocess.run(["git", "archive", "--format=tar", ref], cwd=core, check=True, stdout=subprocess.PIPE).stdout
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as stream:
        stream.extractall(out, filter="data")
    ignore = shutil.ignore_patterns("node_modules", ".generated", ".build-staging", "__pycache__", "*.pyc", ".venv", ".pytest_cache")
    for name in ("plugins", "frontend", "packages", "types"):
        target = out / name
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(ROOT / name, target, ignore=ignore)
    for name in (".oxlintrc.json", "components.json", "eslint.config.js", "package.json", "package-lock.json",
                 "tsconfig.json", "groups.toml", "extra_tiers.toml", "interaction_parity.extra.json"):
        shutil.copy(ROOT / name, out / name)
    for old in (out / "scripts").glob("*.mjs"):
        old.unlink()
    for source in (ROOT / "scripts").iterdir():
        if source.is_file() and source.suffix in (".mjs", ".py"):
            shutil.copy(source, out / "scripts")
        elif source.is_dir() and not source.name.startswith((".", "_")):
            target = out / "scripts" / source.name
            if target.exists():
                shutil.rmtree(target)
            shutil.copytree(source, target, ignore=ignore)
    shutil.copytree(ROOT / "tests", out / "tests", dirs_exist_ok=True, ignore=ignore)
    # 门禁用 git ls-files；构建从此索引读取未生成前的源码，不需要提交或操作两边工作区。
    run("git", "init", "-q", "-b", "compose", cwd=out)
    files = subprocess.check_output(["git", "ls-files", "--others", "-z"], cwd=out)
    subprocess.run(["git", "update-index", "--add", "-z", "--stdin"], input=files, cwd=out, check=True)


# 分支名到提交 SHA；分支不存在的不出现。
def release_heads(bare: Path) -> dict[str, str]:
    out = run("git", "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads/release/", cwd=bare)
    return dict(line.split() for line in out.splitlines())


# index 分支的固定身份与时间：与 release 分支同一套规则，提交只由 tree 决定。
_INDEX_ENV = {
    "GIT_AUTHOR_NAME": "Akashic release", "GIT_AUTHOR_EMAIL": "release@akashic.invalid",
    "GIT_COMMITTER_NAME": "Akashic release", "GIT_COMMITTER_EMAIL": "release@akashic.invalid",
    "GIT_AUTHOR_DATE": "2000-01-01T00:00:00+0000", "GIT_COMMITTER_DATE": "2000-01-01T00:00:00+0000",
}


# 把 index.json 写成只含这一个文件的无父提交；内容不变则不推进分支。返回与 release 行同形的状态行。
def publish_index(bare: Path, text: str, old: str) -> dict[str, str]:
    blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=bare, input=text, check=True,
                          stdout=subprocess.PIPE, text=True).stdout.strip()
    tree = subprocess.run(["git", "mktree"], cwd=bare, input=f"100644 blob {blob}\tindex.json\n", check=True,
                          stdout=subprocess.PIPE, text=True).stdout.strip()
    old_tree = run("git", "rev-parse", f"{old}^{{tree}}", cwd=bare) if old else ""
    if old_tree == tree:
        return {"name": "index", "branch": "index", "tree": tree, "sha": old, "status": "unchanged", "old": old}
    sha = run("git", "-c", "commit.gpgSign=false", "commit-tree", tree, "-m", f"index {tree}\n", cwd=bare, env=_INDEX_ENV)
    _ = run("git", "update-ref", "refs/heads/index", sha, old or "0" * 40, cwd=bare)
    return {"name": "index", "branch": "index", "tree": tree, "sha": sha, "status": "updated", "old": old}


def build_releases(synth: Path, bare: Path, before: dict[str, str]) -> tuple[list[dict[str, str]], str]:
    # 使用固定版本的静态清单校验，不导入插件运行代码。
    sys.path.insert(0, str(synth))
    from agent.plugins.static_manifest import load_static_plugin_manifest
    from agent.plugins.package_index import parse_index

    source = run("git", "write-tree", cwd=synth)
    subprocess.run(["npm", "run", "build"], cwd=synth, env={**os.environ, "CI": "1"}, check=True)

    def stage(name: str) -> tuple[str, str]:
        return stage_tree(synth, source, name, bare, load_static_plugin_manifest)

    with ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 4)) as pool:
        staged = list(pool.map(stage, plugin_names(synth)))
    absorbed = tomllib.loads((synth / "bundles/absorbed.toml").read_text(encoding="utf-8"))["absorbed"]
    for plugin, _ in staged:
        if f"{plugin}@release" in absorbed:
            raise ValueError(f"不可重新发布已吸收的插件：{plugin}")
    rows = []
    for plugin, tree in staged:
        branch = f"release/{plugin}"
        old = before.get(branch, "")
        same = bool(old) and run("git", "rev-parse", f"{old}^{{tree}}", cwd=bare) == tree
        sha = old
        if not same:
            sha = run("git", "-c", "commit.gpgSign=false", "commit-tree", tree, "-m", f"release {plugin} {tree}\n",
                      cwd=bare, env=_INDEX_ENV)
            run("git", "update-ref", f"refs/heads/{branch}", sha, old or "0" * 40, cwd=bare)
        rows.append({"name": plugin, "branch": branch, "tree": tree, "sha": sha, "old": old,
                     "status": "unchanged" if same else "updated"})
    # 使用消费者同一套约束检查格式、引用、依赖闭包和环。
    text = build_index(synth, bare)
    parse_index(text, "")
    return rows, text


# 构建：先把远端已有 release 分支取进裸仓库（tree 对比的基准），再生成 release 分支与发布计划。
def build(core: Path, synth: Path, bare: Path, remote: str | None, plan: Path) -> None:
    if not (bare / "HEAD").is_file():
        run("git", "init", "-q", "--bare", "--initial-branch=index", str(bare))
    if run("git", "rev-parse", "--is-bare-repository", cwd=bare) != "true":
        raise ValueError(f"发布输出必须是裸仓库: {bare}")
    # 并发 stage_tree 向同一裸仓库写入松散对象：关闭自动 gc/maintenance，避免后台维护竞态。
    run("git", "config", "gc.auto", "0", cwd=bare)
    run("git", "config", "maintenance.auto", "false", cwd=bare)

    if remote:
        refs = run("git", "ls-remote", "--heads", remote, "refs/heads/release/*", "refs/heads/index", cwd=bare)
        wanted = [line.split("\t")[1] for line in refs.splitlines()]
        if wanted:
            run("git", "fetch", "-q", "--no-auto-maintenance", "--no-tags", "--depth=1", remote,
                *(f"+{ref}:{ref}" for ref in wanted), cwd=bare)
    before = release_heads(bare)
    old_index = run("git", "for-each-ref", "--format=%(objectname)", "refs/heads/index", cwd=bare)
    rows, text = build_releases(synth, bare, before)
    # release 与 index 在同一次带租约的原子推送中更新。
    rows.append(publish_index(bare, text, old_index))
    plan.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(rows, ensure_ascii=False, indent=2))


# 并发执行 CI 检查与 release 分支构建；scope 支持 all / python / web。
def verify(
    core: Path,
    synth: Path,
    bare: Path | None,
    remote: str | None,
    plan: Path | None,
    scope: str = "all",
) -> None:
    names = plugin_names(synth)
    plugin_paths = [f"plugins/{name}" for name in names]
    test_dirs = [f"tests/{p.name}" for p in sorted((ROOT / "tests").iterdir())
                 if not p.name.startswith((".", "_")) and (p.is_dir() or p.name.startswith("test_"))]

    tasks: list[tuple[str, list[list[str]], Path]] = []

    if scope in ("all", "python", "static"):
        tasks.append(("Plugin boundary gate", [[sys.executable, "scripts/plugin_boundary.py", "check"]], synth))
        tasks.append(("User interface and agent operations stay one-to-one", [
            [sys.executable, "scripts/check_interaction_parity.py", "self-test"],
            [sys.executable, "scripts/check_interaction_parity.py", "check"],
        ], synth))
        tasks.append(("Check bundled wheels", [[
            sys.executable, str(ROOT / "scripts/bundled_wheels.py"), "check", "--lock", str(ROOT / "wheels.lock.json"),
        ]], ROOT))

    if scope in ("all", "python", "lint"):
        pyright_cmd = ["pyright", "--threads", "--level", "error", *plugin_paths] if scope == "lint" else [
            "pyright", "--threads", "2", "--level", "error", *plugin_paths,
        ]
        tasks.append(("Lint and type check Python", [
            ["ruff", "check", *plugin_paths],
            pyright_cmd,
        ], synth))
        tasks.append(("Check in-process dependencies", [[
            sys.executable, str(ROOT / "scripts/check_inprocess.py"),
            "docker/host-runtime/requirements.lock", str(synth / "plugins"),
        ]], synth))

    if scope in ("all", "python", "test"):
        pytest_cmd = [sys.executable, "-m", "pytest", "-q", *(["-n", "2"] if scope == "test" else []), *test_dirs]
        tasks.append(("Run plugin tests", [pytest_cmd] if test_dirs else [], synth))

    if scope in ("all", "web"):
        assert bare is not None and plan is not None
        build_cmd = [
            sys.executable, str(Path(__file__).resolve()), "build",
            "--core", str(core), "--synth", str(synth),
            "--bare", str(bare), "--plan", str(plan),
        ]
        if remote:
            build_cmd.extend(["--remote", remote])

        # 对源码执行 lint，再启动生成 JS 的构建，避免并发扫描半写入的制品。
        subprocess.run(["npm", "run", "lint:fast"], cwd=synth, check=True)
        tasks.append(("Build release branches", [build_cmd], ROOT))
        tasks.append(("Check frontend", [
            ["npm", "run", "typecheck"],
            ["npm", "run", "check:css-tokens"],
            ["npm", "run", "check:motion"],
            ["npm", "run", "check:frontend-boundary"],
            ["node", "scripts/webui-performance/run-build-baseline.mjs"],
        ], synth))

    def run_task(item: tuple[str, list[list[str]], Path]) -> tuple[str, int, float, str]:
        label, commands, cwd = item
        started = time.monotonic()
        if not commands:
            return label, 0, 0.0, "skipped (no targets)\n"
        chunks: list[str] = []
        for cmd in commands:
            proc = subprocess.run(cmd, cwd=cwd, check=False, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            if proc.stdout:
                chunks.append(proc.stdout)
            if proc.returncode != 0:
                return label, proc.returncode, time.monotonic() - started, "".join(chunks)
        return label, 0, time.monotonic() - started, "".join(chunks)

    total_start = time.monotonic()
    workers = min(len(tasks), max(2, os.cpu_count() or 2))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(run_task, tasks))
    total_elapsed = time.monotonic() - total_start

    failed: list[tuple[str, int, float, str]] = []
    print(f"=== CI verify[{scope}] summary (wall: {total_elapsed:.1f}s, workers: {workers}) ===")
    for label, code, elapsed, output in results:
        status = "PASS" if code == 0 else f"FAIL(exit={code})"
        print(f"  [{status:12s}] {elapsed:5.1f}s  {label}")
        if code != 0:
            failed.append((label, code, elapsed, output))
    for label, code, elapsed, output in results:
        if code == 0:
            print(f"::group::{label} ({elapsed:.1f}s)")
            if output:
                print(output, end="" if output.endswith("\n") else "\n")
            print("::endgroup::")
    for label, code, elapsed, output in failed:
        print(f"::error::{label} failed (exit={code}, {elapsed:.1f}s)")
        if output:
            print(output, end="" if output.endswith("\n") else "\n")
    if failed:
        raise SystemExit(1)


# 推送：只推 tree 变化的分支；远端必须仍停在构建时观察到的提交（租约），否则放弃，不覆盖更新的内容。
def push(bare: Path, remote: str, plan: Path) -> None:
    rows = [row for row in json.loads(plan.read_text(encoding="utf-8")) if row["status"] == "updated"]
    if not rows:
        return
    leases = [f"--force-with-lease=refs/heads/{row['branch']}:{row['old']}" for row in rows]
    refs = [f"{row['sha']}:refs/heads/{row['branch']}" for row in rows]
    run("git", "push", "--atomic", *leases, remote, *refs, cwd=bare)
    for row in rows:
        branch = row["branch"]
        print(f"pushed {branch} {row['old'] or '(new)'} -> {row['sha']}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    compose_p, build_p, verify_p, push_p = (sub.add_parser(n) for n in ("compose", "build", "verify", "push"))
    for item in (compose_p, build_p, verify_p):
        item.add_argument("--core", type=Path, required=True, help="固定版本的 Core 检出")
        item.add_argument("--synth", type=Path, required=True, help="合成源码目录（compose 输出、build 输入）")
    compose_p.add_argument("--ref", default=None, help="默认读 CORE_REF")
    for item in (build_p, push_p):
        item.add_argument("--bare", type=Path, required=True)
        item.add_argument("--plan", type=Path, required=True)
    verify_p.add_argument("--bare", type=Path, default=None)
    verify_p.add_argument("--plan", type=Path, default=None)
    verify_p.add_argument("--scope", choices=("all", "python", "static", "lint", "test", "web"), default="all")
    for item in (build_p, verify_p):
        item.add_argument("--remote", default=None)
    push_p.add_argument("--remote", required=True)
    args = parser.parse_args()
    if args.command == "compose":
        ref = args.ref or (ROOT / "CORE_REF").read_text(encoding="utf-8").strip()
        compose(args.core.resolve(), ref, args.synth.resolve())
    elif args.command == "build":
        build(args.core.resolve(), args.synth.resolve(), args.bare.resolve(), args.remote, args.plan.resolve())
    elif args.command == "verify":
        verify(
            args.core.resolve(),
            args.synth.resolve(),
            args.bare.resolve() if args.bare else None,
            args.remote,
            args.plan.resolve() if args.plan else None,
            scope=args.scope,
        )
    else:
        push(args.bare.resolve(), args.remote, args.plan.resolve())


if __name__ == "__main__":
    main()
