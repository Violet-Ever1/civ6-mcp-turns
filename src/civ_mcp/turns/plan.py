"""Closed command vocabulary, stable dependency ordering, and local scheduling."""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .state import State

Key = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
Identifier = Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_]{1,119}$")]
Entity = Annotated[int, Field(ge=0, le=2**31 - 1)]
Coord = Annotated[int, Field(ge=0, le=4095)]
Turn = Annotated[int, Field(ge=0, le=100000)]
Action = Literal[
    "move",
    "repair",
    "improve",
    "skip",
    "fortify",
    "heal",
    "alert",
    "sleep",
    "production",
    "research",
    "civic",
]


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: Key
    action: Action
    depends_on: list[Key] = Field(default_factory=list, max_length=64)
    unit_id: Entity | None = None
    city_id: Entity | None = None
    item: Identifier | None = None
    x: Coord | None = None
    y: Coord | None = None
    replace: bool = False

    @property
    def actor(self) -> str:
        if self.unit_id is not None:
            return f"unit:{self.unit_id}"
        if self.city_id is not None:
            return f"city:{self.city_id}"
        return self.action

    @model_validator(mode="after")
    def valid(self) -> Self:
        if self.id in self.depends_on or len(set(self.depends_on)) != len(
            self.depends_on
        ):
            raise ValueError("self or duplicate dependency")
        if (self.x is None) != (self.y is None):
            raise ValueError("supply both x and y")
        if (self.city_id is not None) != (self.action == "production"):
            raise ValueError("city_id belongs to production")
        if (self.unit_id is not None) != (
            self.action not in ("production", "research", "civic")
        ):
            raise ValueError("unit orders need the full unit_id")
        if self.replace and self.unit_id is not None:
            raise ValueError("replace is only for production or research")
        prefixes = {
            "production": ("UNIT_", "BUILDING_", "DISTRICT_", "PROJECT_"),
            "research": ("TECH_",),
            "civic": ("CIVIC_",),
            "improve": ("IMPROVEMENT_",),
        }
        if self.action in prefixes:
            if not self.item or not self.item.startswith(prefixes[self.action]):
                raise ValueError(f"invalid item for {self.action}")
        elif self.item is not None:
            raise ValueError("unexpected item")
        if self.action == "move" or (self.item or "").startswith("DISTRICT_"):
            if self.x is None:
                raise ValueError("target required")
        elif self.x is not None and self.action not in (
            "production",
            "repair",
            "improve",
        ):
            raise ValueError("unexpected target")
        return self


class Task(Command):
    """One FIFO slot per actor. Moves continue until arrival or invalidation."""

    start_turn: Turn | None = None
    deadline: Turn | None = None
    repeat_until: Turn | None = None
    guard_x: Coord | None = None
    guard_y: Coord | None = None

    @model_validator(mode="after")
    def schedule(self) -> Self:
        if self.replace:
            raise ValueError("queued work never replaces an active choice")
        if (self.guard_x is None) != (self.guard_y is None) or (
            self.guard_x is not None and self.action != "skip"
        ):
            raise ValueError("a guard must pin both coordinates on a skip task")
        if self.repeat_until is not None and self.action != "skip":
            raise ValueError("only an explicitly scheduled hold (skip) may repeat")
        if self.start_turn is not None and any(
            t is not None and t < self.start_turn
            for t in (self.deadline, self.repeat_until)
        ):
            raise ValueError("schedule ends before it starts")
        if (
            self.repeat_until is not None
            and self.deadline is not None
            and self.repeat_until > self.deadline
        ):
            raise ValueError("repeat exceeds deadline")
        if self.action in ("repair", "improve") and self.x is None:
            raise ValueError("queued builder work must pin its tile")
        return self


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    plan_id: Key
    commands: list[Command] = Field(default_factory=list, max_length=64)
    tasks: list[Task] = Field(default_factory=list, max_length=128)
    cancel: list[Key] = Field(default_factory=list, max_length=128)
    memory: dict[Key, Annotated[str, Field(max_length=2000)] | None] = Field(
        default_factory=dict, max_length=32
    )
    acknowledge: Key | None = None

    @model_validator(mode="after")
    def valid(self) -> Self:
        if not (
            self.commands
            or self.tasks
            or self.memory
            or self.cancel
            or self.acknowledge
        ):
            raise ValueError("empty plan")
        if len(set(self.cancel)) != len(self.cancel):
            raise ValueError("duplicate cancellation")
        waves(self.commands)
        return self


