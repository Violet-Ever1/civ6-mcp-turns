"""Parse the compact, versioned set of UI records. Reject incomplete frames."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

from civ_mcp.lua._helpers import lua_str

# A trailing ? is a boolean, # an integer and ~ a numeric yield.
_LAYOUT = {
    "game": "session civ leader seed player# turn# width# height# wrap_x? multiplayer? active? outcome score#",
    "economy": "gold~ gold_per_turn~ science~ culture~ faith~ favor~ governor_titles# envoys# trade_capacity#",
    "city": "id# name x# y# population# food~ production~ gold~ science~ culture~ faith~ housing~ amenities~ growth_turns# food_surplus~ loyalty~ loyalty_delta~ building turns# queue# damage# pillaged trade_routes#",
    "defense": "id# max_hp# wall_max_hp# wall_damage# defense#",
    "unit": "id# type x# y# moves~ max_moves~ hp# max_hp# charges# combat# ranged# range# formation ready? activity",
    "resource": "type class amount~ cap~ income~ demand~",
    "research": "tech tech_turns# civic civic_turns#",
    "tech": "type cost~ progress~ boosted?",
    "civic": "type cost~ progress~ boosted?",
    "diplo": "id# civ major? war? session? relation",
    "notice": "type blocking turn# message",
    "status": "can_end? first diplomacy? congress? sent?",
    "tile": "index# x# y# terrain feature resource improvement pillaged? owner# road# water? impassable? cost~ river? food~ production~ gold~",
    "contact": "owner# id# type x# y# hp# combat# ranged# bombard# hostile?",
    "hidden": "index#",
    "map": "ticket incremental? count#",
}
_SINGLE = {"game", "economy", "research", "status", "map"}


def _flag(value: str) -> bool:
    if value not in ("true", "false"):
        raise ValueError(f"Invalid UI boolean {value!r}")
    return value == "true"


_TYPES = {"?": _flag, "#": int, "~": float}
_FIELDS = {
    k: [(f.rstrip("?#~"), _TYPES.get(f[-1], str)) for f in v.split()]
    for k, v in _LAYOUT.items()
}


def encode(data) -> str:
    return json.dumps(
        data, separators=(",", ":"), ensure_ascii=False, sort_keys=True, allow_nan=False
    )


def digest(data) -> str:
    return hashlib.sha256(encode(data).encode()).hexdigest()[:32]


_PANELS = {
    "": ("cities", "units", "resources", "diplomacy", "tiles"),
    "research": ("available_techs", "available_civics"),
    "map": ("tiles",),
}


def _panels(snapshot: dict, *, unpack: bool) -> dict:
    # Only transpose uniform game rows. Never pack decisions, alerts, orders,
    # private notes or arbitrary user text, even if they look like tables.
    result = snapshot.copy()
    for parent, panels in _PANELS.items():
        target = result
        if parent:
            if not isinstance(snapshot.get(parent), dict):
                continue
            target = result[parent] = snapshot[parent].copy()
        for name in panels:
            values = target.get(name)
            if unpack:
                if isinstance(values, dict) and set(values) == {"columns", "rows"}:
                    keys = values["columns"]
                    if not keys or len(set(keys)) != len(keys):
                        raise ValueError("invalid table header")
                    target[name] = [
                        dict(zip(keys, row, strict=True)) for row in values["rows"]
                    ]
                continue
            if not isinstance(values, list) or len(values) < 2:
                continue
            first = values[0]
            if not isinstance(first, dict) or not first:
                continue
            if any(
                not isinstance(r, dict) or r.keys() != first.keys() for r in values[1:]
            ):
                continue
            target[name] = {
                "columns": list(first),
                "rows": [[row[k] for k in first] for row in values],
            }
    return result


def pack_panels(snapshot: dict) -> dict:
    """Remove repeated field names without removing or rounding any values."""
    return _panels(snapshot, unpack=False)


def unpack_panels(snapshot: dict) -> dict:
    """Restore a packed snapshot to its native list-of-objects representation."""
    return _panels(snapshot, unpack=True)


@cache
def script(name: str) -> str:
    return Path(__file__).with_name(name + ".lua").read_text(encoding="utf-8") + "\n"


def _reader_header():
    # Natural disaster reports temporarily reveal plots for the cinematic.
    return (
        script("common")
        + 'if cinematic() or showing("NaturalDisasterPopup") then emit("cinematic") return end\n'
    )


class Cinematic(Exception):
    """No map observations are permitted during temporary camera reveals."""


def snapshot_chunks(nonce: str, prior: str = "", *, split: bool = False) -> list[str]:
    header = (
        f"local nonce={lua_str(nonce)} local prior={lua_str(prior)}\n"
        + _reader_header()
    )
    source = script("snapshot")
    if split:  # Reference path for paired benchmarks only.
        return [
            header + part
            for part in re.split(r"(?m)^-- @section \w+\s*$", source)
            if part.strip()
        ]
    # Keep compiled readers inside this UI context only. Each call receives
    # a new emitter and resolves visibility and players again. No game
    # userdata or prior engine turn is captured by the closure.
    version = _reader_version()
    args = f"emit,{lua_str(nonce)},{lua_str(prior)}"
    if prior:
        return [
            (
                f"local f=_CivMcpFast if f and f.readerVersion=='{version}' and f.readSnapshot "
                f"then f.readSnapshot({args}) else emit('cache_miss') end"
            )
        ]
    return [
        "local function readSnapshot(emit,nonce,prior)\n"
        + _reader_header()
        + source
        + f"end\nreadSnapshot({args})\nif _CivMcpFast then _CivMcpFast.readSnapshot=readSnapshot "
        f"_CivMcpFast.readerVersion='{version}' end"
    ]


@cache
def _reader_version() -> str:
    return digest([_reader_header(), script("snapshot")])


@dataclass
class State:
    records: dict
    tiles: dict[int, dict]
    changed: dict[int, dict]
    hidden: set[int]
    game_key: str
    fingerprint: str
    scope: str = ""
    revision: int = 0
    snapshot_id: str = ""
    events: list[dict] = field(default_factory=list)
    consumed: set[int] = field(default_factory=set)

    @property
    def game(self):
        return self.records["game"]

    @property
    def turn(self):
        return self.game["turn"]

    @property
    def session(self):
        return self.game["session"]

    @property
    def ticket(self):
        return self.records["map"]["ticket"]

    @property
    def blockers(self) -> list[str]:
        found = {n["blocking"] for n in self.records["notice"]}
        found.add(self.records["status"]["first"])
        return sorted(found - {""})

    @property
    def threats(self) -> list[dict]:
        return [
            u
            for u in self.records["contact"]
            if u["hostile"] and max(u["combat"], u["ranged"], u["bombard"]) > 0
        ]

    def at(self, x, y):
        w = self.game["width"]
        if 0 <= x < w and 0 <= y < self.game["height"]:
            return self.tiles.get(y * w + x)
        return None

    def rebase(self, previous: State):
        """Compose any number of tentative map deltas without storing them."""
        self.changed = {
            i: t for i, t in self.tiles.items() if previous.tiles.get(i) != t
        }
        self.hidden = previous.tiles.keys() - self.tiles.keys()

    def render(self) -> dict:
        r = self.records
        return {
            "snapshot_id": self.snapshot_id,
            "state_hash": self.fingerprint,
            "turn": self.turn,
            "game": {
                k: v
                for k, v in self.game.items()
                if k not in ("session", "seed", "turn")
            },
            "cities": r["city"],
            "units": r["unit"],
            "resources": r["resource"],
            "economy": r["economy"],
            "research": {
                **r["research"],
                "available_techs": r["tech"],
                "available_civics": r["civic"],
            },
            "diplomacy": r["diplo"],
            "threats": self.threats,
            "contacts": r["contact"],
            "blockers": self.blockers,
            "notifications": r["notice"],
            "status": r["status"],
            "events": self.events,
        }


def parse(lines: list[str], nonce: str, previous: State | None = None) -> State:
    values = {k: [] for k in _LAYOUT if k not in _SINGLE}
    for line in lines:
        kind, *parts = line.split("|")
        fields = _FIELDS.get(kind)
        if not fields or len(parts) != len(fields):
            raise ValueError(f"Malformed {kind} row")
        row = {
            name: conv(value) for (name, conv), value in zip(fields, parts, strict=True)
        }
        if kind in _SINGLE:
            if kind in values:
                raise ValueError(f"Duplicate {kind}")
            values[kind] = row
        else:
            values[kind].append(row)
    if not _SINGLE.issubset(values) or values["map"]["ticket"] != nonce:
        raise ValueError("Incomplete or stale snapshot")
    g = values["game"]
    if not all(g[k] for k in ("civ", "leader", "seed", "session", "width", "height")):
        raise ValueError("Missing campaign identity")
    game_key = digest(
        [g[k] for k in ("seed", "civ", "leader", "player", "width", "height")]
    )
    tiles = {}
    if values["map"]["incremental"]:
        if (
            previous is None
            or previous.game_key != game_key
            or previous.session != g["session"]
            or previous.turn > g["turn"]
        ):
            raise ValueError("Unknown map base")
        tiles = previous.tiles.copy()
    changed = {row["index"]: row for row in values.pop("tile")}
    hidden = {r["index"] for r in values.pop("hidden")}
    for idx in hidden:
        if idx not in tiles or idx in changed:
            raise ValueError("Inconsistent visibility transition")
        del tiles[idx]
    for i, tile in changed.items():
        if not (
            0 <= tile["x"] < g["width"]
            and 0 <= tile["y"] < g["height"]
            and i == tile["x"] + tile["y"] * g["width"]
        ):
            raise ValueError("Invalid visible tile")
    tiles.update(changed)
    if len(tiles) != values["map"]["count"]:
        raise ValueError("Incomplete visible map")
    for key in ("city", "unit", "diplo"):
        if len({item["id"] for item in values[key]}) != len(values[key]):
            raise ValueError("Duplicate entity")
    # Join public city-center counters by ID. Older adapters omit the whole
    # panel, which is distinct from observing a city without a wall.
    defenses = values.pop("defense")
    if defenses:
        cities = {c["id"]: c for c in values["city"]}
        if len(defenses) != len(cities) or {d["id"] for d in defenses} != set(cities):
            raise ValueError("Incomplete city defenses")
        for d in defenses:
            city = cities[d["id"]]
            if (
                not 0 <= city["damage"] <= d["max_hp"]
                or d["max_hp"] <= 0
                or not 0 <= d["wall_damage"] <= d["wall_max_hp"]
                or d["defense"] < 0
            ):
                raise ValueError("Invalid city defenses")
            city.update(d)
    for item in values["contact"]:
        tile = tiles.get(item["y"] * g["width"] + item["x"])
        if not tile or tile["x"] != item["x"]:
            raise ValueError("Contact outside visible map")
    # This digest deliberately excludes the random request ticket, load token
    # and delta encoding. A new load still invalidates every snapshot handle.
    core = {k: v for k, v in values.items() if k not in ("map", "game")}
    core["game"] = {k: v for k, v in g.items() if k != "session"}
    core["tiles"] = tiles
    return State(values, tiles, changed, hidden, game_key, digest(core))


async def read_state(
    channel, previous: State | None = None, *, split: bool = False
) -> State:
    nonce = secrets.token_hex(12)
    rows = []
    for part in snapshot_chunks(
        nonce, previous.ticket if previous else "", split=split
    ):
        result = await channel.request(part)
        if result == ["cinematic"]:
            raise Cinematic(
                "Map unavailable during a cinematic. Wait for the report to close."
            )
        rows.extend(result)
    if rows == ["cache_miss"] and previous is not None and not split:
        # No orders are sent through this path. A reload evicts UI bytecode.
        return await read_state(channel)
    return parse(rows, nonce, previous)
