"""
Domain model for legacy ServiceNow workflows (wf_* tables).

These classes hold the *linked* workflow: sys_id references from the XML
are resolved into real object references by a builder (not included here).

Design notes
------------
- eq=False on every dataclass: objects compare/hash by identity, which is what
  you want for graph nodes. Use sys_id when you need a stable key.
- Back-references (e.g. Condition.activity) use repr=False so printing an
  object does not recurse forever through the graph.
- Models stay "pure": no XML parsing and no TypeScript generation here.
  Parsing lives in the loader/builder, generation lives in converters/emitters.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterator, Optional


# --------------------------------------------------------------------------- #
# Variable  (sys_variable_value)
# --------------------------------------------------------------------------- #
@dataclass(eq=False)
class Variable:
    """A configured input on an activity (sys_variable_value row)."""

    sys_id: str
    name: str                              # variable element name, e.g. "approver"
    value: Optional[str] = None            # raw stored value (sys_id, script, text...)
    display_value: Optional[str] = None    # human-readable value, if exported
    var_type: Optional[str] = None         # e.g. "reference", "script", "string"

    def __str__(self) -> str:
        return f"{self.name}={self.display_value or self.value!r}"


# --------------------------------------------------------------------------- #
# Condition  (wf_condition) - an output "port" of an activity
# --------------------------------------------------------------------------- #
@dataclass(eq=False)
class Condition:
    """An exit condition of an activity, e.g. 'Approved', 'Rejected', 'Yes', 'Always'."""

    sys_id: str
    name: str
    condition: Optional[str] = None        # expression/script evaluated by the engine
    order: int = 100
    is_else: bool = False                  # wf_condition.else_flag
    activity: Optional[Activity] = field(default=None, repr=False)
    transitions: list[Transition] = field(default_factory=list, repr=False)

    @property
    def targets(self) -> list[Activity]:
        """Activities reached when this condition fires."""
        return [t.to_activity for t in self.transitions]


# --------------------------------------------------------------------------- #
# Transition  (wf_transition) - a directed edge
# --------------------------------------------------------------------------- #
@dataclass(eq=False)
class Transition:
    """Directed edge: from_activity --[condition]--> to_activity."""

    sys_id: str
    from_activity: Activity = field(repr=False)
    to_activity: Activity = field(repr=False)
    condition: Optional[Condition] = field(default=None, repr=False)

    @property
    def label(self) -> str:
        return self.condition.name if self.condition else ""

    def __str__(self) -> str:
        return f"{self.from_activity.name} --[{self.label}]--> {self.to_activity.name}"


# --------------------------------------------------------------------------- #
# Activity  (wf_activity) - a node
# --------------------------------------------------------------------------- #
@dataclass(eq=False)
class Activity:
    """A node in the workflow graph."""

    sys_id: str
    name: str
    definition: str                        # activity_definition display name, e.g. "Approval - User"
    definition_sys_id: Optional[str] = None
    stage: Optional[str] = None            # wf_stage display name, if any
    x: int = 0
    y: int = 0
    variables: dict[str, Variable] = field(default_factory=dict)
    conditions: list[Condition] = field(default_factory=list, repr=False)
    incoming: list[Transition] = field(default_factory=list, repr=False)

    # ---- building helpers -------------------------------------------------- #
    def add_variable(self, var: Variable) -> None:
        self.variables[var.name] = var

    def add_condition(self, cond: Condition) -> None:
        cond.activity = self
        self.conditions.append(cond)
        self.conditions.sort(key=lambda c: c.order)

    # ---- queries ----------------------------------------------------------- #
    def var(self, name: str, default: Optional[str] = None) -> Optional[str]:
        """Raw value of a variable, or default."""
        v = self.variables.get(name)
        return v.value if v else default

    @property
    def outgoing(self) -> list[Transition]:
        return [t for c in self.conditions for t in c.transitions]

    @property
    def successors(self) -> list[Activity]:
        return [t.to_activity for t in self.outgoing]

    @property
    def predecessors(self) -> list[Activity]:
        return [t.from_activity for t in self.incoming]

    @property
    def is_begin(self) -> bool:
        return self.definition.lower() == "begin"

    @property
    def is_end(self) -> bool:
        return self.definition.lower() == "end"

    @property
    def is_branch(self) -> bool:
        """More than one condition leads somewhere -> becomes if/else in Fluent."""
        return sum(1 for c in self.conditions if c.transitions) > 1

    @property
    def is_join(self) -> bool:
        return len(self.incoming) > 1

    def __str__(self) -> str:
        return f"{self.name} <{self.definition}>"


# --------------------------------------------------------------------------- #
# Workflow  (wf_workflow + its published wf_workflow_version)
# --------------------------------------------------------------------------- #
@dataclass(eq=False)
class Workflow:
    """Aggregate root: owns all activities and transitions of one workflow version."""

    sys_id: str                            # wf_workflow sys_id
    name: str
    table: Optional[str] = None            # table the workflow runs on
    version_sys_id: Optional[str] = None   # wf_workflow_version sys_id
    published: bool = False
    trigger_condition: Optional[str] = None
    description: Optional[str] = None
    activities: dict[str, Activity] = field(default_factory=dict, repr=False)
    transitions: dict[str, Transition] = field(default_factory=dict, repr=False)

    # ---- building helpers -------------------------------------------------- #
    def add_activity(self, activity: Activity) -> Activity:
        self.activities[activity.sys_id] = activity
        return activity

    def connect(
        self,
        sys_id: str,
        from_id: str,
        to_id: str,
        condition: Optional[Condition] = None,
    ) -> Transition:
        """Create a transition and wire it into both activities (and the condition)."""
        src = self.activities[from_id]
        dst = self.activities[to_id]
        t = Transition(sys_id=sys_id, from_activity=src, to_activity=dst, condition=condition)
        if condition is not None:
            condition.transitions.append(t)
        dst.incoming.append(t)
        self.transitions[sys_id] = t
        return t

    # ---- queries ----------------------------------------------------------- #
    def activity(self, sys_id: str) -> Activity:
        return self.activities[sys_id]

    @property
    def begin(self) -> Optional[Activity]:
        return next((a for a in self.activities.values() if a.is_begin), None)

    @property
    def ends(self) -> list[Activity]:
        return [a for a in self.activities.values() if a.is_end]

    def by_definition(self, definition: str) -> Iterator[Activity]:
        d = definition.lower()
        return (a for a in self.activities.values() if a.definition.lower() == d)

    # ---- validation -------------------------------------------------------- #
    def validate(self) -> list[str]:
        """Return a list of structural problems (empty list = looks OK)."""
        issues: list[str] = []
        begin = self.begin
        if begin is None:
            issues.append("No Begin activity")
        if not self.ends:
            issues.append("No End activity")

        if begin is not None:
            seen: set[str] = set()
            stack = [begin]
            while stack:
                a = stack.pop()
                if a.sys_id in seen:
                    continue
                seen.add(a.sys_id)
                stack.extend(a.successors)
            for a in self.activities.values():
                if a.sys_id not in seen:
                    issues.append(f"Unreachable activity: {a}")

        for a in self.activities.values():
            if not a.is_end and not a.outgoing:
                issues.append(f"Dead end (no outgoing transition): {a}")
        return issues

    # ---- graph export ------------------------------------------------------ #
    def to_networkx(self):
        """Build a networkx.MultiDiGraph (import is lazy so models have no hard dependency)."""
        import networkx as nx

        g = nx.MultiDiGraph(name=self.name)
        for a in self.activities.values():
            g.add_node(a.sys_id, activity=a, label=a.name)
        for t in self.transitions.values():
            g.add_edge(
                t.from_activity.sys_id,
                t.to_activity.sys_id,
                key=t.sys_id,
                transition=t,
                label=t.label,
            )
        return g

    def __str__(self) -> str:
        return f"Workflow '{self.name}' on {self.table} ({len(self.activities)} activities)"
