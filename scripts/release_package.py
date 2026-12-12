"""从合成树的源码快照和本轮 npm 产物生成单个插件的 Git tree。"""
from __future__ import annotations

import io
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import tarfile
import tempfile

_GENERATED_PLUGIN_UI_FILES = (
    "plugin_ui.js",
    "plugin_ui.css",
    "web_module.js",
    "web_module.css",
    "message_ui.js",
    "message_ui.css",
    "runner_ui.js",
    "runner_ui.css",
)
# 插件自备构建或特殊构建写出的额外产物清单（相对插件根 POSIX 路径列表）；staging 按本轮构建字节精准覆盖，清单本身不进 release。
_GENERATED_ASSETS_MANIFEST = ".akashic-generated-assets.json"

def _is_release_member(member: tarfile.TarInfo) -> bool:
    parts = PurePosixPath(member.name).parts
    if not parts:
        return False
    # 排除插件根源码目录 web/、任意嵌套 node_modules 与构建期临时产物清单；保留 skills/.../web/、手写 web_module.js 等运行资产。
    return parts[0] not in ("web", _GENERATED_ASSETS_MANIFEST) and "node_modules" not in parts


def _copy_declared_generated_assets(generated_plugin: Path, package: Path) -> None:
    manifest_path = generated_plugin / _GENERATED_ASSETS_MANIFEST
    if not manifest_path.is_file():
        return
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ValueError(f"生成产物清单格式无效: {manifest_path}")
    gen_root = generated_plugin.resolve(strict=True)
    pkg_root = package.resolve(strict=True)
    for rel in raw:
        rel_posix = PurePosixPath(rel)
        if not rel or rel_posix.is_absolute() or ".." in rel_posix.parts:
            raise ValueError(f"生成产物路径非法: {rel}")
        if rel_posix.parts[0] == "web" or "node_modules" in rel_posix.parts or rel_posix.parts[0] == ".akashic-source.json":
            raise ValueError(f"生成产物不允许写入受保留路径: {rel}")
        src = (gen_root / rel).resolve(strict=True)
        if not src.is_relative_to(gen_root) or not src.is_file():
            raise ValueError(f"生成产物缺失或越界: {rel}")
        dst = (pkg_root / rel).resolve()
        if not dst.is_relative_to(pkg_root):
            raise ValueError(f"生成产物目标越界: {rel}")
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(src.read_bytes())


def _assert_clean_staged_package(package: Path) -> None:
    pkg_root = package.resolve(strict=True)
    if (pkg_root / "web").exists() or (pkg_root / "web").is_symlink():
        raise ValueError(f"发布包不得包含前端源码目录 web/: {package}")
    if (pkg_root / _GENERATED_ASSETS_MANIFEST).exists():
        raise ValueError(f"发布包不得包含构建期产物清单 {_GENERATED_ASSETS_MANIFEST}: {package}")
    for entry in pkg_root.rglob("*"):
        rel = entry.relative_to(pkg_root)
        if "node_modules" in rel.parts:
            raise ValueError(f"发布包不得包含 node_modules: {rel}")
        if entry.is_symlink():
            try:
                target = entry.resolve(strict=True)
            except FileNotFoundError as error:
                raise ValueError(f"发布包包含悬空符号链接: {rel}") from error
            if not target.is_relative_to(pkg_root):
                raise ValueError(f"发布包包含越界符号链接: {rel}")


def stage_tree(synth: Path, source: str, name: str, bare: Path, load_manifest) -> tuple[str, str]:
    with tempfile.TemporaryDirectory(prefix="akashic-release-") as directory:
        package = Path(directory) / "package"
        package.mkdir()
        archive = subprocess.check_output(["git", "archive", "--format=tar", f"{source}:plugins/{name}"], cwd=synth)
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as stream:
            stream.extractall(package, members=[m for m in stream if _is_release_member(m)], filter="data")
        generated = synth / "plugins" / name
        for entry in _GENERATED_PLUGIN_UI_FILES:
            if (generated / entry).is_file():
                shutil.copyfile(generated / entry, package / entry)
        if (generated / "static").is_dir():
            shutil.copytree(generated / "static", package / "static", dirs_exist_ok=True, symlinks=True)
        # COMPAT_V3_BRIDGE 只保留旧客户端已发布的不可变静态树，改新聊天不会推进通道分支。
        if name == "akashic_clients":
            ref = "refs/heads/release/akashic_clients:static/chat"
            result = subprocess.run(["git", "rev-parse", "--verify", "--quiet", ref], cwd=bare,
                                    capture_output=True, text=True)
            if result.returncode or result.stdout.strip() != "94e5cdece8522c27fa2fe8d1be6f708fa9898723":
                raise ValueError("v3 过渡资源缺失或不匹配，需通过 --remote 获取已核对的 release/akashic_clients")
            data = subprocess.check_output(["git", "archive", "--format=tar", ref], cwd=bare)
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as stream:
                stream.extractall(package / "static/chat", filter="data")
        _copy_declared_generated_assets(generated, package)
        _assert_clean_staged_package(package)
        plugin = load_manifest(package).name
        env = {**os.environ, "GIT_DIR": str(bare), "GIT_WORK_TREE": str(package),
               "GIT_INDEX_FILE": str(Path(directory) / "index")}
        files = subprocess.check_output(["git", "ls-files", "--others", "-z"], cwd=package, env=env)
        subprocess.run(["git", "update-index", "--add", "-z", "--stdin"], input=files, cwd=package, env=env, check=True)
        tree = subprocess.check_output(["git", "write-tree"], cwd=package, env=env, text=True).strip()
        return plugin, tree
