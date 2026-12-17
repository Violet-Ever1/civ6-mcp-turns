# civ6-mcp · 自动回合优化版

面向《文明 VI》单人存档的非官方 MCP 服务器。把可见局面汇总成一次快照，将有依赖的指令编成计划，把例行任务交给本地执行。遇到重要事件、阻塞或无法核实的指令时暂停，让规划者复核。

**[快速部署](#windows-快速部署) · [工具和恢复流程](docs/fast-turns.md) · [本地策略](docs/STRATEGY.md) · [本地监控](docs/MONITOR.md) · [回合耗时预测](docs/FORECAST.md) · [延迟暂停](docs/PACING.md) · [同档实测](PERFORMANCE.md) · [长局复盘与故障处理](docs/CAMPAIGN-REVIEW.md)**

在同一测试存档中，预给计划的单回合耗时中位数从 **7.18 秒降到 3.95 秒**。另一组实验同时优化通信并对修复任务精简模型输入，含一次受限的本地模型决策时从 **54.18 秒降到 16.51 秒**。两组都计入稳定结算。结果只反映这台电脑、这份存档和已核验的操作，尚未验证整局胜率或开放式规划速度。

在后续单人长局里，220 个完成回合的耗时中位数为 **28.65 秒**，单独扣除停机维护后为 **27.17 秒**。其中包含战争、外交与人工决策。轻量模型只在旁路监测，对重要事件的判断仍以游戏状态和明确的规则为准。详见[复盘中的问题、解决办法与验证范围](docs/CAMPAIGN-REVIEW.md)。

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

Python 客户端可按需调用[策略编译器](docs/STRATEGY.md)，把预设的生产、研究和守备安排编成回合计划。默认不会替你选定策略。提交和验证计划仍走上面的四个 MCP 工具。

若有未确认的请求，先按[恢复说明](docs/fast-turns.md)核对游戏，避免重复提交。需要规划时，用计划返回的新快照标识推进。默认本地数据库为 `~/.civ6-mcp/turns.sqlite3`，可通过 `CIV_MCP_TURN_DB` 指定其他位置。常规调度无需模型。可选的[本地监测器](docs/MONITOR.md)能独立检查异常，也支持用本机轻量模型异步复核。模型只接收数值和布尔指标，不能操作游戏。

## 对比每回合的预计和实际耗时

单人对局的回合时间记录**默认关闭**。如需实时对比，请在 MCP 服务的环境变量中指定私有文件，保留其余设置并重新加载服务。使用 TOML 时，将下行加入已有的 `[mcp_servers.civ6.env]`。

```toml
CIV_MCP_TURN_TRACE = '..\private\timeline.jsonl'
```

使用 JSON 时，在 `mcpServers.civ6.env` 中加入 `"CIV_MCP_TURN_TRACE": "..\\private\\timeline.jsonl"`。相对路径以服务进程的工作目录为准。如果客户端的启动位置不固定，建议改用仓库外可写的绝对路径。请将记录保留在本机。

按[预测与实测指南](docs/FORECAST.md)准备本机轻量模型服务，默认端口为 `18087`。在首个待测回合开始前，从项目根目录运行以下命令，确保 `--input` 指向服务写入的同一文件。

```powershell
.\.venv\Scripts\python.exe .\scripts\forecast_turns.py --follow --input ..\private\timeline.jsonl --output ..\private\forecast.jsonl
```

在单独的 `forecast.jsonl` 中查看预计耗时、实际耗时和偏差。只需统计基线时，在命令末尾加 `--stats-only` 即可跳过模型调用。按 Ctrl+C 退出预测程序。移除环境变量并重启 MCP 服务即可停止记录。

## 严重延迟时暂停自动推进

[延迟暂停](docs/PACING.md)默认关闭。需要启用时，保留上面的 `CIV_MCP_TURN_TRACE` 路径，在同一组服务环境变量中再加一项并重新加载服务。TOML 使用 `CIV_MCP_DELAY_LIMIT = "3"`，JSON 使用 `"CIV_MCP_DELAY_LIMIT": "3"`。

这样每累计 3 次严重回合延迟，自动推进就会在下一个安全边界暂停，等待人工检查原因、优化并验证后再继续。准备存档离开时，可按[暂停计时说明](docs/PACING.md#saving-and-leaving)另记离线时段。请将个人策略、追踪记录和验证数据保留在仓库外。

## 测试和校验

```powershell
uv run --locked python -m pytest tests -q
uv build --wheel
```

自动测试无需连接游戏。实机基准默认只读，使用 `--play` 前请另存测试副本并核查场景。原版通信对照需要单独取得下方注明的上游提交，并通过 `--baseline-src` 指定源码位置。复测方法见[自动回合说明](docs/fast-turns.md)。

[SHA256SUMS](SHA256SUMS) 记录快照内各文件的 SHA-256 摘要，清单本身除外。可在解压后、修改前通过 Git Bash 运行 `sha256sum -c SHA256SUMS` 核对文件完整性。

## 来源和许可

基于 [Liam Wilkinson 的 civ6-mcp](https://github.com/lmwilki/civ6-mcp) 上游提交 [b7b07ea](https://github.com/lmwilki/civ6-mcp/commit/b7b07eab5447fea59364835fa2325003c955cf0c)。完整 MIT 许可见 [LICENSE](LICENSE)，改动和权利说明见 [NOTICE.md](NOTICE.md)。本仓库仅提供程序、说明和测试，不附带游戏、存档、图像、模型权重或用户配置。
