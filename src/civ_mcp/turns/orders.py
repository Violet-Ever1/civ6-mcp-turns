"""Only validated typed orders can reach the InGame command builder."""

from __future__ import annotations

from civ_mcp.lua._helpers import lua_str

from .plan import Command, Task
from .state import State, script


def guarded(state: State, code: str) -> str:
    return (
        f"local expectedTurn={state.turn} local expectedPlayer={state.game['player']} "
        f"local expectedSession={lua_str(state.session)}\n" + script("common") + code
    )


def end_code(state: State) -> str:
    # The UI keeps a small read-only closure until the next end request or
    # reload. Pass the *current* frame's emitter, never an old request token.
    install = (
        "_CivMcpFast.poll = function(emit, withOrigin)\n"
        "if withOrigin then local forward = emit\n"
        f'emit = function(line) forward("{state.turn}|" .. line) end end\n'
        + guarded(state, script("poll"))
        + "end\n"
    )
    return guarded(state, script("end").replace("-- @poll", install))


def poll_code(state: State, *, resume: bool = False) -> str:
    # The saved closure knows which turn the single acknowledged end belongs
    # to, even if an intervening dialog already displays the next turn.
    args = "emit,true" if resume else "emit"
    return (
        f"if _CivMcpFast and _CivMcpFast.session == {lua_str(state.session)} "
        f"and _CivMcpFast.poll then _CivMcpFast.poll({args}) "
        "else emit('stop|stale_game') end"
    )


def validate(state: State, wave: list[Command]) -> str | None:
    for c in wave:
        if c.x is not None and not state.at(c.x, c.y):
            return f"{c.id}:not_visible"
        if c.unit_id is not None:
            u = next((u for u in state.records["unit"] if u["id"] == c.unit_id), None)
            if not u or not u["ready"] or u["moves"] <= 0:
                return f"{c.id}:unit_unavailable"
            if c.action == "move" and (u["x"], u["y"]) == (c.x, c.y):
                return f"{c.id}:already_there"
            if (
                c.action in ("repair", "improve")
                and c.x is not None
                and (u["x"], u["y"]) != (c.x, c.y)
            ):
                return f"{c.id}:builder_off_target"
        if c.city_id is not None:
            city = next(
                (v for v in state.records["city"] if v["id"] == c.city_id), None
            )
            if not city or (city["queue"] and not c.replace):
                return f"{c.id}:city_unavailable"
        if c.action in ("research", "civic"):
            category = "tech" if c.action == "research" else "civic"
            if (state.records["research"][category] and not c.replace) or not any(
                t["type"] == c.item for t in state.records[category]
            ):
                return f"{c.id}:invalid_research"
    return None


def _literal(value: str | int | bool) -> str:
    if type(value) is int:
        return str(value)
    if type(value) is bool:
        return "true" if value else "false"
    return lua_str(value)


def order_code(state: State, wave: list[Command]) -> str:
    rows = []
    for c in wave:
        fields = c.model_dump(
            exclude_none=True,
            include={"id", "action", "unit_id", "city_id", "item", "x", "y", "replace"},
        )
        fields["scheduled"] = isinstance(c, Task)
        if c.unit_id is not None:
            unit = next(u for u in state.records["unit"] if u["id"] == c.unit_id)
            fields.update(fromX=unit["x"], fromY=unit["y"])
        rows.append(
            "{" + ",".join(f"{k}={_literal(v)}" for k, v in fields.items()) + "}"
        )
    return guarded(
        state, "local commands={" + ",".join(rows) + "}\n" + script("orders")
    )


def receipts(wave: list[Command], lines: list[str]) -> dict[str, tuple[int, int]] | str:
    if len(lines) == 1 and lines[0].startswith("reject|"):
        return lines[0].removeprefix("reject|")
    if len(lines) != len(wave):
        raise ValueError("missing order receipts")
    destinations = {}
    for c, line in zip(wave, lines, strict=True):
        status, identifier, x, y = line.split("|")
        if status != "sent" or identifier != c.id:
            raise ValueError("mismatched receipt")
        if c.action == "move":
            target = int(x), int(y)
            if not isinstance(c, Task) and target != (c.x, c.y):
                raise ValueError("unexpected move target")
            destinations[c.id] = target
    return destinations


def verify(
    c: Command, before: State, after: State, destinations: dict[str, tuple[int, int]]
) -> bool:
    if (
        before.session != after.session
        or before.turn != after.turn
        or before.game_key != after.game_key
    ):
        return False
    if c.action == "production":
        return any(
            city["id"] == c.city_id and city["building"] == c.item and city["queue"] > 0
            for city in after.records["city"]
        )
    if c.action in ("research", "civic"):
        return (
            after.records["research"]["tech" if c.action == "research" else "civic"]
            == c.item
        )
    old = next(u for u in before.records["unit"] if u["id"] == c.unit_id)
    unit = next((u for u in after.records["unit"] if u["id"] == c.unit_id), None)
    if c.action in ("improve", "repair"):
        tile = after.at(old["x"], old["y"])
        previous = before.at(old["x"], old["y"])
        if not tile or not previous or tile["pillaged"]:
            return False
        if c.action == "improve":
            # A builder may be consumed on its last charge.
            return tile["improvement"] == c.item and previous["improvement"] != c.item
        return previous["pillaged"] and previous["improvement"] == tile["improvement"]
    if not unit:
        return False
    if c.action == "move":
        # A scheduled move may have a shorter endpoint than its final goal.
        # Accept only an actual change to a tile visible at both checks.
        target = destinations.get(c.id)
        return (
            target is not None
            and target == (unit["x"], unit["y"])
            and target != (old["x"], old["y"])
            and before.at(*target) is not None
            and after.at(*target) is not None
        )
    expected = {
        "skip": "ACTIVITY_HOLD",
        "heal": "ACTIVITY_HEAL",
        "fortify": "ACTIVITY_SLEEP",
        "alert": "ACTIVITY_SENTRY",
        "sleep": "ACTIVITY_SLEEP",
    }
    return not unit["ready"] and unit["activity"] == expected[c.action]
