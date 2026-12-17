# Local strategy compiler

`civ_mcp.turns.strategy.compile_strategy` translates an explicitly approved
short-term plan into the existing [turn queue](fast-turns.md). It runs inside
the Python client, without a game connection, model call or database handle.
The result is a proposal. Only the caller can submit it to `execute_turn_plan`.
The ordinary server checks, verification, SQLite journal and event stops still
apply. The compiler never approves risks, acknowledges pending work, replaces
orders, cancels tasks or ends turns.

## Inputs and example

Use a fresh, complete `get_turn_snapshot` response. Packed panels are supported.
A map summary is sufficient for these orders. If a previously queued movement
needs a tile check, provide the full visible map. Carry any unresolved events
from the previous action into the snapshot as the standard turn client does.

The example assumes turn 10, a military unit at (1, 0), and a city currently
building a Monument. The Wheel and Early Empire are already in progress. The
IDs and choices are illustrative. Set `approved` only after the player has
authorized the instructions. Approval is an input from a trusted caller.

```python
from civ_mcp.turns.strategy import compile_strategy

brief = {
    "id": "capital-10",
    "approved": True,
    "goal": "Keep the capital guarded while expanding its food supply",
    "until": 14,
    "target": {"metric": "population", "at_least": 6},
    "guards": [{"unit_id": 65537, "x": 1, "y": 0, "until": 12}],
    "production": [
        {"city_id": 65536, "items": ["BUILDING_MONUMENT", "BUILDING_GRANARY"]}
    ],
    "research": ["TECH_THE_WHEEL", "TECH_WRITING"],
    "civics": ["CIVIC_EARLY_EMPIRE", "CIVIC_STATE_WORKFORCE"],
}
result = compile_strategy(
    snapshot, brief, available_builds={65536: ["BUILDING_GRANARY"]}
)
if result["status"] == "ready":
    arguments = {"snapshot_id": result["snapshot_id"], "plan": result["plan"]}
```

The standard snapshot does not include a catalog of eligible builds. Supply
`available_builds` using the player's current legal production choices for
each relevant city, keyed by integer city ID. Include only items requiring no
placement, excluding wonders and districts. Check the list against the same
snapshot before compiling. The compiler does not discover hidden information
or predict future eligibility. The server checks the actual city queue and
the game's production rules again when dispatching an order.

## How the instructions are applied

- **Scope.** Give each distinct brief a new `id`. Include full city and unit
  IDs. The overall `until` and each guard deadline are inclusive. Omit
  categories the brief does not manage. Each pending decision must still have
  an approved order in the brief or the existing queue.
- **Sequences.** List the active item first when a queue is busy. This is an
  expectation to check. Only subsequent items become tasks. An idle queue
  starts with the first item. Multiple in-game production entries, duplicate
  items, competing schedules for the same actor and capacity beyond 128
  combined pending tasks require review. The server's FIFO scheduler checks
  technologies and civics as they become due.
- **Production alternatives.** On an initially idle city, an entry such as
  `{"city_id":65536,"items":["UNIT_SCOUT"],"if_unavailable":"UNIT_ARCHER"}`
  permits exactly that fallback for its first item if the supplied choices
  exclude the primary and include the alternative. Its city ID appears in
  `alternatives`. The selection stays fixed after submission. The compiler
  requires current build choices for all newly scheduled production tasks,
  and again when a previously scheduled city is idle.
- **Guards.** Only a military unit already on the approved tile can receive a
  repeated `skip`. The task pins both coordinates. A displacement stops the
  scheduler. The compiler never moves the guard or assigns another unit.
- **Goals.** The text in `goal` is a note. An optional `target` compares
  `at_least` with the visible city count, total population, gold, faith,
  science or culture. Science and culture are per-turn yields. Inspect
  `progress` to compare the measured value with the threshold.
