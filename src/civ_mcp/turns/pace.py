"""Persistent stop at a safe turn boundary. Never sends game or model commands.

One row per campaign turn. A local reviewer releases a hold with a description
of the change and its verification. A release is never a game action.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sqlite3
import statistics
import time
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS pace_turns (
  scope TEXT NOT NULL, turn INTEGER NOT NULL, session TEXT NOT NULL, trace TEXT NOT NULL,
  started REAL NOT NULL, automatic INTEGER NOT NULL, budget REAL NOT NULL,
  wall REAL, active REAL, reason TEXT, interrupted INTEGER DEFAULT 0,
  PRIMARY KEY(scope, turn)
);
CREATE TABLE IF NOT EXISTS pace_holds (
  token TEXT PRIMARY KEY, scope TEXT NOT NULL, turn INTEGER NOT NULL,
  started REAL NOT NULL, released REAL, change_note TEXT, verification TEXT,
  UNIQUE(scope, turn)
);
CREATE UNIQUE INDEX IF NOT EXISTS pace_open ON pace_holds(scope) WHERE released IS NULL;
"""


def _break_schema(db):
    """Support a stopped server's old ledger, including its first CLI suspension."""
    # Avoid executescript here. A failed suspension must roll back the schema
    # change as well as any partial insert.
    db.execute(
        "CREATE TABLE IF NOT EXISTS pace_breaks ("
        "scope TEXT NOT NULL, trace TEXT NOT NULL, fingerprint TEXT NOT NULL,"
        "started REAL NOT NULL, resumed REAL, PRIMARY KEY(scope,trace,started))"
    )
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS pace_stopped ON pace_breaks(scope) "
        "WHERE resumed IS NULL"
    )


def configured():
    raw = os.getenv("CIV_MCP_DELAY_LIMIT", "0").strip()
    if (
        not raw.isascii()
        or not raw.isdecimal()
        or len(raw) > 3
        or not 0 <= int(raw) <= 100
    ):
        raise ValueError("CIV_MCP_DELAY_LIMIT must be an integer in 0..100")
    limit = int(raw)
    if limit and not os.getenv("CIV_MCP_TURN_TRACE"):
        raise ValueError("CIV_MCP_DELAY_LIMIT requires CIV_MCP_TURN_TRACE")
    return limit


def incomplete_timing() -> dict:
    """A resumed turn has a wall duration but no trustworthy phase totals."""
    return {
        "interrupted": True,
        "partial": True,
        "recovered": True,
        "settlement_ms": None,
        "settlement_begin_ts": None,
        "server_ms": None,
        "firetuner_ms": None,
        "firetuner_calls": None,
        "lua_ms": None,
        "mcp_rtt_ms": None,
        "other_wait_ms": None,
        "tool_calls": None,
    }


