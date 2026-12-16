# civ6-mcp · 自动回合优化版

面向《文明 VI》单人游戏的 MCP 服务器。它把当前回合可见信息汇总为一个快照，按依赖执行指令，并把例行任务留在本地。出现需要决策的事件时，程序会把局面交还给规划者。

本仓库保存了 [Liam Wilkinson 的 civ6-mcp](https://github.com/lmwilki/civ6-mcp) 的非官方修改版，基于 [b7b07ea](https://github.com/lmwilki/civ6-mcp/commit/b7b07eab5447fea59364835fa2325003c955cf0c)。上游作者和 MIT 许可见 [LICENSE](LICENSE)，改动与收录范围见 [NOTICE.md](NOTICE.md)。

[查看性能对照与适用范围](PERFORMANCE.md)

## 安装与启动

需要 Python 3.12 或更高版本、uv，以及自行安装和授权的游戏。先打开启用了 FireTuner 的单人存档，关闭游戏自动结束回合功能。启用 FireTuner 可能影响成就。使用测试存档前建议另行备份。

在仓库根目录运行以下 PowerShell 命令。

```powershell
uv sync --locked
$env:CIV_MCP_FAIR_PLAY = "1"
uv run --frozen civ-mcp
```

服务器使用标准输入输出。若从 MCP 客户端启动，在客户端中指定服务器可执行文件并为该进程设置 `CIV_MCP_FAIR_PLAY=1`，然后重新发现工具。请保持同一局游戏只有一个 FireTuner 客户端连接。

建议自动游玩使用受限模式。它仅提供下列四个工具。默认兼容模式还保留上游交互、诊断和管理接口，访问范围更广。

| 工具 | 用法 |
| --- | --- |
| `get_turn_snapshot` | 一次读取城市、单位、经济、科技、外交、威胁、阻塞和计划。可选取当前可见地图或增量。 |
| `execute_turn_plan` | 使用最新快照标识和唯一计划标识，按依赖提交指令、验证结果并更新战略记忆或任务。 |
| `advance_until_event` | 执行已安排的任务并推进有限回合，遇到重要事件、计划失效或异常时暂停。 |
| `get_turn_metrics` | 查询服务器耗时记录。用随附的客户端按追踪标识补充模型和 MCP 时长。 |

先读快照。若有未确认请求，请先核对现场，避免重复提交。若需要规划，提交计划后用返回的新快照标识推进。请查看 [接口、示例、恢复和基准说明](docs/fast-turns.md)。默认本地数据库位于 `~/.civ6-mcp/turns.sqlite3`，可以通过 `CIV_MCP_TURN_DB` 指定其他位置。项目不附带模型和服务密钥。

## 验证与复测

```powershell
uv run --frozen python -m pytest tests -q
uv build --wheel
```

单元测试不需要运行游戏。实机基准需要自备测试存档，基准脚本默认只读。只有在已另行备份，且已核对存档和场景后才使用 `--play`。原版通信对照需从上述上游提交单独取出源代码并通过 `--baseline-src` 指定。对照采用同一组可见状态、指令和核验条件。

[SHA256SUMS](SHA256SUMS) 记录本快照各文件的 SHA-256 摘要，清单自身除外。使用 Linux、macOS 或 Git Bash 可在仓库根目录运行 `sha256sum -c SHA256SUMS`。
