# 本地回合监测

`scripts/monitor_turns.py` 独立读取本机 UTF-8 JSONL 文件。它只向指定的本机模型端口发送固定示例和基于计时、状态标记生成的简短观测，无法连接游戏、发送操作或修改存档。每条结果立即写入新的本地 JSONL 文件，输入和输出路径必须不同。监测进程不注册计划任务。

## 启动

在已有的游戏客户端上为 `TurnClient` 指定输出路径，例如 `TurnClient(session, "private/turns.jsonl")`。若自行写入，请在每条记录后换行并刷新文件。保留私有日志在仓库之外，以下相对路径仅作示例。

先在另一个终端运行规则监测。游戏开始前输入文件可以尚未创建。

```powershell
python scripts/monitor_turns.py --input ../private/turns.jsonl --output ../private/checks.jsonl --rules-only --follow --idle-exit 180
```

若需要模型复核，先准备已安装的 llama.cpp 和本机合法取得的指令模型。推荐从 [Qwen 官方模型库](https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF) 选择 CPU 可承载的 GGUF 文件。模型文件及许可独立于本项目。下面的 `MODEL_FILE` 替换为已有文件路径，另开终端运行第二条命令。监测器不会自动下载模型。

```powershell
llama-server --model MODEL_FILE --host 127.0.0.1 --port 18087 --alias civ-monitor --offline --no-webui --no-slots --device none -ngl 0 --threads 2 --threads-batch 2 --ctx-size 1536 --parallel 1 --mmap --reasoning off --no-warmup --perf
python scripts/monitor_turns.py --input ../private/turns.jsonl --output ../private/review.jsonl --follow --idle-exit 180 --port 18087
```

仅允许本机回环连接，禁用代理、连接复用和重定向。监测器与[逐回合预测器](FORECAST.md)每次请求后关闭连接，减少长时间空闲后复用已失效连接的风险。HTTP 故障记录为 `unavailable` 和 `error_type`，超时单独记录为 `timeout`，不会把服务端异常正文写入日志。监测器向 `/v1/chat/completions` 请求一个固定枚举分类，使用 llama.cpp 的 grammar 参数约束单个标签，并拒绝非白名单回答及工具调用。模型看不到日志正文、存档、游戏坐标、战略记忆、路径、标识符或异常原文。

- 默认从头读取。`--tail` 配合 `--follow` 从已有文件末尾跟踪。默认每 150 毫秒检查一次，支持轮转、截断和分段写入。单行上限 4 MiB，每批至多 500 个样本。
- 去掉 `--follow` 可以回放已有记录，处理完即退出。回放可等待模型队列空位。实时模式队列满时会跳过该次模型复核，保留每条规则检测。默认队列长度为 8，可用 `--queue` 调整。
- `--every 3` 每三条常规样本复核一次，遇到异常和决策事件仍尝试复核。模型超时默认 6 秒，可用 `--timeout` 调整。请求失败后退避 0.5 至 16 秒，随后使用新样本恢复连接。不会重放游戏指令。
- `--idle-exit 180` 在 180 秒无新输入时结束读取，处理队列并写入汇总。默认 0 表示持续跟踪。按 Ctrl+C 可立即停止，已刷新的行仍保留，但末尾可能没有汇总。结束后在模型所在终端停止服务。

## 输入与判读

兼容 `TurnClient` 的逐行计时记录、带 `metrics` 的工具结果，以及带 `samples` 数组的基准记录。基准的 `checks` 与 `passed` 只应用于最后一个样本。下例纯属合成数据。

```json
{"turn":8,"tool":"advance_until_event","ok":true,"advanced":2,"settled_turns":2,"mcp_rtt_ms":6400,"mcp_ms":5,"server_ms":6395,"firetuner_ms":350,"lua_ms":25,"settlement_ms":6100,"model_ms":null,"events":[]}
```

建议同步提供 `ok`、`pending`、`error`、`events`、`needs_replan`、`verified`、`not_run`、`advanced`、`replayed`。缺少这些字段时，监测器只能判断已记录的现象。单纯的计时无法证明行动成功。生产者完全停止输出时也无法推断原因。

| 输出 kind | 如何使用 |
|---|---|
| `sample` | 立即产生的规则结果。查看 `severity`、`flags`、`profile` 和 `advice`。 |
| `review` | 通过 `seq` 关联异步模型复核。仅当 `status=ok` 时有有效模型分类，意见不一致时不展示模型建议。 |
| `stream_error` | 输入格式或数值无效，跳过该行后继续。 |
| `summary` | 运行总数、异常标签计数、模型状态、最近窗口内各工具的 p50 和 p95。p95 使用最近秩。 |

`severity=decision` 指正常决策暂停。连续两次未推进且无任何事件、执行或校验失败、出现未确认写入都会分别标记。未确认状态持续至输入明确报告成功且 `pending` 为 null 或 false。应先获取新快照并核对已执行操作。即使模型建议继续，也不得自动重发。

延迟基线按工具、运行模式和是否发生结算分组。多回合耗时除以已结算回合数。至少有 5 个同类有效样本后，新耗时同时达到历史中位数的 2.5 倍且增加至少 200 毫秒，才标为 `latency_spike`。默认窗口 60，可用 `--window` 调整。该启发式仅用于定位疑点。

`model_ms` 为客户端规划时间，`review_ms` 是本机监测模型请求耗时，`queue_ms` 是复核排队时间。计时缺失保留为空。Lua 包含于 FireTuner 往返中，结算包含轮询与状态复核，多个区间重叠。请勿逐项相加。模型使用固定的合成示例、最多两个较长的延迟指标及异常、待决策标记，独立选择处理优先级。规则的分类和建议不会作为模型输入。服务端和通信的提示值会粗略扣除嵌套耗时，仅用于分类，完整计时保留在规则记录里。模型的一致率仅说明与规则相符的程度，不能证明策略质量或故障检出率。
