# Automated single-player turns

Load a single-player save with FireTuner enabled, turn off the game's automatic end-turn option,
and start the server with `CIV_MCP_FAIR_PLAY=1`. For example, from this checkout in PowerShell:

```powershell
$env:CIV_MCP_FAIR_PLAY = "1"
uv run --frozen civ-mcp
```

When using a desktop MCP client, put the variable in that server's environment and refresh
the tool list by restarting its stdio process. Keep just one client connected to FireTuner.
With fair play enabled, the process exposes exactly the four tools below. The standard profile
retains the original interactive and diagnostic tools as well. Use the restricted profile
for automated play. Enabling FireTuner can affect achievements. The server does not edit
game settings, launch the game, prune saves, select diplomatic answers or force end turns.

## One loop

1. Call `get_turn_snapshot({})`. Check `pending`, `game`, `events`, `tasks`, and `memory`.
   The default map summary includes visible repair sites. For the actual visible hexes use
   `{"map_mode":"full"}`, then `{"map_mode":"delta","since":"<map.cursor>"}`.
   Replace your map on `full=true`. Otherwise remove `hidden` indices and upsert `tiles`.
   Only new or changed visible cells are transmitted on a valid delta. A missing or
   mismatched cursor causes a fresh visible map. Coordinates have origin (0, 0).
   To keep every value but send a field name only once per table, add
   `"tabular":true`. Uniform groups with two or more rows become
   `{"columns":["id","x","y"],"rows":[[7,1,2],[8,3,4]]}`. This applies to
   cities, units, resources, diplomacy, research options and visible tiles.
   The top-level decisions, threats, alerts, notes and pending work stay in
   their native form. Use `civ_mcp.turns.state.unpack_panels` to reverse it.
2. If a decision is needed, call `execute_turn_plan` with the latest `snapshot_id` and
   a `plan` object like the one below. Choose full IDs from the snapshot. The numbers
   in this copy are fictional placeholders.
