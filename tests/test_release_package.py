"""验证 stage_tree 的发布制品边界：排除前端源码与 node_modules，保留运行资产并精准覆盖本轮生成产物。"""
from __future__ import annotations

import ast
import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
from types import SimpleNamespace

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.release_package import stage_tree  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={
            "GIT_AUTHOR_NAME": "test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
            "PATH": "/usr/bin:/bin:/usr/local/bin",
        },
    )
    return proc.stdout.strip()


def _load_manifest(package: Path) -> SimpleNamespace:
    tree = ast.parse((package / "plugin.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name) and target.id == "name":
                return SimpleNamespace(name=ast.literal_eval(node.value))
    raise AssertionError(f"plugin.py 缺少 name 字段: {package}")


def _extract_tree(bare: Path, tree: str, destination: Path) -> None:
    archive = subprocess.check_output(["git", "archive", "--format=tar", tree], cwd=bare)
    destination.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as stream:
        stream.extractall(destination, filter="data")


def test_stage_tree_excludes_web_and_node_modules_and_overlays_generated(tmp_path: Path) -> None:
    synth = tmp_path / "synth"
    synth.mkdir()
    _ = _git(synth, "init", "-q", "-b", "main")

    plugin = synth / "plugins" / "demo"
    (plugin / "web" / "src").mkdir(parents=True)
    (plugin / "web" / "node_modules" / "pkg").mkdir(parents=True)
    (plugin / "skills" / "demo" / "web").mkdir(parents=True)
    _ = (plugin / "plugin.py").write_text('api_version = 3\nname = "demo"\nversion = "1.0.0"\ndesc = "d"\n', encoding="utf-8")
    _ = (plugin / "web" / "src" / "index.tsx").write_text("export const x = 1;\n", encoding="utf-8")
    _ = (plugin / "web" / "node_modules" / "pkg" / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")
    _ = (plugin / "skills" / "demo" / "web" / "guide.md").write_text("# skill web guide\n", encoding="utf-8")
    _ = (plugin / "web_module.js").write_text("/* hand-written */\n", encoding="utf-8")
    _ = (plugin / "frame.html").write_text("OLD_FRAME\n", encoding="utf-8")

    _ = _git(synth, "add", "-A", "-f")
    _ = _git(synth, "commit", "-q", "-m", "init")
    source = _git(synth, "write-tree")

    # 模拟本轮 npm build 在工作树 plugins/demo/ 下写出的产物与声明清单。
    (plugin / "static" / "chunks").mkdir(parents=True)
    _ = (plugin / "runner_ui.js").write_text("NEW_RUNNER_JS\n", encoding="utf-8")
    _ = (plugin / "runner_ui.css").write_text("NEW_RUNNER_CSS\n", encoding="utf-8")
    _ = (plugin / "frame.html").write_text("NEW_FRAME_BYTES\n", encoding="utf-8")
    _ = (plugin / "static" / "chunks" / "a.js").write_text("CHUNK_A\n", encoding="utf-8")
    _ = (plugin / ".akashic-generated-assets.json").write_text(json.dumps(["frame.html"]), encoding="utf-8")

    bare1 = tmp_path / "bare1.git"
    bare2 = tmp_path / "bare2.git"
    _ = _git(tmp_path, "init", "-q", "--bare", str(bare1))
    _ = _git(tmp_path, "init", "-q", "--bare", str(bare2))

    name1, tree1 = stage_tree(synth, source, "demo", bare1, _load_manifest)
    name2, tree2 = stage_tree(synth, source, "demo", bare2, _load_manifest)
    assert name1 == "demo"
    assert name2 == "demo"
    assert tree1 == tree2

    pkg1 = tmp_path / "pkg1"
    pkg2 = tmp_path / "pkg2"
    _extract_tree(bare1, tree1, pkg1)
    _extract_tree(bare2, tree2, pkg2)

    # 1. 排除插件根 web/、node_modules 与构建期清单；保留 skills/.../web/ 与手写 web_module.js。
    assert not (pkg1 / "web").exists()
    assert not (pkg1 / ".akashic-generated-assets.json").exists()
    assert (pkg1 / "skills" / "demo" / "web" / "guide.md").read_text(encoding="utf-8") == "# skill web guide\n"
    assert (pkg1 / "web_module.js").read_text(encoding="utf-8") == "/* hand-written */\n"

    # 2. 本轮构建出的 runner_ui.*、static/chunks/* 与清单声明的 frame.html 必须按新字节覆盖。
    assert (pkg1 / "runner_ui.js").read_text(encoding="utf-8") == "NEW_RUNNER_JS\n"
    assert (pkg1 / "runner_ui.css").read_text(encoding="utf-8") == "NEW_RUNNER_CSS\n"
    assert (pkg1 / "frame.html").read_text(encoding="utf-8") == "NEW_FRAME_BYTES\n"
    assert (pkg1 / "static" / "chunks" / "a.js").read_text(encoding="utf-8") == "CHUNK_A\n"

    # 3. 同一提交两次 staging 逐文件完全一致。
    files1 = {p.relative_to(pkg1).as_posix(): p.read_bytes() for p in sorted(pkg1.rglob("*")) if p.is_file()}
    files2 = {p.relative_to(pkg2).as_posix(): p.read_bytes() for p in sorted(pkg2.rglob("*")) if p.is_file()}
    assert files1 == files2


def test_stage_tree_rejects_dangling_symlink_into_excluded_web(tmp_path: Path) -> None:
    synth = tmp_path / "synth"
    synth.mkdir()
    _ = _git(synth, "init", "-q", "-b", "main")

    plugin = synth / "plugins" / "bad"
    (plugin / "web").mkdir(parents=True)
    _ = (plugin / "plugin.py").write_text('api_version = 3\nname = "bad"\nversion = "1.0.0"\ndesc = "b"\n', encoding="utf-8")
    _ = (plugin / "web" / "secret.js").write_text("1\n", encoding="utf-8")
    (plugin / "broken.js").symlink_to("web/secret.js")

    _ = _git(synth, "add", "-A", "-f")
    _ = _git(synth, "commit", "-q", "-m", "init")
    source = _git(synth, "write-tree")

    bare = tmp_path / "bare.git"
    _ = _git(tmp_path, "init", "-q", "--bare", str(bare))
    with pytest.raises(ValueError, match="悬空符号链接"):
        _ = stage_tree(synth, source, "bad", bare, _load_manifest)


def test_stage_tree_keeps_gitignored_generated_assets(tmp_path: Path) -> None:
    """即使插件内带 .gitignore 忽略编译产物，正式 release tree 也必须包含 staging 覆盖后的生成资产。"""
    synth = tmp_path / "synth"
    synth.mkdir()
    _ = _git(synth, "init", "-q", "-b", "main")

    plugin = synth / "plugins" / "ignored_gen"
    (plugin / "web").mkdir(parents=True)
    _ = (plugin / "plugin.py").write_text('api_version = 3\nname = "ignored_gen"\nversion = "1.0.0"\ndesc = "g"\n', encoding="utf-8")
    _ = (plugin / ".gitignore").write_text("plugin_ui.js\nstatic/\n", encoding="utf-8")
    _ = (plugin / "web" / "index.tsx").write_text("export const x = 1;\n", encoding="utf-8")

    _ = _git(synth, "add", "-A", "-f")
    _ = _git(synth, "commit", "-q", "-m", "init")
    source = _git(synth, "write-tree")

    (plugin / "static" / "chunks").mkdir(parents=True)
    _ = (plugin / "plugin_ui.js").write_text("export default { slots: {} };\n", encoding="utf-8")
    _ = (plugin / "static" / "chunks" / "c1.js").write_text("export const c = 1;\n", encoding="utf-8")

    bare = tmp_path / "bare.git"
    _ = _git(tmp_path, "init", "-q", "--bare", str(bare))
    plugin_name, tree = stage_tree(synth, source, "ignored_gen", bare, _load_manifest)
    assert plugin_name == "ignored_gen"

    commit = _git(bare, "commit-tree", tree, "-m", "release ignored_gen")
    _ = _git(bare, "update-ref", "refs/heads/release/ignored_gen", commit)

    cloned = tmp_path / "cloned"
    _ = _git(tmp_path, "clone", "-q", "-b", "release/ignored_gen", str(bare), str(cloned))
    assert (cloned / "plugin_ui.js").read_text(encoding="utf-8") == "export default { slots: {} };\n"
    assert (cloned / "static" / "chunks" / "c1.js").read_text(encoding="utf-8") == "export const c = 1;\n"
    assert not (cloned / "web").exists()
