"""Campaign-isolated SQLite store. No lock is held during a network wait."""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import time
from pathlib import Path

from .plan import Plan, Task
from .state import State, digest, encode

_SCHEMA = """
CREATE TABLE IF NOT EXISTS campaigns (
    scope TEXT PRIMARY KEY, game TEXT NOT NULL, session TEXT NOT NULL,
    turn INTEGER NOT NULL, fingerprint TEXT NOT NULL, revision INTEGER NOT NULL,
    version INTEGER NOT NULL DEFAULT 0, summary TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS campaign_lookup ON campaigns(game,session);
CREATE TABLE IF NOT EXISTS tiles (
    scope TEXT NOT NULL, idx INTEGER NOT NULL, revision INTEGER NOT NULL,
    data TEXT, PRIMARY KEY(scope,idx)
);
CREATE TABLE IF NOT EXISTS strategy (
    scope TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL, turn INTEGER NOT NULL,
    PRIMARY KEY(scope,key)
);
CREATE TABLE IF NOT EXISTS tasks (
    scope TEXT NOT NULL, position INTEGER NOT NULL, data TEXT NOT NULL,
    PRIMARY KEY(scope,position)
);
CREATE TABLE IF NOT EXISTS journal (
    scope TEXT NOT NULL, request TEXT NOT NULL, signature TEXT NOT NULL,
    turn INTEGER NOT NULL, status TEXT NOT NULL, detail TEXT NOT NULL,
    PRIMARY KEY(scope,request)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_inflight ON journal(scope) WHERE status='pending';
CREATE TABLE IF NOT EXISTS samples (
    id INTEGER PRIMARY KEY, created REAL NOT NULL, trace TEXT UNIQUE NOT NULL,
    scope TEXT, turn INTEGER, tool TEXT NOT NULL, data TEXT NOT NULL
);
"""


def _summary(state: State) -> dict:
    return {
        "units": {str(u["id"]): u["hp"] for u in state.records["unit"]},
        "cities": [c["id"] for c in state.records["city"]],
        "met": [c["id"] for c in state.records["diplo"] if c["major"]],
    }


def _handle(state: State, version: int) -> str:
    return digest([state.scope, state.session, state.fingerprint, version])


