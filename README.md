# akashic-plugins

Akashic 官方插件仓库，包含对话、模型、工具、网关、工作台、聊天外壳及可选扩展。`main` 放插件源码，CI 把每个插件构建成完整的插件根，推到 `release/<插件名>` 分支；Core 的 `akashic pkg` 从这些分支安装和升级。Core 提供 SDK 和门禁，不提供插件源码或前端构建。

## 分支约定

- `main`：源码。每个插件一个目录：
  - `plugins/<name>/`：后端（`plugin.py` 等）
  - `plugins/<name>/web/`：插件前端源码；两个外壳在 `frontend/plugins/{ui,akashic_clients}/`，共享包在 `packages/`
  - `tests/<name>/`：随插件走的测试（可选，只参与 CI，不进 release）
- `release/<name>`：`<name>` 是插件 manifest 里的名字，不一定等于目录名（例如目录 `plugins/opencode_go`，分支 `release/opencode-go`，身份 `opencode-go@release`）。构建产物，插件根（`plugin.py` 在根，含编译后的 `web_module.*`、`plugin_ui.js`、`static/`）。无父提交、作者和时间固定、说明只含名字和 tree，所以提交 SHA 完全由内容决定；tree 不变就不推进。不要手工改，也不要对它们设分支保护（CI 用默认 `GITHUB_TOKEN` 带租约强推）。
- `CORE_REF`：固定的 Core 提交，不是要安装的 Core 版本，只决定构建和检查用哪一份 Core。固定版本提供 SDK、静态清单与 index 解析器、门禁和 Python 测试环境。过渡期该版本可能还含插件及前端旧副本，合成时整目录替换，不从旧副本补文件。

## CI

PR 与 main 都会：检出固定版本 Core，用本仓库的全部插件、前端、npm 锁、构建脚本和测试合成隔离树，然后跑插件边界门禁、ruff、pyright、交互对等、插件测试、冷导入、前端类型与样式合同、Web 模块解析、性能预算与聊天重连，并构建全部插件的前端和 release 分支；PR 上还会检查已发布的迁移只能追加（见下）。main 上构建通过后，只推 tree 有变化的分支；同一时间只有一个发布在跑，且只发布 main 当前的最新提交。发布作业偶发被 GitHub 拒绝推送时，直接重跑该次运行即可（构建是确定的，重跑得到同样的提交）。

## 进程内依赖

插件在主进程里直接 import 的第三方包写进插件根的 `requirements.inprocess.txt`（普通 PEP 508 要求，非空才算）。装进插件自己的环境，其 site-packages 追加到 `sys.path` 末尾，Core 自带的同名包永远优先；安装时按 Core 锁和其他已装插件的版本作约束，冲突在改状态前失败。写法：下界取 Core 的 `requirements.txt`，上界取下一个主版本（如 `aiohttp>=3.14.3,<4`），不钉死版本，这样 Core 在同一主版本内升级不会让安装被拒。两个插件的声明文件逐字节相同时共用一个环境。PR 上由 `scripts/check_inprocess.py` 检查：只含普通包要求、与 Core 锁兼容、声明的包确实被导入。

## 自带 wheel

只有 sdist 的纯 Python 依赖（目前是 `akasha` 的 `jieba==0.42.1`）把 `*-py3-none-any.whl` 放在插件根的 `wheels/` 目录，Core 求 wheel 与在线安装时把它当作 `--find-links`（仍只收 wheel、仍过 Core 锁的约束）。wheel 直接提交进仓库；`wheels.lock.json` 记录 sdist 的 URL 与 sha256、固定的 `SOURCE_DATE_EPOCH` 与构建后端版本、wheel 的 sha256。`python scripts/bundled_wheels.py check` 从 sdist 重建并要求与已提交的 wheel 逐字节一致（CI 里会跑）；`build` 重新生成。许可证写在插件的 `THIRD_PARTY_NOTICES.md`。

## 迁移只能追加

带数据库迁移的插件（以 `migration.catalog.toml` 声明）一旦发布，已有的迁移源码和 catalog 里已登记的条目就不能改或删，只能追加。PR 上用固定版本 Core 的 `scripts/check_yoyo_migrations.py --root . --base <main>` 检查；本地同样可跑。

## 包组与 index 分支