- **Persistence.** Submission writes ordinary tasks and one namespaced memory
  entry with the brief ID, goal, deadline, selected alternatives and a digest.
  Retain the original brief locally. Recompile it against the latest snapshot
  to check the remaining sequence. A missing or changed task requires review
  when the visible state cannot explain its disappearance. The compiler
  never resubmits a completed prefix or overwrites unrelated notes. If a
  technology or civic has left the FIFO and is still listed as available
  without being the current choice, the compiler reports `queue_changed`.
  The `actual` list identifies the unfinished items. This check applies both
  when research is idle and when a later item has already started.

## Caller decisions

| Status | Meaning |
| --- | --- |
| `ready` | A new Plan can be reviewed and submitted with the exact returned snapshot handle. Check the server result before proceeding. |
| `waiting` | The accepted brief still matches the snapshot. No new Plan is needed. |
| `complete` | The measurable target is met and no tasks from this brief remain. Stop. |
| `review` | Inspect `review` for the reason, actor, expected state and actual state. Resolve the issue and obtain a fresh snapshot. |
| `expired` | The approved deadline has passed. Review outstanding tasks before approving new instructions. |

`max_advance` is a client-side upper bound for a subsequent supervised batch.
It is zero on completion or review. A measurable target limits the batch to
one turn so the caller can check it again. Without a target, the bound is the
remaining authorized turns, up to 20. The compiler does not enforce this limit
on independent calls. A target reached with pending tasks requires an explicit
decision about those tasks. Existing SQLite tasks remain in place.

If a new threat, war, city risk, loss, pending result, unknown blocker or other
strategic event appears, stop for review. Never supply a `reviewed_risk` token
automatically. A changed snapshot invalidates the proposal. Re-read after a
reload, a failed request, a replay response or any manual UI action.

## Offline verification

```sh
python -m pytest -q tests/test_turn_strategy.py
```

The tests use simulated game responses and the existing SQLite store, including
a close and reopen. They do not require a running game.


## Returning to routine play

A client may use `quiet_handoff(result, original_turn)` after a single
supervised turn. Request `decision_snapshot=True`. Resume only when the
verified result and inline state agree, the one turn is complete and the
next turn has no threats, events or pending orders. Use a new request ID,
the returned snapshot handle and an explicit remaining budget. Never forward
a review token. A false result requires inspection. The server independently
rechecks the new state, all blockers and any performance hold.

## Optional replies to routine conversations

`routine_reply(rows, *, welcome=False, delegation=False)` is a pure Python
selector for a client's UI adapter. Pass all rows from **one current read**
of a visible, incoming conversation with a known AI. The adapter must report
every enabled button and its verified choice. Keep the exact localized
labels. Never combine observations, invent missing choices or remove unfamiliar
rows. Row order is immaterial.

| Row | Meaning |
| --- | --- |
| `message\|text` | Optional, at most once. No decisions use message wording. |
| `button\|label` | One row per visible enabled button. Labels must be unique. |
| `dialog\|player\|session\|source\|civilization\|conversation` | Exactly one AI-initiated dialog. Source equals player, using player IDs 1–62 and a nonnegative session ID. |
| `choice\|player\|session\|state\|response\|label` | Each choice matches this dialog and exactly one button, and every button has a choice. |

By default the only suggestion is `GOODBYE/EXIT` as the sole choice.
`welcome=True` permits a visible `POSITIVE` reply to `FIRST_MEET_GREETING`
or `FIRST_MEET_VISIT_RECIPIENT`, optionally alongside that same state's
`EXIT`. `delegation=True` permits a visible `DELEGATION_FROM_AI/POSITIVE`
with an optional `NEGATIVE`. The only permitted mixed dialog has **both**
delegation choices plus `GOODBYE/EXIT`. It requires delegation permission
and selects the positive delegation response.

```python
from civ_mcp.turns.strategy import routine_reply

rows = [
    "button|Goodbye",
    "dialog|4|0|4|CIVILIZATION_CANADA|conversation",
    "choice|4|0|GOODBYE|EXIT|Goodbye",
]
suggestion = routine_reply(rows)
assert suggestion == {
    "player_id": 4, "session_id": 0, "state": "GOODBYE", "response": "EXIT"
}
```

