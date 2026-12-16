"""Work out which fields are used, and which names break the conventions."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .model import Column, Measure, Model, key
from .report import ReportUsage

USED = "Used"
INDIRECT = "Only used by unused items"
UNUSED = "Potentially unused"

# These rows mirror model structure, which is checked separately, or describe Power Query.
_IGNORED_DEPENDENCIES = {
    "ATTRIBUTE_HIERARCHY", "HIERARCHY", "RELATIONSHIP", "ACTIVE_RELATIONSHIP",
    "COLUMN", "TABLE", "PARTITION", "M_EXPRESSION",
}  # fmt: skip

# Rows where the object doing the referencing is itself a column or measure.
_FIELD_DEPENDENCIES = {
    "MEASURE": "Measure",
    "MEASURE_FORMAT_STRING": "Format of measure",
    "CALC_COLUMN": "Calculated column",
}


@dataclass
class FieldUsage:
    field: Column | Measure
    status: str = UNUSED
    used_by: list[str] = field(default_factory=list)

    @property
    def type(self) -> str:
        return "Measure" if isinstance(self.field, Measure) else "Column"


def analyze_usage(model: Model, report: ReportUsage | None) -> dict[tuple[str, str], FieldUsage]:
    """Usage of every column and measure, following chains of references.

    With a report, a field counts as used only if something real leads to it: a visual,
    relationship, hierarchy, security rule or calculated table. Without one, any
    reference inside the model counts.
    """
    usage = {key(f.table, f.name): FieldUsage(f) for t in model.user_tables for f in [*t.columns, *t.measures]}
    uses: dict[tuple, set[tuple]] = {}  # field -> fields it depends on
    roots: set[tuple] = set()

    def add_root(k: tuple, reason: str) -> None:
        if k in usage:
            roots.add(k)
            usage[k].used_by.append(reason)

    def add_edge(user: tuple, used: tuple, reason: str) -> None:
        if user in usage and used in usage and user != used:
            uses.setdefault(user, set()).add(used)
            usage[used].used_by.append(reason)

    for d in model.dependencies:
        if d.object_type in _IGNORED_DEPENDENCIES:
            continue
        user, used = key(d.table, d.name), key(d.ref_table, d.ref_name)
        if user in usage and d.object_type in _FIELD_DEPENDENCIES:
            add_edge(user, used, f"{_FIELD_DEPENDENCIES[d.object_type]} {d.table}[{d.name}]")
        elif user != used and not d.table.startswith(("LocalDateTable_", "DateTableTemplate_")):
            label = {"ROWS_ALLOWED": "Row-level security on", "CALC_TABLE": "Calculated table"}.get(
                d.object_type, d.object_type.replace("_", " ").capitalize()
            )
            add_root(used, f"{label} {d.table or d.name}")

    for r in model.user_relationships:
        add_root(key(r.from_table, r.from_column), f"Relationship to {r.to_table}")
        add_root(key(r.to_table, r.to_column), f"Relationship from {r.from_table}")

    for t in model.user_tables:
        for h in t.hierarchies:
            for level in h.levels:
                add_root(key(t.name, level), f"Hierarchy {h.name}")
                for place in sorted(report.hierarchy_places(t.name, h.name)) if report else []:
                    add_root(key(t.name, level), f"Report: {place}")
        for c in t.columns:
            if c.sort_by:
                add_edge(key(t.name, c.name), key(t.name, c.sort_by), f"Sort order of {t.name}[{c.name}]")
            for group in c.group_by:
                add_edge(key(t.name, c.name), key(t.name, group), f"Grouping of {t.name}[{c.name}]")

    if report:
        for k, item in usage.items():
            places = report.places(item.field.table, item.field.name) | report.unqualified.get(k[1], set())
            for place in sorted(places):
                add_root(k, f"Report: {place}")

    reachable = set(roots)
    pending = list(roots)
    while pending:
        for used in uses.get(pending.pop(), ()):
            if used not in reachable:
                reachable.add(used)
                pending.append(used)

    for k, item in usage.items():
        item.used_by = list(dict.fromkeys(item.used_by))
        if k in reachable or (item.used_by and not report):
            item.status = USED
        elif item.used_by:
            item.status = INDIRECT
    return usage


def missing_fields(model: Model, report: ReportUsage | None) -> list[tuple[str, str, str]]:
    """Fields the report asks for that the model no longer has."""
    if not report:
        return []
    known = {key(f.table, f.name) for t in model.tables for f in [*t.columns, *t.measures]}
    return [
        (table, name, ", ".join(sorted(places)))
        for (table, name), places in sorted(report.fields.items())
        if key(table, name) not in known and not all(p.startswith("Report-level") for p in places)
    ]


# ---------------------------------------------------------------- naming

DEFAULT_RULES = {
    "extra_spaces": True,
    "technical_prefix": ["dim", "fact", "fct", "tbl", "vw", "stg", "src"],
    "underscore": True,
    "camel_case": True,
    "default_name": True,
    "starts_lowercase": True,
    "measure_matches_column": True,
    "ignore_hidden": True,
}


@dataclass
class NamingIssue:
    type: str
    table: str
    name: str
    issue: str
    suggestion: str = ""


def load_rules(path: Path | None) -> dict:
    if path is None:
        return dict(DEFAULT_RULES)
    custom = json.loads(path.read_text(encoding="utf-8-sig"))
    unknown = set(custom) - set(DEFAULT_RULES)
    if unknown:
        raise ValueError(f"Unknown naming rule(s) in {path}: {', '.join(sorted(unknown))}")
    return DEFAULT_RULES | custom


def check_naming(model: Model, rules: dict) -> list[NamingIssue]:
    """One entry per table, column or measure, listing everything wrong with its name."""
    columns: dict[str, str] = {}
    for t in model.user_tables:
        for c in t.columns:
            columns.setdefault(c.name.casefold(), t.name)

    issues: list[NamingIssue] = []
    for t in model.user_tables:
        items = [("Table", t.name, t.hidden)]
        items += [("Column", c.name, c.hidden or t.hidden) for c in t.columns]
        items += [("Measure", m.name, m.hidden or t.hidden) for m in t.measures]
        for kind, name, hidden in items:
            found, fixed = ([], name) if hidden and rules["ignore_hidden"] else _check_name(name, rules)
            if kind == "Measure" and rules["measure_matches_column"] and name.casefold() in columns:
                found.append(f"Same name as a column in {columns[name.casefold()]}")
            if found:
                issues.append(NamingIssue(kind, t.name, name, "; ".join(found), fixed if fixed != name else ""))
    return issues


# Words run together, but not names such as IoT or kWh
_WORD_BREAK = re.compile(r"(?<=[A-Za-z][a-z])(?=[A-Z][A-Za-z])")


def _check_name(name: str, rules: dict) -> tuple[list[str], str]:
    """Problems with a name, and the name with those problems fixed."""
    found: list[str] = []
    fixed = name
    if rules["extra_spaces"] and " ".join(name.split()) != name:
        found.append("Extra spaces, tabs or line breaks")
        fixed = " ".join(fixed.split())
    if rules["default_name"] and re.fullmatch(
        r"(?:(?:column|table|query|measure|sheet)\s*\d*|.+ \(\d+\))", fixed, re.IGNORECASE
    ):
        return [*found, "Looks like a default or duplicated name"], fixed
    prefixes = "|".join(map(re.escape, rules["technical_prefix"] or []))
    if prefixes:
        # dim_Customer, or DimCustomer, but not Dimension or Factory
        match = re.match(rf"(?i:{prefixes})(?:_+|(?=[A-Z][a-z]))", fixed)
        if match and match.end() < len(fixed):
            found.append("Technical prefix")
            fixed = fixed[match.end() :]
    if rules["underscore"] and "_" in fixed:
        found.append("Underscores instead of spaces")
        fixed = " ".join(fixed.replace("_", " ").split())
    if rules["camel_case"] and _WORD_BREAK.search(fixed):
        found.append("Words run together")
        fixed = _WORD_BREAK.sub(" ", fixed)
    if rules["starts_lowercase"] and fixed[:1].islower():
        found.append("Starts with a lowercase letter")
        fixed = fixed[:1].upper() + fixed[1:]
    return found, fixed