`groups.toml` 把插件归成组（标题、说明、成员、是否必需）并声明外部前置条件（`docker`、`command:<命令>`），供 Core 的终端选装与 `pkg install @组` 使用；它不决定任何实例装什么。每个插件必须恰好属于一个组，新增插件忘了归组，构建会失败。包间依赖不用写：构建时从插件源码里对另一个插件的 import 自动算出。

`index` 分支（与 `release/*` 同一套规则：无父提交、固定作者和时间，内容不变则提交不变）只有一个 `index.json`：组、说明、每包大小（`release/<名>` 树里文件字节数之和）、包间依赖、前置条件、镜像。不含版本，版本仍只看 `release/<名>`。本地验证：对已有 release 分支的裸仓库运行 `python scripts/extra_ci.py build ...` 会一并生成并报告 `index` 行。

## 做一个私有源

同样结构的仓库（`plugins/<目录>/` 加 `groups.toml`）可以在 Akashic 里用 `pkg source add <名称> <地址>` 登记成私有插件源，可以登记多个。插件前端已经构建好、直接提交在仓库里时（例如用子模块聚合各插件仓库），不必走本仓的合成构建，用 `scripts/publish_source.py` 发布即可：

```bash
python scripts/publish_source.py --root <私有源仓库> --bare /tmp/source.git --remote <私有源仓库地址>   # 加 --dry-run 只生成不推送
```

它按 git 跟踪的文件原样生成 `release/<插件名>` 与 `index` 分支，规则与本仓相同（无父提交、内容不变不推进），并沿用本仓的 `groups.toml` 校验。例子见 kachofugetsu09/akashic-fleet 的同步工作流。

## 本地构建与验证

使用 Python 3.12、Node 22、Git。在本仓根目录执行，`../core` 是含 `CORE_REF` 提交的 Core 仓库，无需切换分支。请从干净源码开始，构建不会修改两个工作区的 Git 索引。

```bash
mkdir -p ../tmp
out=$(mktemp -d "$(realpath ../tmp)/release.XXXXXX")
python scripts/extra_ci.py compose --core ../core --synth "$out/synth"
(
  set -e
  cd "$out/synth"
  npm ci --ignore-scripts --no-audit --no-fund
  for pkg in plugins/*/web/package.json; do
    [ -f "$pkg" ] || continue
    npm ci --prefix "$(dirname "$pkg")" --ignore-scripts --omit=peer --no-audit --no-fund
  done
)
python scripts/extra_ci.py build --core ../core --synth "$out/synth" \
  --bare "$out/release.git" --plan "$out/plan.json"
git -C "$out/release.git" show index:index.json
git -C "$out/release.git" ls-tree -r release/conversation
```

`$out/release.git` 就是本地源，使用其绝对路径或 `file://` URL；不传 `--remote` 不访问远端分支。`build` 执行本仓 `npm run build`，用 `scripts/release_package.py` 将源码快照与当次产物合包，检查清单、包组、吸收身份及依赖图，生成裸仓库和计划，不代表通过全部 CI。`session_reference` 已合入 `conversation`，不单独发布。

用 `verify --scope web` 替换上面的 `build` 可同时跑前端合同与性能基线。其余 `verify --scope static|lint|test` 使用同样的 `--core`、`--synth`，不需要 `--bare` 和 `--plan`。Python 依赖安装、迁移检查、冷导入、Web 体积、Web 模块加载和 Chromium 重连的完整命令见 `.github/workflows/ci.yml`。

## 层级声明

`core` / `extra` 是 import 方向的约束，不是发布归属。固定门禁的 `plugin_boundary.toml` 已登记的层级沿用原声明；其他新插件以目录名加入 `extra_tiers.toml`。所有层级都在本仓发布，插件只需在 `groups.toml` 中归组一次。

## 升固定的 Core 版本

1. 把 `CORE_REF` 改成新的 Core 提交，提 PR；CI 会用新版本重新跑门禁和构建。
2. 如果产物的 tree 变了，合并后对应分支会自动推进；没变就什么都不发生。

## 私有评测子模块

`bench/watch` 指向维护者的私有 Watch 评测仓库，在 `.gitmodules` 中默认配置了 `update = none`：

- 普通 `git clone` 与 `git clone --recurse-submodules` 都会自动跳过它，不影响插件构建、安装与发布。
- 拥有仓库权限的维护者或 Agent 如需拉取评测套件，显式执行：

```bash
git submodule update --init --checkout bench/watch
```
