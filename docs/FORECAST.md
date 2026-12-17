# 逐回合耗时预估

`scripts/forecast_turns.py` 独立读取本地时间线。收到回合开始事件后，它先冻结历史基准，再异步请求一次本机小模型。回合结束后写入实测值、误差、异常标记和最近窗口的对照。预测进程没有游戏连接，不会发送指令、改变计划或延迟游戏等待模型。

## 实时使用

1. 按[监测说明](MONITOR.md)启动本机 llama-server，使用 `civ-monitor` 别名。预测器只请求 `127.0.0.1`，默认端口 18087。它禁用代理和重定向，拒绝工具调用及非枚举输出，不下载模型。已有模型服务可复用。
2. 为运行 MCP 服务的进程设置 `CIV_MCP_TURN_TRACE`，指向新的本地 `.jsonl` 文件。可用下方命令取得绝对路径。若由其他客户端启动服务，请把该路径写入对应服务的环境设置。输入文件可以稍后创建。
3. 先启动预测器，再开始游玩。服务运行期间，每条新记录都按行刷新。输入和输出应在不同的本地文件中，每份输出只运行一个预测进程。

```powershell
$env:CIV_MCP_TURN_TRACE = [IO.Path]::GetFullPath("../private/timeline.jsonl")
python scripts/forecast_turns.py --follow --input ../private/timeline.jsonl --output ../private/forecast.jsonl --idle-exit 3600
```

- 加 `--stats-only` 可关闭模型请求。默认窗口 `--window 20`，轮询间隔 `--poll 0.02` 秒，请求限时 `--timeout 4` 秒。预测器最多同时发出一个请求。遇忙或失败时保存状态，下一回合再尝试。若收到结束事件时请求还在进行，会取消等待。
- 未指定 `--idle-exit` 时持续跟踪。按 Ctrl+C 停止。重启时沿用两条路径，预测器从输出恢复历史、已发出的预测和已完成回合，重新读取输入时按唯一键去重。丢失的在途请求标记为 `restarted`，不会事后补算。若输出有不完整尾行，先保留原件，再从有效完整行恢复到新文件。更换存档或计时口径时使用新的一对路径。
- 省略 `--follow` 可离线读取历史，所有新读取的回合均按回放处理。实时模式启动前已开始且无已存预测的回合也标为回放。可用完整历史建立中位数基准，回放不发模型请求，不计入前瞻成绩。

## 输入和时间边界

使用 UTF-8 JSONL。以下为合成示例，时间戳为 Unix 秒，时长为毫秒。生产者须按真实顺序写入并刷新，一回合使用一个唯一字符串 `id`，开始与结束使用相同的 `id` 和 `turn`。

```json
{"kind":"turn_begin","id":"sample-7","turn":7,"ts":1700000000,"cities":2,"units":4,"ready_units":2,"tasks":3,"due":1,"decisions":1,"threats":0,"partial":false,"replay":false}
{"kind":"turn_end","id":"sample-7","turn":7,"ts":1700000008,"settlement_begin_ts":1700000005,"wall_ms":8000,"settlement_ms":3000,"server_ms":5200,"mcp_rtt_ms":null,"other_wait_ms":2800,"firetuner_ms":1900,"lua_ms":8,"tool_calls":3,"firetuner_calls":6,"interrupted":false,"replay":false}
```

开始行只使用当时可见的工作量计数。缺失值为未知。模型输入只含固定说明、这些数字、历史耗时及参考尺度，不包含回合标识、存档、原始文本、游戏指令、当前回合实际耗时或未来事件。本地输出用 `key` 关联同一回合，取原始标识的 SHA-256 前 24 个十六进制字符。日志仍应保留在本机。