def waves(commands: list[Command]) -> list[list[Command]]:
    """Layer a DAG. Simultaneous orders may not share an actor or destination."""
    by_id = {c.id: c for c in commands}
    if len(by_id) != len(commands):
        raise ValueError("duplicate command id")
    if any(set(c.depends_on) - by_id.keys() for c in commands):
        raise ValueError("unknown dependency")
    layers = []
    remaining = by_id.copy()
    predecessors = {}
    previous = {}
    while remaining:
        wave = [
            c for c in remaining.values() if not remaining.keys() & set(c.depends_on)
        ]
        if not wave:
            raise ValueError("cyclic dependencies")
        if len({c.actor for c in wave}) != len(wave):
            raise ValueError("commands sharing an actor need explicit dependencies")
        targets = [(c.x, c.y) for c in wave if c.action == "move"]
        if len(targets) != len(set(targets)):
            raise ValueError("conflicting destinations")
        for c in wave:
            ancestors = set(c.depends_on)
            for parent in c.depends_on:
                ancestors.update(predecessors[parent])
            if c.actor in previous and previous[c.actor] not in ancestors:
                raise ValueError("independent orders cannot share an actor")
            previous[c.actor] = c.id
            predecessors[c.id] = ancestors
            del remaining[c.id]
        layers.append(wave)
    return layers


def queue_after(plan: Plan, pending: list[Task], turn: int) -> list[Task]:
    if set(plan.cancel) - {t.id for t in pending}:
        raise ValueError("unknown task to cancel")
    queue = [t for t in pending if t.id not in plan.cancel]
    for t in plan.tasks:
        if (t.deadline is not None and t.deadline < turn) or (
            t.repeat_until is not None and t.repeat_until < turn
        ):
            raise ValueError("expired task")
    queue.extend(plan.tasks)
    if len(queue) > 128:
        raise ValueError("too many pending tasks")
    seen = set()
    for task in queue:
        if task.id in seen or set(task.depends_on) - seen:
            raise ValueError(
                "tasks must have unique IDs and depend only on earlier pending tasks"
            )
        seen.add(task.id)
    return queue


def complete_tasks(queue: list[Task], done: set[str]) -> list[Task]:
    return [
        t.model_copy(update={"depends_on": [k for k in t.depends_on if k not in done]})
        for t in queue
        if t.id not in done
    ]


def decide(state: State, tasks: list[Task]) -> tuple[list[Task], list[dict]]:
    """Choose one legal front-of-queue order per actor, or return decision points."""
    units = {u["id"]: u for u in state.records["unit"]}
    cities = {c["id"]: c for c in state.records["city"]}
    research = state.records["research"]
    waiting = {f"unit:{u['id']}" for u in units.values() if u["ready"]}
    waiting.update(f"city:{c['id']}" for c in cities.values() if not c["building"])
    if not research["tech"]:
        waiting.add("research")
    if not research["civic"]:
        waiting.add("civic")
    picked, heads, events = [], {}, []
    for t in tasks:
        if (t.deadline is not None and state.turn > t.deadline) or (
            t.repeat_until is not None and state.turn > t.repeat_until
        ):
            events.append({"type": "plan_invalid", "task": t.id, "reason": "expired"})
        elif (t.unit_id is not None and t.unit_id not in units) or (
            t.city_id is not None and t.city_id not in cities
        ):
            events.append(
                {"type": "plan_invalid", "task": t.id, "reason": "missing_actor"}
            )
        if t.actor in heads:
            continue
        heads[t.actor] = t
        if t.depends_on or (t.start_turn or 0) > state.turn:
            continue
        if t.guard_x is not None and t.unit_id in units:
            unit = units[t.unit_id]
            if (unit["x"], unit["y"]) != (t.guard_x, t.guard_y):
                events.append(
                    {"type": "plan_invalid", "task": t.id, "reason": "guard_displaced"}
                )
                continue
        if t.actor in waiting:
            picked.append(t)
            waiting.remove(t.actor)
    # A dependency can unblock another actor within this turn. Do not act on
    # unrelated choices if an uncovered strategic decision is already known.
    # queue_after requires every dependency to precede its dependent.
    # Only a ready FIFO head can supply the next link in such a chain.
    # A repeating order remains outstanding until its final turn. The next
    # call rechecks actual completions (including partial movement).
    selected = {t.id for t in picked}
    completable = set()
    covered = set()
    for actor, head in heads.items():
        if actor in waiting:
            if (
                not head.depends_on
                or (head.start_turn or 0) > state.turn
                or not completable.issuperset(head.depends_on)
            ):
                continue
            covered.add(actor)
        elif head.id not in selected:
            continue
        if head.repeat_until is None or head.repeat_until == state.turn:
            completable.add(head.id)
    for actor in sorted(waiting - covered):
        kind = (
            "production_choice"
            if actor.startswith("city:")
            else "unit_orders"
            if actor.startswith("unit:")
            else "research_choice"
        )
        events.append({"type": kind, "actor": actor})
    if picked:
        # Later technologies and items might unlock. Validate only tasks
        # that the scheduler could execute right now.
        from .orders import validate

        if reason := validate(state, picked):
            events.append({"type": "plan_invalid", "reason": reason})
    return picked, events