Offers, negotiations, multiple sessions, mismatched labels, unknown choices
and invalid rows return `None`. Defer to the player on any such result.
The function cannot determine freshness from text alone. Before acting,
the caller must recheck the active game, known AI, session, risks and exact
enabled choices. This helper never sends a response, grants risk approval,
opens diplomacy or advances a turn.

## Strategic resource reserves / 战略资源储备

`decline_reserve_offer(rows, reserves, stock)` only suggests a refusal when
a feasible sale would leave player 0 **below** an explicit reserve. Use a
single current UI read and exact integer quantities from the same snapshot.
It recognizes one shipment of iron, horses, coal, aluminum or oil. The buyer
may pay gold immediately, over 30 turns or with one payment of each type,
and may grant 30 turns of open borders. Only resources with an explicit
reserve and visible balance are eligible.
Only ordinary incoming deals with matching Simplified Chinese or English
buttons qualify. A gift, demand, unknown term or uncertain balance returns
`None`. This function never accepts a deal.

```python
from civ_mcp.turns.strategy import decline_reserve_offer

rows = [
    "offer|0_RESOURCE_IRON_20_0,7_borders_0_30,7_gold_4_30|成交|true",
    "dialog|7|7|7|CIVILIZATION_GREECE|deal",
    "choice|7|7|INCOMING_DEAL|NEGATIVE|拒绝交易",
]
proposal = decline_reserve_offer(rows, {"RESOURCE_IRON": 20}, {"RESOURCE_IRON": 35})
assert proposal == {
    "player_id": 7,
    "session_id": 7,
    "terms": "0_RESOURCE_IRON_20_0,7_borders_0_30,7_gold_4_30",
}
```

Before declining, the caller must recheck the full unchanged signature,
the active parties, ordinary trade buttons and available stock. Any change
requires a fresh assessment. `None` leaves the decision to the player.

本地玩家 0 只在卖出铁、马、煤、铝或石油后会低于指定储备时收到拒绝建议。上例库存
35 铁，卖出 20 后剩 15，低于 20 的储备线。若库存为 40，卖出后恰好
达到储备线，函数返回 `None`，交给玩家判断。马的键名为
`RESOURCE_HORSES`。只识别单种资源换金及买方可选的开放边界。赠礼、
索取、混合条款或库存不明时不作建议。执行前必须重新核对会话双方、
普通交易按钮、完整原始签名和库存。函数不会接受报价或操作游戏。


### Reading a stopped queue

`decision_brief(snapshot)` preserves server events and lists due task IDs,
map checks and read-only menu hints. When a summary omits a target tile,
`map_checks` identifies the task to check against a fresh full visible map.
Later tasks can still reveal an unavailable technology or civic. A server
report that a tile is invisible remains in `events` even on a summary.

For a live diplomatic dialog during play or settlement, the only hint is
`dialogs`. Inspect the visible conversation before deciding what to do.
The brief leaves orders empty and retains war and other risk events. Pending
writes, maintenance pauses, replayed results and concurrent congress sessions
suppress this hint. The helper cannot select a response or grant approval.

### Partial builder movement

An incomplete, verified move can still leave movement points when a river,
road or friendly unit changes the legal route. On a single `movement_review`
the caller may ask `builder_waypoint(advance_result, fresh_snapshot, rows)`
for one immediate move. Obtain a new full **visible** map at the same state
hash. Read reachable tiles for that builder using the game's normal path and
reachability queries. Supply `unit|id|x|y|remaining|true` followed by
`hex|x|y` rows for currently visible reachable stops only. The adapter must
check paths and bind that read to the same snapshot. The helper has no
connection or authority of its own.