- `wall_ms` 表示完整回合经过的时间，优先采用生产者单调时钟计时，缺少时由开始和结束时间戳相减取得。连续推进时需逐回合记录边界，不应把一次批处理的总耗时平均拆分。
- 启用延迟暂停时，结束行分别记录维护时间 `maintenance_ms`、[主动停玩时间](PACING.md#saving-and-leaving) `user_pause_ms` 和扣除这两项后的 `active_ms`。旧记录中缺失的字段留空。总耗时与秒数差额仍按完整的 `wall_ms` 计算。两种暂停任一大于零就标为中断，不进入训练、误差或覆盖率统计。
- `settlement_begin_ts` 是第一次开始结算的时刻。严格计分只接受此前已产生的预测，时间相等也算迟到。缺少该时间戳时，可通过结束时刻减去 `settlement_ms` 估计并标为 `cutoff_derived`。若结算后还有额外处理，该推算会偏晚，严格验证应单独筛选直接记录的边界。两项都缺少时标为 `no_cutoff`，不评分。
- `server_ms` 是服务端实际处理的总时间。服务端无法观测客户端往返时，`mcp_rtt_ms` 保留为空。`other_wait_ms` 在服务端时间线中为总耗时减去服务端处理耗时，可能包括客户端、规划、人工等待和系统空闲。它不能单独说明模型推理耗时。
- `settlement_ms`、`server_ms`、`firetuner_ms`、`lua_ms` 存在嵌套和重叠，禁止相加估算总时长。预测器单次请求的本地往返另记为 `model_ms`。若服务提供预填和解码计时，分别保留在 `prefill_ms` 和 `decode_ms`。

## 结算中途的独立修订

生产者在识别到突发事件时，可以在回合开始与结束行之间立即追加一条记录，沿用本回合的 `id`、`turn` 和 Unix 秒时间戳。合成示例如下。

```json
{"kind":"interruption","id":"sample-7","turn":7,"ts":1700000006,"reason":"diplomacy"}
```

支持 `diplomacy`、`disaster`、`wonder`（奇观落成展示）、`natural`（自然奇观）、`project`（项目完成）、`world_congress` 和 `turn_blocked`。同回合可以发生多次。按出现顺序计数，不同原因分别编号。重复的同原因同时间戳、未知原因、未匹配到开始行或早于已记录事件的输入会被忽略。相同时间戳若确有两次同类中断，应由生产者为它们提供各自准确的发生时刻。

每次识别后立即写入独立的 `updated_forecast`，不调用模型，不覆盖 `start` 和 `forecast`。原预计 `original_expected_s` 仍是回合开始时的值，`updated_expected_s` 是修订后的总秒数，`change_s` 为两者之差，`remaining_s` 为收到事件时预计还需等待的秒数。后续事件会重新估计剩余时间，避免直接叠加可能重叠的等待。

- 只从最近窗口内更早完成的有效中断回合选择同原因、同次序的记录。先取该事件发生到回合结束的历史时长，剔除不超过本次传递延迟的样本。将剩余样本的中位数加到事件发生时已用时间上。此值包含后续流程的时间，不能解读成弹窗本身的独占开销。
- `history_n` 和 `usable_n` 分别表示匹配数及扣除传递延迟后可用的样本数。没有历史时标记 `cold_start`。缺少可用样本时取原预计和当前已用时间的较大值，标记 `elapsed_floor`。此时 `remaining_s=0` 只表示缺少可支持额外等待的依据。
- `result.interruption_updates` 逐次记录修订、实际剩余毫秒和误差。只有修订产生时间严格早于回合结束、具备可比历史且边界有效时才计分。回放、迟到、冷启动、无可用样本及排除项分别注明，不能事后补算成前瞻命中。原及修订误差在同批回合上按总耗时比较。
- `interruption_metrics.updates` 按状态累计事件数。窗口指标 `last_scored_per_turn` 每个回合只选最后一条符合条件的修订，以免多次弹窗让一个回合获得更高权重。重启会从日志恢复仍在途的修订及已完成的历史，不重复计分。

中断历史和评分与第四版原预测、模型覆盖率彼此独立。主预测是否排除一次中断回合，仍由原有的结束行 `interrupted` 等标志决定。完整回放可以为中断历史提供已测时间。部分回合、维护暂停、主动停玩及无效时钟均不进入中断历史和评分。

## 逐回合比较

先看 `start.expected_s`。这是读取回合开始行时同步输出的预计秒数，即使模型忙、不可用或来不及返回也会产生。再从同一 `key` 的 `result` 读取 `actual_s`、`delta_s`、`leading_span` 和 `leading_s`。差额是实际秒数减去预计秒数，正值表示比预计更慢。下例可查看每回合的耗时和主要等待区间。

```powershell
Get-Content ../private/forecast.jsonl | ConvertFrom-Json | Where-Object kind -eq result | Select-Object turn, cohort, expected_s, actual_s, delta_s, leading_span, leading_s, model_phase, flags
```

- `leading_span` 指向较长的已测区间。若服务端以外的等待占总耗时至少一半，优先标记 `other_wait`。其他情况比较结算、FireTuner 和 Lua 区间。若这些区间各自都短于服务端一半，标记 `server`。缺少足够数据时保留空值。它只提示先检查哪里，不能证明因果或分解出独占耗时。
- `session` 标记一次进程启动，`forecast` 记录模型结果，`stream_error` 仅记录错误类别，`summary` 是退出时的汇总。每个 `result` 都含窗口误差与覆盖率。
- `partial` 表示首次采样或中断后只观察到部分回合。预测器仍给这种实时回合出具估计，并尝试模型请求。已知中断和部分回合均保留可见时段对比，不纳入训练或评分。历史回放不发模型请求。

## 第四版估计方法

所有历史值仅使用当前回合开始时已完成、结束时间不晚于本回合开始时间且回合编号更早的记录。只有完整、时间边界有效的回合才进入窗口。由生产者提供同一时间线的回合，换档后请单独建日志。

| 字段 | 口径 |
|---|---|
| `baseline_ms` | 全部有效历史的中位数，沿用旧版。 |
| `expected_ms`、`expected_s` | 主预估采用按可见决策数分组的历史中位数，标记为 `primary=group`。零决策为 `automatic`，正数为 `decision`，未知用全局值。`cohort_n` 标记组内样本量。 |
| `prediction_ms` | 独立模型预估。由模型返回的三个时长档位概率加权。各档概率不完整时采用实际采样档位并标记 `method=sample`。 |
| `blend_ms` | 从分组基准向模型估计移动 `blend_weight` 比例。只使用本版同一组较早回合的严格配对误差确定权重。模型和融合值都单独保留，不能覆盖主预估。 |

分组历史为空时，自动推进先参考已有回合的结算耗时中位数，仍无数据则暂用 4 秒。决策组无历史时暂用 30 秒。完全没有历史且决策数也未知时暂用 10 秒。这些是未校准的启动假设。`expected_source` 为 `cohort`、`settlements` 或 `prior`，便于区分。

第四版的三个档位 `anchors_ms` 分别使用同一组历史耗时的第 25、第 50 和第 75 百分位数。将同组时长从小到大排序，从零开始在位置 `(样本数 − 1) × 分位比例` 线性插值。若只有一条历史，三个档位相同。若组内没有历史，则暂用起始估计的 75%、100% 和 125%，标记 `anchor_source=fallback`。`distinct_bins` 是不同档位数，只有一个档位时无法判断模型在选档上是否有增益。

模型只收到这三个档位、当前决策数、威胁数、到期任务数，以及相应的组内历史中位数。提示长度不随回合数增长。模型可以看到作为中间档的组内中位数，不能看到本回合的实际耗时、后续事件或预选答案。分组与模型估计共用历史数据，因此需要同批比较评估模型提供的额外信息。

请求使用 llama.cpp 的 `grammar`、`logprobs` 和 `post_sampling_probs`。输出 `label` 为实际采样字符，`sample_ms` 为该档时长。`probabilities` 将模型返回的三个数字 token 的概率归一化，`top_label` 是其中概率最高的档。固定随机种子下，采样字符可能重复，即使概率和最高概率档不同。若端点拒绝这些参数，保留 `unavailable` 及错误类别，仍输出分组估计。模型概率不能视为经过校准的时间置信度。

权重默认 0.25。至少四个较早配对后，用分组 MAE 除以分组 MAE 加三倍模型 MAE 的和，限制在 0.05 至 0.75。两项都为零时取 0.25。分组参考范围 `expected_range_ms` 和模型参考范围 `range_ms` 以各自估计为中心，半宽取估计值的 25% 和两倍历史中位绝对偏差中较大者，历史不足四条时比例为 50%。两者均采用组内历史。下界不低于零。这些范围尚未验证覆盖概率。

## 严格计分和覆盖率

`model_phase` 记录模型在 `before_settlement`、`settling`、`after_end` 哪个阶段返回。无法判断或未测分别为 `unknown`、`unmeasured`。严格成绩只接收结算开始前已产生的估计。模型在结算开始后才返回时保留 `late` 标记，即使游戏尚未进入下一回合也不改记为提前预测。

| 比较项 | 同批对照 |
|---|---|
| `stat`、`group` | 全局中位数与快速分组估计，限及时产生的基准。 |
| `model` | 严格模型预测，分别与 `paired_stat` 和 `paired_group` 对照。 |
| `blend` | 融合估计，与 `blend_stat` 和 `blend_group` 对照。 |
| `model_by_end` | 回合结束前返回的所有模型估计，与 `group_by_end` 对照。含结算期间返回的结果。 |
| `blend_by_end` | 回合结束前形成的融合估计，与 `blend_group_by_end` 对照。 |
| `during_settlement` | 只看结算开始后且回合结束前返回的模型结果。 |

`current_coverage` 和 `current_rolling` 只统计当前版本。`rolling` 可含此前版本的结果，`coverage` 从第三版开始累计。`eligible` 为已完成、起始观测早于回合结束、有基准且有结算边界的有效实时回合数。`before_settlement` 和 `before_end` 分别列出其中模型提前返回及结束前返回的数量与百分比，分母包括超时和未测回合。观察到的完整历史回放可建立基准，但不计前瞻成绩。

`replay`、`interrupted`、`partial`、`invalid_clock`、`cold_start` 及 `no_cutoff` 不评分。查看 `status` 区分关闭、繁忙、超时、服务不可用和非法输出。时间紧时，模型请求即使成功也可能不符合严格评分条件。

每个 `rolling` 窗口按最近有效样本数计算。先看 `n`，再看平均绝对误差 `mae_ms`、平均绝对百分比误差 `mape_pct`、最近秩的绝对误差第 90 百分位 `p90_abs_ms`、均方根误差 `rmse_ms` 和有符号平均误差 `bias_ms`。有符号误差为实测减去预估。

`baseline_overrun` 表示高出全局中位数的部分大于 250 毫秒、基准的 25% 和两倍中位绝对偏差三者的最大值。`expected_overrun` 和 `forecast_overrun` 分别表示超过分组和模型范围上界。有至少三条历史分项记录时，各分项以与全局相同的方法检查波动，比例改为 50%，输出对应的 `*_spike`。预测误差降低不能单独证明游戏变快或战略质量有所提升。

## 比较第三版和第四版

前三版的输出都可续读。第一版和第二版采用全局中位数和模型倍率，第一版没有融合估计。第三版用自动回合、少量决策回合和多决策回合的历史时长作为三个共用档位。不同组的时长差距较大时，第三版的模型可能把长决策回合的耗时带进纯自动回合。第四版先按当前可见决策分组，再在组内取分位数。

使用已有第三版预测日志的完整副本可以单独检验档位映射的影响。输入应包含 `session`、`start`、`forecast` 和 `result`，并包含当时的历史记录。输出必须是新的本地文件。此模式不启动游戏，不连接模型，不修改源日志。

```powershell
python scripts/forecast_turns.py --compare-v3 --input ../private/archived-forecast.jsonl --output ../private/projection.jsonl
```

每条 `v3_projection` 只使用该回合开始前已经出现的合格历史构造分位档，再沿用当时真实保存的 `label` 和 `probabilities` 计算 `projection_ms`。输出还保留 `v3_ms`、`group_ms`、`wall_ms` 和各自的误差。仅纳入原第三版已实测且符合结束前评分条件的回合，汇总按结算前和回合结束前分列。

`new_inference=false` 表示没有进行新推理。两版提示和档位含义都发生了变化，因此投影仅用于检查数值映射，不能代表第四版模型前瞻准确度。正式评估请看新版本实机的 `current_rolling` 和 `current_coverage`，按 `revision` 和 `cohort` 分组比较同批回合。缺少版本号的旧记录视为第一版。