class Store:
    def __init__(self, path: str | Path | None = None):
        if path is None:
            path = (
                os.getenv("CIV_MCP_TURN_DB")
                or Path.home() / ".civ6-mcp" / "turns.sqlite3"
            )
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=2)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(_SCHEMA)

    def close(self):
        self.db.close()

    def _one(self, sql, *params):
        return self.db.execute(sql, params).fetchone()

    def observe(self, state: State) -> list[dict]:
        """Reattach on server restart. Fork on rollback or divergent reload."""
        g, session = state.game_key, state.session
        current = _summary(state)
        events = []
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            old = self._one(
                "SELECT * FROM campaigns WHERE game=? ORDER BY rowid DESC LIMIT 1", g
            )
            if old and (
                old["turn"] > state.turn
                or (
                    old["session"] != session
                    and old["fingerprint"] != state.fingerprint
                )
            ):
                events.append({"type": "new_timeline", "reason": "reload_or_rollback"})
                old = None
            if not old:
                state.scope = secrets.token_hex(12)
                self.db.execute(
                    "INSERT INTO campaigns VALUES(?,?,?,?,?,?,?,?)",
                    (
                        state.scope,
                        g,
                        session,
                        state.turn,
                        state.fingerprint,
                        0,
                        0,
                        encode(current),
                    ),
                )
            else:
                state.scope = old["scope"]
                if (
                    old["session"] != session
                    and old["turn"] == state.turn
                    and old["fingerprint"] == state.fingerprint
                    and self._one(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pace_turns'"
                    )
                ):
                    # An exact reload changes the Lua session. Transfer only an
                    # open clock in the same transaction as the campaign row.
                    # Old snapshot handles remain invalid, including on restart.
                    self.db.execute(
                        "UPDATE pace_turns SET session=? WHERE scope=? AND turn=? "
                        "AND session=? AND wall IS NULL",
                        (session, state.scope, state.turn, old["session"]),
                    )
                prior = json.loads(old["summary"])
                # Reading a snapshot (including the internal freshness check)
                # must not acknowledge a loss, a hit, or a new encounter.
                if old["turn"] == state.turn:
                    events.extend(prior.get("alerts", []))
                for uid, hp in prior["units"].items():
                    if uid not in current["units"]:
                        if int(uid) not in state.consumed:
                            events.append({"type": "unit_lost", "unit_id": int(uid)})
                    elif hp > current["units"][uid]:
                        events.append(
                            {
                                "type": "damage",
                                "unit_id": int(uid),
                                "loss": hp - current["units"][uid],
                            }
                        )
                for cid in set(prior["cities"]) - set(current["cities"]):
                    events.append({"type": "city_lost", "city_id": cid})
                for pid in set(current["met"]) - set(prior["met"]):
                    events.append({"type": "first_contact", "player_id": pid})
            current["alerts"] = events
            state.revision = old["revision"] if old else 0
            # A missing ticket means the Lua cache was evicted. Reconcile the
            # visible set against disk instead of marking the entire map dirty.
            if (
                state.records["map"]["incremental"]
                and old
                and old["session"] == session
            ):
                changes = {i: encode(t) for i, t in state.changed.items()}
                changes.update(dict.fromkeys(state.hidden))
            else:
                prior_tiles = dict(
                    self.db.execute(
                        "SELECT idx,data FROM tiles WHERE scope=? AND data IS NOT NULL",
                        (state.scope,),
                    )
                )
                changes = {
                    i: val
                    for i, t in state.tiles.items()
                    if prior_tiles.get(i) != (val := encode(t))
                }
                changes.update(dict.fromkeys(prior_tiles.keys() - state.tiles.keys()))
            if changes:
                state.revision += 1
                self.db.executemany(
                    "INSERT OR REPLACE INTO tiles VALUES (?,?,?,?)",
                    (
                        (state.scope, i, state.revision, data)
                        for i, data in changes.items()
                    ),
                )
            if (
                not old
                or old["fingerprint"] != state.fingerprint
                or old["session"] != session
                or changes
            ):
                self.db.execute(
                    "UPDATE campaigns SET session=?,turn=?,fingerprint=?,revision=?,summary=? WHERE scope=?",
                    (
                        session,
                        state.turn,
                        state.fingerprint,
                        state.revision,
                        encode(current),
                        state.scope,
                    ),
                )
            state.snapshot_id = _handle(state, old["version"] if old else 0)
        return events

    def map_view(self, state: State, mode: str, since: str | None) -> dict:
        view = {
            "cursor": f"{state.scope}.{state.revision}",
            "visible_count": len(state.tiles),
        }
        if mode == "summary":
            view["repairs"] = [
                [t["x"], t["y"], t["improvement"]]
                for t in state.tiles.values()
                if t["pillaged"] and t["owner"] == state.game["player"]
            ]
            return view
        revision = 0
        if mode == "delta" and since:
            scope, sep, rev = since.partition(".")
            if (
                sep
                and scope == state.scope
                and rev.isdecimal()
                and len(rev) < 16
                and int(rev) <= state.revision
            ):
                revision = int(rev)
        if not revision:
            view.update(full=True, tiles=list(state.tiles.values()), hidden=[])
        else:
            changed = [
                r[0]
                for r in self.db.execute(
                    "SELECT idx FROM tiles WHERE scope=? AND revision>? ORDER BY idx",
                    (state.scope, revision),
                )
            ]
            view.update(
                full=False,
                tiles=[state.tiles[i] for i in changed if i in state.tiles],
                hidden=[i for i in changed if i not in state.tiles],
            )
        return view

    def memory(self, scope: str) -> dict:
        return dict(
            self.db.execute(
                "SELECT key,value FROM strategy WHERE scope=? ORDER BY key", (scope,)
            )
        )

    def tasks(self, scope: str) -> list[Task]:
        return [
            Task.model_validate_json(r[0])
            for r in self.db.execute(
                "SELECT data FROM tasks WHERE scope=? ORDER BY position", (scope,)
            )
        ]

    def pending(self, scope: str) -> dict | None:
        row = self._one(
            "SELECT request,turn,detail FROM journal WHERE scope=? AND status='pending'",
            scope,
        )
        if row:
            detail = json.loads(row[2])
            if isinstance(detail, list):  # old journal entries before prefix tracking
                detail = {"unconfirmed": detail, "verified": []}
            return {
                "request_id": row[0],
                "turn": row[1],
                **detail,
            }
        return None

    def result(self, scope: str, request: str, signature: str) -> dict | None:
        row = self._one(
            "SELECT signature,status,detail FROM journal WHERE scope=? AND request=?",
            scope,
            request,
        )
        if not row:
            return None
        if signature != row["signature"]:
            raise ValueError("request id reused with different arguments")
        if row["status"] != "done":
            raise ValueError(
                "request unresolved or closed, inspect snapshot before replanning"
            )
        return {**json.loads(row["detail"]), "replayed": True}

    def begin(self, state: State, request: str, signature: str, ack: str | None = None):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self._one("SELECT * FROM campaigns WHERE scope=?", state.scope)
            if (
                row["fingerprint"] != state.fingerprint
                or row["session"] != state.session
                or _handle(state, row["version"]) != state.snapshot_id
            ):
                raise ValueError("snapshot changed")
            pending = self.pending(state.scope)
            if ack:
                if not pending or pending["request_id"] != ack:
                    raise ValueError("unknown recovery request")
                self.db.execute(
                    "UPDATE journal SET status='acknowledged' WHERE scope=? AND request=?",
                    (state.scope, ack),
                )
            elif pending:
                raise ValueError(
                    "unconfirmed order, inspect pending before acknowledging"
                )
            self.db.execute(
                "INSERT INTO journal VALUES (?,?,?,?,'pending','[]')",
                (state.scope, request, signature, state.turn),
            )

    def mark(
        self,
        state: State,
        request: str,
        detail: list[dict],
        verified: list[dict] | None = None,
    ):
        # Commit the intent before sending even the first byte.
        with self.db:
            row = self.db.execute(
                "UPDATE journal SET detail=?,turn=? WHERE scope=? AND request=? AND status='pending'",
                (
                    encode({"unconfirmed": detail, "verified": verified or []}),
                    state.turn,
                    state.scope,
                    request,
                ),
            )
            if row.rowcount != 1:
                raise ValueError("lost journal reservation")
            # Invalidate the pre-send handle even if a disconnect leaves the
            # exact same visible state. Recovery requires a new observation.
            version = self._one(
                "UPDATE campaigns SET version=version+1 WHERE scope=? RETURNING version",
                state.scope,
            )[0]
            state.snapshot_id = _handle(state, version)

    def _save(self, state: State, queue: list[Task], plan: Plan | None = None):
        if plan:
            # A successfully verified plan based on a fresh handle acknowledges
            # its starting events. Persistent risks are recomputed independently.
            self.db.execute(
                "UPDATE campaigns SET summary=? WHERE scope=?",
                (encode(_summary(state)), state.scope),
            )
            for key, value in plan.memory.items():
                if value is None:
                    self.db.execute(
                        "DELETE FROM strategy WHERE scope=? AND key=?",
                        (state.scope, key),
                    )
                else:
                    self.db.execute(
                        "INSERT OR REPLACE INTO strategy VALUES(?,?,?,?)",
                        (state.scope, key, value, state.turn),
                    )
        self.db.execute("DELETE FROM tasks WHERE scope=?", (state.scope,))
        self.db.executemany(
            "INSERT INTO tasks VALUES(?,?,?)",
            (
                (state.scope, i, t.model_dump_json(exclude_none=True))
                for i, t in enumerate(queue)
            ),
        )
        version = self._one(
            "UPDATE campaigns SET version=version+1 WHERE scope=? RETURNING version",
            state.scope,
        )[0]
        state.snapshot_id = _handle(state, version)

    def checkpoint(
        self, state: State, request: str, queue: list[Task], verified: list[dict]
    ):
        with self.db:
            self._save(state, queue)
            updated = self.db.execute(
                "UPDATE journal SET detail=?,turn=? WHERE scope=? AND request=? AND status='pending'",
                (
                    encode({"unconfirmed": [], "verified": verified}),
                    state.turn,
                    state.scope,
                    request,
                ),
            )
            if updated.rowcount != 1:
                raise ValueError("missing journal checkpoint")

    def finish(
        self,
        state: State,
        request: str,
        result: dict,
        queue: list[Task] | None = None,
        plan: Plan | None = None,
    ):
        with self.db:
            if queue is not None:
                self._save(state, queue, plan)
            result.update(snapshot_id=state.snapshot_id, turn=state.turn)
            cursor = self.db.execute(
                "UPDATE journal SET detail=?,status='done' WHERE scope=? AND request=? AND status='pending'",
                (encode(result), state.scope, request),
            )
            if cursor.rowcount != 1:
                raise ValueError("missing journal entry")

    def sample(self, trace: str, tool: str, state: State | None, data: dict):
        with self.db:
            self.db.execute(
                "INSERT INTO samples(created,trace,scope,turn,tool,data) VALUES(?,?,?,?,?,?)",
                (
                    time.time(),
                    trace,
                    state.scope if state else None,
                    state.turn if state else None,
                    tool,
                    encode(data),
                ),
            )
            self.db.execute(
                "DELETE FROM samples WHERE id <= (SELECT max(id)-10000 FROM samples)"
            )

    def metrics(self, limit: int) -> list[dict]:
        return [
            {"trace": r[0], "tool": r[1], "turn": r[2], **json.loads(r[3])}
            for r in self.db.execute(
                "SELECT trace,tool,turn,data FROM samples ORDER BY id DESC LIMIT ?",
                (limit,),
            )
        ]