The candidate must reduce the wrapped hex distance to the original queued
destination and lie on owned, passable, unoccupied land. An extra geometric
step is allowed for a river or road. A changed route, danger, uncertain
write, already reachable destination or missing map returns `None`.
Submit at most one candidate per turn via `execute_turn_plan`. Keep the
original FIFO intact. Check actual coordinates, task identity and the new
events before resuming within the original turn budget. Never propagate a
prior risk approval.

A separately approved option, `allow_short_wait=True`, may return a single
`skip` for the builder. Append `short|x|y` only if the game's **unfiltered**
reachable set exists, excludes this owned adjacent goal, and a fresh direct
path to it exists. A healthy builder with partially spent movement must have
a matching subsequent queued improvement or repair and sufficient time left
on both deadlines. Keep both tasks and verify the unit's location and status
after the skip. An absent or filtered path alone never authorizes a wait.

### Optional diplomacy and arrival decisions

`routine_reply(rows, embassy=True)` recognizes a single incoming embassy
request with a complete positive, negative and exit choice set. It defaults
to off, separately from delegations. Require a stable live conversation and
a peaceful, approved relationship before dispatch. An offer or another
button invalidates the match.

`activation_on_arrival(snapshot, rows, order)` is a pure check for a previously
approved use of one engineer, merchant or scientist. Pin `unit_id`,
`individual_id`, `individual`, `x`, `y`, `charges`, `until` and
`approved=True`. Use the same player's fresh menu beginning with
`great_people|turn` followed by candidate rows and
`person|unit_id|individual_id|individual|x|y|charges|true|activate`.
A matching decision yields arguments for an existing player UI adapter.
No command is issued by this helper or added to the public server.
Recheck the enabled command, verify the intended effect and charge delta,
and stop for any unrelated change. A unit disappearing alone is insufficient.

### Staging one reviewed turn

`stage_standing_orders(previous, current, approved=True)` is opt-in. Call it
after a reviewed end has returned the next board, before handing that board
back for the **next** review. It returns a normal plan or `None`. It cannot
issue an end turn or authorize risk. It requires the previous reviewed board,
the same FIFO and war roster, the same cities and units, no injuries or
unresolved decisions, and no visible foreign enemy units. A new or changed
hostile unit, a barbarian within four hexes of a city or unit, an expired or
displaced guard, a special blocker, or a pending write cancels staging.
Both snapshots must contain the same campaign identifier in `map.cursor`.
The map revision may stay the same or increase. Missing or malformed cursors,
a different campaign and a lower revision all require a new review.

Only pinned repeat holds and due ordinary builds, research and civics are
eligible. The plan retires just the completed FIFO entries on success. Keep
the server snapshot check and the full independent review of the returned
board. There is no automatic ending of a war turn.

### Third-party messages during a submitted war turn

Use `reviewed_settlement(snapshot, reviewed_wars=[...])` only for the turn
already submitted after review. Pass the exact previously approved roster,
never one inferred from a new interruption. The helper checks both the war
event and diplomatic contacts. `reviewed_goodbye(snapshot, rows,
reviewed_wars=[...])` returns a suggestion only for a third party with
a single exit. Trade, peace, invitations, changed rosters and maintenance
holds require review. Neither function sends a command. Check stable UI rows
twice, verify the speaker and active buttons again at dispatch, then observe
the submitted turn without submitting a second end turn. Stop at the next
turn boundary.

### City defenses in a decision snapshot

Where the installed city-center API exposes these counters, each owned city
now includes `max_hp`, `wall_max_hp`, `wall_damage` and `defense` alongside
the existing garrison `damage`. Subtract damage from the respective maximum
to get remaining health. Missing fields mean unavailable information. Zero
wall capacity means no wall. Defenses are read in the same Lua pass, bound
to the snapshot fingerprint and checked by city ID. A damaged wall with a
visible hostile unit prompts review. An already escaped enemy spy report
still stops advancement. A reviewed, nonblocking report permits one
explicit end turn. Any actual escape selection remains a blocker.