class Pace:
    """Persist pauses across process restarts in the existing campaign DB."""

    def __init__(self, db: sqlite3.Connection, limit: int):
        self.db = db
        self.limit = limit
        db.executescript(_SCHEMA)
        _break_schema(db)

    def _one(self, query, *args):
        return self.db.execute(query, args).fetchone()

    def _held(self, scope):
        return self._one(
            "SELECT token,turn,started FROM pace_holds WHERE scope=? AND released IS NULL",
            scope,
        )

    def event(self, scope):
        hold = self._held(scope)
        if not hold:
            return None
        return {"type": "performance_pause", "ticket": hold[0], "after_turn": hold[1]}

    def _window(self, scope):
        return self._one(
            "SELECT coalesce(max(turn),-1) FROM pace_holds WHERE scope=? AND released IS NOT NULL",
            scope,
        )[0]

    def strikes(self, scope):
        return self._one(
            "SELECT count(*) FROM pace_turns WHERE scope=? AND turn>? AND reason IS NOT NULL",
            scope,
            self._window(scope),
        )[0]

    def recover_previous(self, scope, session, turn, ts):
        """Close a missed boundary only for the immediately following live turn."""
        prior = self._one(
            "SELECT trace,started FROM pace_turns WHERE scope=? AND session=? AND turn=? AND wall IS NULL",
            scope,
            session,
            turn - 1,
        )
        if prior is None:
            return None
        trace, started = prior
        if ts <= started:
            raise ValueError("invalid clock on restart")
        end = {
            "kind": "turn_end",
            "id": trace,
            "turn": turn - 1,
            "ts": ts,
            "wall_ms": round(1000 * (ts - started), 3),
            "replay": False,
            "terminal": False,
            **incomplete_timing(),
        }
        self.finish(scope, end)
        return end

    def begin(self, scope, session, begin):
        """Choose the limit *before* observing the duration. Resume only the same turn."""
        turn = begin["turn"]
        prior = self._one(
            "SELECT session,trace,started,budget,wall FROM pace_turns WHERE scope=? AND turn=?",
            scope,
            turn,
        )
        if prior:
            if prior[0] != session or prior[4] is not None:
                raise ValueError("pace timeline mismatch")
            if begin["ts"] < prior[2]:
                raise ValueError("invalid clock on restart")
            stopped = self._one(
                "SELECT started,fingerprint FROM pace_breaks WHERE scope=? AND trace=? AND resumed IS NULL",
                scope,
                prior[1],
            )
            if stopped:
                if begin["ts"] < stopped[0]:
                    raise ValueError("invalid break boundary")
                # The store must have observed the exact saved position. A
                # different live position gets no credit for time away.
                with self.db:
                    self.db.execute(
                        "UPDATE pace_breaks SET resumed=CASE WHEN EXISTS("
                        "SELECT 1 FROM campaigns WHERE scope=? AND session=? AND turn=? AND fingerprint=?"
                        ") THEN ? ELSE started END WHERE scope=? AND trace=? AND resumed IS NULL",
                        (
                            scope,
                            session,
                            turn,
                            stopped[1],
                            begin["ts"],
                            scope,
                            prior[1],
                        ),
                    )
            return prior[1], prior[2], prior[3]
        auto = begin["decisions"] == 0 and not begin["threats"]
        budget = 60000.0
        if auto:
            history = [
                r[0]
                for r in self.db.execute(
                    "SELECT active FROM pace_turns WHERE scope=? AND turn<? AND automatic=1 AND interrupted=0 AND active IS NOT NULL ORDER BY turn DESC LIMIT 20",
                    (scope, turn),
                )
            ]
            median = statistics.median(history) if history else 4000
            budget = min(budget, max(12000.0, 2.5 * median))
        with self.db:
            self.db.execute(
                "INSERT INTO pace_turns(scope,turn,session,trace,started,automatic,budget) VALUES(?,?,?,?,?,?,?)",
                (scope, turn, session, begin["id"], begin["ts"], int(auto), budget),
            )
        return begin["id"], begin["ts"], budget

    def finish(self, scope, end, *, continued=True):
        """Record duration exactly once, including diplomacy. Never credit a reload."""
        turn = end["turn"]
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            prior = self._one(
                "SELECT started,budget,wall,trace FROM pace_turns WHERE scope=? AND turn=?",
                scope,
                turn,
            )
            if not prior or prior[3] != end["id"]:
                raise ValueError("unpaired pace boundary")
            if prior[2] is not None:
                return
            start, budget = prior[:2]
            wall = end["wall_ms"]
            held = self._one(
                "SELECT coalesce(sum(max(0,min(coalesce(released,?),?)-max(started,?))),0) FROM pace_holds WHERE scope=? AND started<? AND coalesce(released,?)>?",
                end["ts"],
                end["ts"],
                start,
                scope,
                end["ts"],
                end["ts"],
                start,
            )[0]
            maintenance = min(wall, max(0, round(held * 1000, 3)))
            # An unpaired stop (e.g. play continued in another client) cannot
            # remove time. Require the exact turn to have been observed again.
            self.db.execute(
                "UPDATE pace_breaks SET resumed=started WHERE scope=? AND trace=? AND resumed IS NULL",
                (scope, end["id"]),
            )
            off = self._one(
                "SELECT coalesce(sum(max(0,min(resumed,?)-max(started,?))),0) "
                "FROM pace_breaks WHERE scope=? AND trace=? AND resumed IS NOT NULL",
                end["ts"],
                start,
                scope,
                end["id"],
            )[0]
            away = min(max(0, wall - maintenance), max(0, round(off * 1000, 3)))
            active = round(wall - maintenance - away, 3)
            reason = None
            if continued:
                if active >= 60000:
                    reason = "minute"
                elif active >= 12000 and active > budget:
                    reason = "slow_automatic"
            end.update(
                maintenance_ms=maintenance,
                user_pause_ms=away,
                active_ms=active,
                delay_budget_ms=budget,
                severe=bool(reason),
            )
            if maintenance or away:
                end["interrupted"] = True
            self.db.execute(
                "UPDATE pace_turns SET wall=?,active=?,reason=?,interrupted=? WHERE scope=? AND turn=?",
                (wall, active, reason, int(end["interrupted"]), scope, turn),
            )
            n = self.strikes(scope)
            end["severe_count"] = n
            if n >= self.limit and not end.get("terminal") and not self._held(scope):
                self.db.execute(
                    "INSERT INTO pace_holds(token,scope,turn,started) VALUES(?,?,?,?)",
                    (secrets.token_hex(12), scope, turn, end["ts"]),
                )


