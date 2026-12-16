# civ6-mcp · 自动回合优化版

面向《文明 VI》单人存档的非官方 MCP 服务器。把可见局面汇总成一次快照，将有依赖的指令编成计划，把例行任务交给本地执行。遇到重要事件、阻塞或无法核实的指令时暂停，让规划者复核。

**[快速部署](#windows-快速部署) · [工具和恢复流程](docs/fast-turns.md) · [本地监控](docs/MONITOR.md) · [实测报告](PERFORMANCE.md)**

在同一测试存档中，预给计划的单回合耗时中位数从 **7.18 秒降到 3.95 秒**。另一组实验同时优化通信并对修复任务精简模型输入，含一次受限的本地模型决策时从 **54.18 秒降到 16.51 秒**。两组都计入稳定结算。结果只反映这台电脑、这份存档和已核验的操作，尚未验证整局胜率或开放式规划速度。

## Windows 快速部署

先安装 [uv](https://docs.astral.sh/uv/getting-started/installation/) 并重新打开终端。第一次安装需要能取得 Python 3.12 和锁定的依赖。完成本地健康检查无需打开游戏、登录模型服务或提供密钥。

**方法一 · Git 克隆**

在 PowerShell 里选择一个新的工作目录并运行以下命令。

```powershell
git clone https://github.com/Violet-Ever1/civ6-mcp-turns.git
if ($LASTEXITCODE -ne 0) { throw "Clone failed" }
Set-Location -LiteralPath .\civ6-mcp-turns
.\scripts\quickstart.cmd
```

**方法二 · 下载 ZIP**

[下载 main 分支 ZIP](https://github.com/Violet-Ever1/civ6-mcp-turns/archive/refs/heads/main.zip)，解压到一个新目录。在包含 `pyproject.toml` 和 `uv.lock` 的文件夹里，双击 `scripts\quickstart.cmd`。目录名可以包含空格和中文。

脚本在本项目的 `.venv` 运行 `uv sync --locked --no-dev --inexact`，默认使用 `CIV_MCP_FAIR_PLAY=1`。它用临时本地目录启动真实的 stdio MCP 进程，核对四个工具、六个 Lua 资源与空白 SQLite 数据库，检查结束即退出。部署不会连接 FireTuner、启动或修改游戏，也不会写入用户的 MCP 配置。

## 连接客户端

1. 看到 `OK: local MCP handshake` 后，从终端复制适合客户端的一份配置，跳过分隔标题。Codex 使用 TOML，支持 `mcpServers` 的客户端用 JSON。已有同名服务时合并或更新该条目，保留其余服务。
2. 重新加载客户端里的 MCP 服务。配置中包含本机解释器的绝对路径，请勿公开这段输出。移动项目后请在新目录重新部署。
3. 自行安装并启动已获授权的游戏，启用 FireTuner，加载单人存档并关闭游戏自动结束回合。启用 FireTuner 可能影响成就。一次只让一个客户端连接游戏。先调用 `get_turn_snapshot`，确认回合和文明正确后再执行计划。

如果只需要重新检查，或希望单独输出一份配置，可以在项目根目录选择一条命令。

```powershell
.\scripts\quickstart.cmd --check --format toml
.\scripts\quickstart.cmd --check --format json
```

`--check` 跳过依赖安装，工具健康检查与实机连接检查相互独立。若 Python 和依赖都已缓存在本地，可以运行 `.\scripts\quickstart.cmd --offline` 离线部署。macOS 或 Linux 在仓库根目录可通过 `uv run --no-project --python 3.12 -- python -I -B -X utf8 scripts/setup_turns.py` 使用相同的安装和检查逻辑，当前实测平台为 Windows。

## 自动回合

建议自动游玩使用快速部署生成的受限配置。直接裸运行上游兼容入口时还会注册交互、诊断和管理工具，访问范围更广。

| 工具 | 用法 |
| --- | --- |
| `get_turn_snapshot` | 一次读取城市、单位、经济、科技、外交、威胁、阻塞和计划。可选当前可见地图、增量和可逆表格。 |
| `execute_turn_plan` | 使用最新快照标识和唯一计划标识，按依赖提交指令、验证结果并更新战略记忆或任务。 |
| `advance_until_event` | 执行已安排的任务并推进有限回合，遇到重要事件、计划失效或异常时暂停。 |
| `get_turn_metrics` | 查询服务器计时。可用 `TurnClient` 在客户端按追踪标识补充模型和 MCP 时长。 |

若有未确认的请求，先按[恢复说明](docs/fast-turns.md)核对游戏，避免重复提交。需要规划时，用计划返回的新快照标识推进。默认本地数据库为 `~/.civ6-mcp/turns.sqlite3`，可通过 `CIV_MCP_TURN_DB` 指定其他位置。常规调度无需模型。可选的[本地监测器](docs/MONITOR.md)能独立检查异常，也支持用本机轻量模型异步复核。模型只接收数值和布尔指标，不能操作游戏。

## 测试和校验

```powershell
uv run --locked python -m pytest tests -q
uv build --wheel
```

自动测试无需连接游戏。实机基准默认只读，使用 `--play` 前请另存测试副本并核查场景。原版通信对照需要单独取得下方注明的上游提交，并通过 `--baseline-src` 指定源码位置。复测方法见[自动回合说明](docs/fast-turns.md)。

[SHA256SUMS](SHA256SUMS) 记录快照内各文件的 SHA-256 摘要，清单本身除外。可在解压后、修改前通过 Git Bash 运行 `sha256sum -c SHA256SUMS` 核对文件完整性。

## 来源和许可

基于 [Liam Wilkinson 的 civ6-mcp](https://github.com/lmwilki/civ6-mcp) 上游提交 [b7b07ea](https://github.com/lmwilki/civ6-mcp/commit/b7b07eab5447fea59364835fa2325003c955cf0c)。完整 MIT 许可见 [LICENSE](LICENSE)，改动和权利说明见 [NOTICE.md](NOTICE.md)。本仓库仅提供程序、说明和测试，不附带游戏、存档、图像、模型权重或用户配置。