3. Check `ok`, the verified prefix, `not_run`, and `needs_replan`. Submit
   `advance_until_event` with the **returned** `snapshot_id`, a fresh `request_id`,
   and `max_turns` (1–20, default 5). The settlement timeout is 1–120 seconds per turn
   (default 45). Set the MCP client's timeout high enough for the whole batch.
   Add `decision_snapshot=true` to request a verified summary on an event or
   at the turn limit. It includes visible repairs, outstanding tasks and decision
   context. This option also works on successful `execute_turn_plan` requests.
   Use it only on a successful, non-replayed request with matching snapshot ID,
   state hash and turn. Otherwise read the current state.
   `advanced` counts stable transitions. A diplomatic interruption can display
   the next turn before it has been confirmed. Inspect the event and the
   [recovery steps](PACING.md#interrupted-settlements) before any more orders.
4. On `stop="limit"` with no new events, pass the returned handle into the next batch
   locally. When `needs_replan` is true, check the events before choosing another action.
   Get a fresh snapshot after manual UI actions. Some events require a player decision
   in the game. An unattended batch cannot resolve a governor choice or a war on its own.
5. Call `get_turn_metrics` with an optional `limit` of 1–500 for recent server traces.

Military threats and `city_at_risk` pause every unattended batch. Review the
affected city for damage, pillaged districts, a food deficit or a projected
loyalty drop below 30 within five turns. Even minor damage requires review.
Finish **all** current orders and check a fresh snapshot. Once the game permits
ending the turn, a player who has assessed all remaining risks may pass that
snapshot's non-null `review_token` as `reviewed_risk` with `max_turns=1`.
Do not automate this confirmation. It cannot run queued orders or override
an in-game blocker, a pending request, a decision or an unknown event.
Changed damage invalidates the token even if the event name is unchanged.
Persistent risks require a fresh decision on each turn.

A non-blocking military notification (barbarians spotted, a city under attack,
or a declaration of war) also requires review, even if its source has moved
away. The server leaves these notifications in place. A promotion, a
production choice, or any other unresolved decision precludes confirmation.
During settlement, the scheduler can close four kinds of informational screens
through the game's visible, enabled Close action. These cover natural disasters,
completed wonders, natural wonder discoveries and completed projects. It waits
on ambiguous screens and suspends map observation during cinematics. An
unknown or repeated screen can time out. A fresh snapshot and explicit
reconciliation are required before sending another order.

Example plan for a builder moving to a visible damaged pasture and a separate archer
holding position for one turn:

```json
{
  "plan_id": "pasture-demo",
  "commands": [
    {"id":"go","action":"move","unit_id":196610,"x":5,"y":4},
    {"id":"hold","action":"skip","unit_id":262147},
    {"id":"fix","action":"repair","unit_id":196610,"x":5,"y":4,"depends_on":["go"]}
  ],
  "memory": {"goal":"Restore horses while keeping the capital defended"}
}
```

Example standing plan. Production and research wait until the corresponding queue is idle.
The archer is the **only** unit authorized to wait repeatedly. A new threat stops the batch.

```json
{
  "plan_id":"schedule-demo",
  "tasks":[
    {"id":"science","action":"research","item":"TECH_THE_WHEEL"},
    {"id":"defense","action":"production","city_id":327684,"item":"UNIT_ARCHER"},
    {"id":"culture","action":"production","city_id":393221,"item":"BUILDING_MONUMENT"},
    {"id":"guard","action":"skip","unit_id":262147,"repeat_until":12}
  ]
}
```

### Commands and tasks

| Action | Arguments | Verification |
| --- | --- | --- |
| `move` | `unit_id, x, y` | The unit reached the requested tile or planned waypoint. |
| `repair` / `improve` | `unit_id`, tile and, for improve, `item` starting with `IMPROVEMENT_` | An owned tile was repaired or changed to the requested improvement. |
| `skip` / `fortify` / `heal` / `alert` / `sleep` | `unit_id` | The unit has the expected activity and no longer needs orders. |
| `production` | `city_id, item` and a visible owned location for a wonder or district | The queue is active on that exact item. |
| `research` / `civic` | `item` starting with `TECH_` or `CIVIC_` | The chosen item is active. |

Each immediate command has a unique `id`. Use `depends_on` for ordering, including repeated
actions by one unit. Independent commands are preflighted together and each layer is
read back before its dependents run. Up to 64 immediate commands and 128 outstanding
tasks are supported. Use `replace:true` explicitly to change existing production or
research. An in-flight game action has no general undo operation.

Queued tasks have a separate ID space and can depend on earlier queued tasks. They
run FIFO per actor, never replace production or research, and support `start_turn` and
inclusive `deadline`. Builder tasks must name a tile. Only a scheduled `skip` may use
`repeat_until` (inclusive). Use a new plan with `cancel:["task-id"]` to remove a task.
Remove dependent tasks too or insert a valid replacement. A `memory` object updates
strategy notes by key. Use JSON null to delete a key.

The local scheduler asks the normal movement engine for a path and reachable tiles,
then validates the exact segment, movement allowance, occupancy, ownership and visible
destination. A scheduled move can take multiple turns. An immediate move must arrive
in one. The path may not cross fog, enter hostile territory or attack. Unknown targets,
unassigned units and idle queues without a scheduled action are decision points.
An expired task, blocked path, unexpected combat, new contact, political decision,
economic emergency or unknown blocker stops automatic play.

### Recovery

- Use unique plan and advance IDs (1–64 letters, digits, underscores or hyphens).
  Keep the exact arguments for reconciliation. A known completed request returns
  `replayed=true`. Its historical handle may already be stale.
- A stale handle, lost session or game reload requires a fresh snapshot. A divergent
  reload or rollback starts a separate SQLite timeline. An identical game state can
  reattach to the plan across a server restart.
- If a transport error happens after sending a command, read `pending` in a new
  snapshot. Keep its `verified` prefix and compare `unconfirmed` intents with
  current visible state and outstanding tasks.
  Leave uncertainty unresolved until a player or planner can reconcile it. To close
  the pending request, send a **new** plan with `acknowledge` set to the old
  request ID. Cancel or correct any queued work that has already happened. Acknowledging
  the old request does not reverse it or replay it.
- Use one live server per game. Keep the database and its WAL together. If sharing
  test results, omit game saves, the SQLite database and private strategic notes.

## Model boundary and traces

Pass an initialized MCP SDK `ClientSession` and your own asynchronous planner:

```python
from civ_mcp.turns.client import TurnClient

client = TurnClient(session, "private/turn-traces.jsonl")
result = await client.play(planner, max_turns=12, batch=4)
```

The planner takes a snapshot and returns a plan dictionary or `None` to stop.
The default summary loop reuses a matching decision snapshot after an event.
It rechecks live state and the handle before submitting any subsequent orders.
Set `tabular=True` in `play` if your planner understands the lossless tables
above. The callback receives the packed snapshot, while the client keeps the
ordinary snapshot for bookkeeping. Existing callers can keep their current schema.
Use `map_mode="full"` in `play` for a planner that needs visible tile detail.
Each full snapshot makes a fresh game-side read without using a prior map ticket.
The caller controls the provider, spending and how much of the visible state to send.
No paid provider is called automatically. To instrument a custom loop call
`await client.infer(your_model_request())` and `await client.call(tool, **arguments)`.
Keep a single sequential caller per client.

| Metric | Boundary |
| --- | --- |
| `model_ms` | Actual awaited planner time on the client. Includes provider latency and work in your callback. |
| `mcp_rtt_ms` | Client clock around the complete MCP request and result. |
| `mcp_ms` | Round trip minus server handler time, including SDK, queuing and serialization. |
| `server_ms` | Server handler, including game I/O and the turn lock. |
| `firetuner_ms` | Nested game connection round trips, including Lua and game frame scheduling. |
| `lua_ms` | Sum of measured UI Lua body times, including emitting rows. Null if coverage is incomplete. |
| `settlement_ms` | Sending end turn through confirmation of stable new state, including polls and final reads. |

Join client and server samples on `trace`. The server cannot time the client or a
remote model by itself. Missing intervals are null. Several spans overlap, so adding
these columns double-counts elapsed time. The server keeps the most recent 10,000 samples.

## Reproduce a controlled comparison

`scripts/benchmark_turns.py` launches its own local stdio server with an isolated
database. Start with the same **test copy** of the single-player save for each arm.
Keep all other FireTuner clients disconnected. The script never selects or deletes saves.
For `wire` and `split`, extract baseline commit
`b7b07eab5447fea59364835fa2325003c955cf0c` to a separate directory and pass its `src`
as `--baseline-src`. The script checks the old transport source hashes.

```powershell
uv run --frozen python scripts/benchmark_turns.py --mode split --baseline-src ../baseline/src --reads 10 --output reads.jsonl
uv run --frozen python scripts/benchmark_turns.py --mode fast --reads 10 --output reads.jsonl
uv run --frozen python scripts/summarize_turns.py reads.jsonl
```

`split` runs eight UI sections on the archived transport. `wire` runs the same
batched logic over that transport. `fast` uses correlated replies. The comparison
deliberately avoids legacy global map scans, automatic dialog dismissal and unsafe
write retries. It measures the effect of transport and batching under a shared policy.
It cannot establish a general model speedup, win rate or full legacy gameplay cost.

For a live turn, prepare a local scenario JSON with `save_sha256`, `start_hash`,
`end_hash`, `plan`, `max_turns`, `expected_turns`, `expected_orders` (ordered IDs) and
`expected_events` (required kinds). Pin the expected result from a reference play first.
Pass `--play --scenario scenario.json --save <test-copy-path>` to each arm. This
modifies the active game and may rotate autosaves. Back up your saves first.
The hash of the named file and the current in-game observation must both match.
Alternate arm order across pairs. Warmup, independent post-check and reload are outside
the timed interval. Keep raw results from failed trials. The summary refuses to report
a speedup if quality checks or paired outcomes diverge.

### Measuring a real local model

The optional `scripts/benchmark_planner.py` tests a constrained decision with a
builder, a city guard, two or more adjacent damaged improvements and a strategic
resource priority. It rejects a changed board or a hostile military threat.
It is a reproducible decision experiment, not a general-purpose strategy agent.
Supply an OpenAI-compatible llama-server on loopback with alias `civ-local`.
It must support chat completions and a JSON-schema response. No key is required.
Start your own local model and keep provider, decoding settings, policy, and
allowed choices fixed. Do not use this on observations you do not intend to
share with that local process.

- To record one private observation locally, run
  `uv run --frozen python scripts/benchmark_turns.py --capture full-ui-rows.txt`.
  Supply a new filename outside any directory you intend to publish.
- For offline pairs, pass `--observation <full-ui-rows.txt> --scenario <scenario.json>
  --output <new-file.jsonl> --pairs 3 --warmup` to the planner script. The observation
  is the set of UI rows before parsing, taken from a single full snapshot. The CLI
  validates the ticket, state hash, candidate set and matching plan.
- For live turns, add `--planner raw` or `--planner compact` to the benchmark's
  `--play` invocation. Both read the same visible map and offer the same choices.
  The raw mode sends empire panels and all damaged sites. Compact mode sends only
  fields used for this repair decision. Use a separate output file per comparison.
  Mixed payload and transport experiments measure their combined effect.
- For a lossless comparison, pass `--modes raw tabular` to the offline planner
  script, or use `--planner tabular` in a live run. This uses the same fields
  and options as raw and checks a round trip before contacting the model.
  The compact repair-specific input is useful only for that bounded choice.
  Use full observations for strategic decisions involving other tiles.
  To check either offline experiment, run
  `python scripts/summarize_turns.py --planner <results.jsonl>`. Each pair must
  contain each requested mode once, with an identical model, plan and option set.
  Warmups are checked and counted separately, then excluded from timing.
- A planner refusal is recorded. Failure to match the pinned plan stops before
  any game command. The final audit re-reads all currently visible tiles and
  compares the returned state hash to both the audit and the reference.

The trace field `settlement_attempts` counts attempts, including blocked or timed
out attempts, and `settled_turns` counts stable confirmations. `settlement_ms`
includes failed waits for troubleshooting. Report these separately from successes.
`TurnClient.play` writes a separate model-only sample if a planner declines.
In a custom loop, call `client.flush_model(turn)` when no subsequent MCP call is due.

To separate input and transport effects, collect the four combinations of
`wire`/`fast` with `raw`/`compact` in balanced order using the same scenario.
Run `python scripts/summarize_turns.py --crossed first.jsonl second.jsonl` to
check prompt fingerprints, model choice, equal sample counts and game outcomes.


### Partial travel

For queued movement the server selects a legal reachable stop on the visible
game path, then validates the actual route to that stop. It will not
silently send a different destination for a direct command. A verified
waypoint short of the goal that leaves the unit ready with movement left
returns `movement_review` and retains the task. The event includes the task,
unit, position, goal and remaining movement. It never authorizes a skipped
unit order. Inspect the new board before continuing. No reachable progress
on a queued route is distinguished from a direct order outside this turn's
range. Fog, a blocked destination and an unverified result still stop play.
