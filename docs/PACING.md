# Pause after severe delays

Use one fair-play server per campaign. Set both environment variables before starting it.

```powershell
$env:CIV_MCP_TURN_TRACE = "$HOME\.civ6-mcp\turns.jsonl"
$env:CIV_MCP_DELAY_LIMIT = "3"
```

The default limit is 0 (disabled). A positive limit from 1 through 100 enables the gate in the campaign SQLite database. The independent [forecast process](FORECAST.md) may run alongside this gate. Its predictions and model outputs have no permission to play or release a pause.

## Counting

Each completed turn contributes at most one strike. Strikes accumulate across normal turns and restarts within the same campaign. Historical observations from before the feature was enabled are not automatically imported. An interruption for diplomacy can take time even without advancing the turn. Count that interval once when the next turn is observed. A disconnected request alone cannot count as a complete turn.

- Any turn taking at least 60 seconds of active elapsed time is severe.
- For an automatic turn with no recorded decision or threat at the start, an active duration above both 12 seconds and 2.5 times the median of the last 20 uninterrupted automatic turns is also severe. Without prior samples the starting median is 4 seconds.
- `wall_ms` covers the full interval from the first accepted turn snapshot to the next. `maintenance_ms` measures recorded review holds. `user_pause_ms` measures explicit breaks paired with an exact return. `active_ms` subtracts both from `wall_ms`. Normal thinking, communication, dialogs, retries and idle time remain in active elapsed time. The timeline also reports `delay_budget_ms`, `severe` and `severe_count`.
- Compare forecasts made before settlement separately from those completed during settlement. Do not add Lua time to the server total or interpret unclassified waits as model inference.

## Reviewing the stop

A `performance_pause` event ends a batch before the next game order, even with budget remaining. The game stays open. State reads remain available. All new turn-plan writes and advances through this server stop until review. A stored receipt can still be read by replaying its original request. This feature does not lock the game's own controls or other clients. Reopen the same database with the same configuration to continue.

List pending pauses locally. Use the path set in `CIV_MCP_TURN_DB` if different.

```powershell
python -m civ_mcp.turns.pace --db "$HOME\.civ6-mcp\turns.sqlite3"
```

Compare the flagged turns with the per-call and forecast records. Check rule failures and unexpected choices as well as latency. Correct the cause, test it, and record what actually changed and what was verified. Use the ticket from the list.

```powershell
python -m civ_mcp.turns.pace --db "$HOME\.civ6-mcp\turns.sqlite3" --resolve "<ticket>" --change "<specific change>" --verification "<test and result>"
```

This records the review and resets the count for subsequent turns. It does not run tests or play a turn. Read a fresh snapshot, check the plan and explicitly request the next action. Never use a pending order acknowledgement for this purpose. A missing or unwritable timeline with the gate enabled stops further writes. Correct the file problem and reopen the server. Keep the database, review notes and logs private.

## Avoid duplicate reads

On a new `execute_turn_plan` request, set `decision_snapshot=true` to request the verified summary after the journal commits. The same option on `advance_until_event` returns a summary at a decision or turn limit. Use it only for a successful original response with matching turn, state hash and snapshot ID. On replay, failure, missing summary or a request for a full map, read the current state. Each subsequent write independently reads and validates the game. A task with `action="skip"` can supply both `guard_x` and `guard_y`. A displaced guard stops the plan before another skip is sent.

## Interrupted settlements

A restart during diplomacy or a disaster can leave one open ledger entry.
If the same game session is first seen on the immediately following active
turn, the clock records the whole gap through that observation, including
downtime. This is flagged as recovered, interrupted and partial. The missing
component timings remain null. The pause counter still includes an overrun.
An unrelated session or a skipped turn cannot supply that boundary.

A Python integration that has handled a visible dialog may call
`Turns.resume_interrupted` under its turn lock and channel, using the last
inactive snapshot. It only polls the acknowledged end and can close the
informational screens for disasters, completed wonders, newly discovered
natural wonders and completed projects through their enabled Close buttons.
Each kind has its own counter. The scheduler waits on unknown cinematics
or multiple recognized screens. More than 16 reports during a single
settlement require manual review.
Unresolved sessions, stale handles, pending writes and pauses are refused.
There is no second end-turn command. Check all returned events before acting.
The public snapshot tool remains read-only.


## Saving and leaving

Use the normal in-game save controls and verify the file. Stop the server
with no unacknowledged orders or maintenance hold. To log a voluntary break
on an open turn, use the **id of its turn_begin event** from the private
timeline. A tool's request ID, a performance ticket and a turn number do
not identify that event.

```powershell
python -m civ_mcp.turns.pace --db "$HOME\.civ6-mcp\turns.sqlite3" --suspend "<turn_begin id>"
```

The clock stops for accounting purposes when this command succeeds.
It never backdates a break, edits a save, releases a hold or resets strikes.
Restart with the same ledger and trace. Only a matching player-visible
fingerprint on the same open turn credits the break. A fresh Lua session
changes the snapshot handle, so always get a fresh snapshot. Reused orders,
mismatched saves and skipped turns receive no credit. A divergent reload
or rollback gets its own timeline. With no explicit stop marker, the
elapsed gap remains in the wall and active totals.

Rejoining an open turn marks it partial and recovered. Unavailable timing
components and the original settlement cutoff stay null. Such turns cannot
train forecasts. A recovered turn can still trigger a hold.

## Dialogs during settlement

The polling closure includes the original submitted turn when resuming.
The display may already show the next turn during a dialog. Missing,
inconsistent or stale origin information requires review. The regular delay
starts at 80 ms and grows to 230 ms. After 12 seconds of unchanged wait
responses the maximum interval rises to 500 ms. Progress resets this backoff.
Closing a verified information screen restarts at 80 ms. Wait limits and
the two matching final reads remain in force.

A Python adapter can use `civ_mcp.turns.client.dialog_retry_delay` to
schedule **read-only** probes of an already known session. Pass the exact
read result with `read=True`, `sent=False`, and the consecutive miss count
starting at 1. Only an empty dialog or the two explicit missing-conversation
conditions qualify. A return of `None` means stop. Enforce a separate
deadline, re-read state for each probe and clear previous button confirmations
on any miss. A changed snapshot requires a fresh assessment. Always check
the current speaker and enabled buttons again before replying. This helper
returns seconds only. The four restricted MCP tools never answer a dialog
or approve an offer.
