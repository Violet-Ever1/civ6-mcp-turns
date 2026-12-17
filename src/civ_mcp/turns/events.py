"""Conservative, explicit breakpoints. Never clear a notification to make progress."""

from .state import State

_ROUTINE = {
    "ENDTURN_BLOCKING_UNITS",
    "ENDTURN_BLOCKING_UNIT_NEEDS_ORDERS",
    "ENDTURN_BLOCKING_PRODUCTION",
    "ENDTURN_BLOCKING_RESEARCH",
    "ENDTURN_BLOCKING_CIVIC",
}

_IMPORTANT = (
    "DECLARATION_OF_WAR",
    "WAR_DECLARED",
    "BARBARIANS_SIGHTED",
    "CITY_UNDER_ATTACK",
    "UNIT_PROMOTION_AVAILABLE",
    "CHOOSE_PANTHEON",
    "CHOOSE_RELIGION",
    "CLAIM_GREAT_PERSON",
    "GOVERNOR_APPOINTMENT",
    "GOVERNOR_PROMOTION",
    "COMMEMORATION_AVAILABLE",
    "DIPLOMACY_SESSION",
    "FILL_CIVIC_SLOT",
    "CITY_LOST",
    "CITY_CAPTURED",
    "VICTORY_IMMINENT",
    "RELIGIOUS_VICTORY",
    "WONDER_FAILED",
    "SPY_ESCAPE",
    "SPY_ENEMY_SABOTAGED_PRODUCTION",
)


def critical(s: State) -> list[dict]:
    r = s.records
    if s.game["outcome"]:
        return [{"type": "game_over", "outcome": s.game["outcome"]}]
    if s.game["multiplayer"]:
        return [{"type": "multiplayer_unsupported"}]
    events = []
    if r["status"]["diplomacy"] or any(d["session"] for d in r["diplo"]):
        events.append({"type": "diplomacy"})
    if r["status"]["congress"]:
        events.append({"type": "world_congress"})
    if not s.game["active"]:
        events.append({"type": "inactive_turn"})
    wars = [d["id"] for d in r["diplo"] if d["war"]]
    if wars:
        events.append({"type": "war", "players": wars})
    if s.threats:
        events.append({"type": "hostile_units", "count": len(s.threats)})
    for tile in s.tiles.values():
        if tile["improvement"] == "IMPROVEMENT_BARBARIAN_CAMP":
            events.append({"type": "barbarian_camp", "x": tile["x"], "y": tile["y"]})
    for city in r["city"]:
        if city["building"] == "UNKNOWN" or (city["queue"] and not city["building"]):
            events.append({"type": "invalid_production", "city_id": city["id"]})
        if (
            city["damage"]
            or (city.get("wall_damage", 0) > 0 and s.threats)
            or city["food_surplus"] < 0
            or city["pillaged"]
            or (
                city["loyalty_delta"] < 0
                and city["loyalty"] + 5 * city["loyalty_delta"] < 30
            )
        ):
            events.append({"type": "city_at_risk", "city_id": city["id"]})
    economy = r["economy"]
    if (
        economy["gold_per_turn"] < 0
        and economy["gold"] + economy["gold_per_turn"] * 3 <= 0
    ):
        events.append({"type": "deficit"})
    if economy["governor_titles"] > 0:
        events.append({"type": "governor"})
    for blocker in s.blockers:
        if blocker not in _ROUTINE:
            events.append({"type": "blocker", "reason": blocker})
    for n in r["notice"]:
        if (
            not n["blocking"]
            and n["turn"] >= s.turn - 1
            and any(k in n["type"] for k in _IMPORTANT)
        ):
            events.append({"type": "notification", "reason": n["type"]})
    return events