def suspend(db, trace):
    """Mark an explicit stop after saving and disconnecting. Never backdate."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        _break_schema(db)
        now = time.time()
        changes = db.execute(
            "INSERT INTO pace_breaks(scope,trace,fingerprint,started) "
            "SELECT p.scope,p.trace,c.fingerprint,? FROM pace_turns p JOIN campaigns c "
            "ON p.scope=c.scope AND p.turn=c.turn AND p.session=c.session "
            "WHERE p.trace=? AND p.started<=? AND p.wall IS NULL "
            "AND NOT EXISTS(SELECT 1 FROM journal WHERE scope=p.scope AND status='pending') "
            "AND NOT EXISTS(SELECT 1 FROM pace_holds WHERE scope=p.scope AND released IS NULL) "
            "AND NOT EXISTS(SELECT 1 FROM pace_breaks WHERE scope=p.scope AND resumed IS NULL)",
            (now, trace, now),
        ).rowcount
        if changes != 1:
            raise ValueError(
                "expected one open, unpaused turn with no pending requests"
            )


def resolve(db, ticket, change, verification):
    """Record the reviewer's evidence. This is an audit log, not a test runner."""
    if not all(
        isinstance(s, str) and 1 <= len(s.strip()) <= 2000
        for s in (ticket, change, verification)
    ):
        raise ValueError("provide a ticket, change and verification")
    with db:
        now = time.time()
        n = db.execute(
            "UPDATE pace_holds SET released=?,change_note=?,verification=? WHERE token=? AND released IS NULL AND started<=?",
            (now, change.strip(), verification.strip(), ticket, now),
        ).rowcount
        if n != 1:
            raise ValueError("no matching open pause")


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--db", type=Path, required=True)
    action = cli.add_mutually_exclusive_group()
    action.add_argument("--resolve")
    action.add_argument(
        "--suspend", metavar="TRACE", help="Mark a saved turn after the server stops"
    )
    cli.add_argument("--change")
    cli.add_argument("--verification")
    args = cli.parse_args()
    if not args.db.is_file():
        cli.error("specify an existing campaign database")
    db = sqlite3.connect(args.db.resolve().as_uri() + "?mode=rw", uri=True)
    try:
        if args.resolve is not None:
            resolve(db, args.resolve, args.change, args.verification)
        elif args.change is not None or args.verification is not None:
            cli.error("supply --resolve with the review details")
        elif args.suspend is not None:
            suspend(db, args.suspend)
            print(json.dumps({"suspended": True}))
            return
        db.row_factory = sqlite3.Row
        for hold in db.execute(
            "SELECT token,scope,turn,started FROM pace_holds WHERE released IS NULL"
        ):
            previous = db.execute(
                "SELECT coalesce(max(turn),-1) FROM pace_holds WHERE scope=? AND released IS NOT NULL",
                (hold["scope"],),
            ).fetchone()[0]
            slow = db.execute(
                "SELECT turn,wall,active,budget,reason FROM pace_turns WHERE scope=? AND turn>? AND turn<=? AND reason IS NOT NULL ORDER BY turn",
                (hold["scope"], previous, hold["turn"]),
            )
            print(
                json.dumps(
                    {
                        "ticket": hold["token"],
                        "after_turn": hold["turn"],
                        "started": hold["started"],
                        "severe": [dict(r) for r in slow],
                    }
                )
            )
    except (sqlite3.Error, ValueError) as exc:
        cli.error(str(exc))
    finally:
        db.close()


if __name__ == "__main__":
    main()
