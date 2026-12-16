"""Turn what is known about a model into a list of problems, with how to fix each one."""
from __future__ import annotations

import re
from dataclasses import dataclass

from .analyze import USED, FieldUsage
from .model import Model, Table, key

ERROR = "Error"
WARNING = "Warning"
SUGGESTION = "Suggestion"
SEVERITIES = (ERROR, WARNING, SUGGESTION)


@dataclass
class Finding:
    severity: str
    area: str
    item: str
    problem: str
    why: str
    fix: str


def check_health(
    model: Model, usage: dict[tuple[str, str], FieldUsage], missing: list[tuple[str, str, str]]
) -> list[Finding]:
    findings = [
        *_errors(model, missing),
        *_data(model),
        *_relationships(model),
        *_tables(model, usage),
        *_summaries(model),
        *_unused(model, usage),
        *_auto_dates(model),
    ]
    return sorted(findings, key=lambda f: SEVERITIES.index(f.severity))


def _names(names: list[str], limit: int = 15) -> str:
    extra = len(names) - limit
    return ", ".join(names[:limit]) + (f" and {extra} more" if extra > 0 else "")


def _count(n: int, noun: str) -> str:
    return f"{n:,} {noun}{'' if n == 1 else 's'}"


def format_size(size: int) -> str:
    return f"{size / 1024**2:,.1f} MB" if size >= 1024**2 else f"{size / 1024:,.0f} KB"


def _errors(model: Model, missing: list[tuple[str, str, str]]):
    for t in model.user_tables:
        if t.error:
            yield Finding(ERROR, "Errors", t.name, f"The table has an error: {t.error}",
                          "Its data may be missing or out of date.", "Fix the query or DAX, then refresh.")  # fmt: skip
        for kind, fields in (("column", t.columns), ("measure", t.measures)):
            for f in fields:
                if f.error:
                    yield Finding(ERROR, "Errors", f"{t.name}[{f.name}]", f"The {kind} is broken: {f.error}",
                                  "Visuals that use it show an error.", "Correct the DAX or the field it refers to.")  # fmt: skip
    for table, name, places in missing:
        yield Finding(ERROR, "Errors", f"{table}[{name}]", f"The report uses this field, but the model does not have it. Used in: {places}",
                      "Those visuals or filters are broken.", "Restore or rename the field, or remove it from the visual.")  # fmt: skip
    for table, name, message in model.diagnostics.failed_measures:
        yield Finding(WARNING, "Errors", f"{table}[{name}]", f"The measure fails when run with no filters: {message}",
                      "It shows an error in a card or total, though it may work where a filter is applied.",
                      "Handle the case where nothing, or more than one value, is selected.")  # fmt: skip
    for table, name in model.diagnostics.slow_measures:
        yield Finding(WARNING, "Performance", f"{table}[{name}]", "The measure did not finish within 15 seconds.",
                      "Visuals that use it are likely to be slow.", "Simplify the DAX, or filter columns instead of whole tables.")  # fmt: skip


def _data(model: Model):
    for r, keys, rows in model.diagnostics.orphans:
        yield Finding(WARNING, "Data", f"{r.from_table}[{r.from_column}]",
                      f"No match in {r.to_table} for {_count(rows, 'row')} ({_count(keys, 'different value')}).",
                      f"They appear under (Blank) and drop out when someone filters by {r.to_table}.",
                      f"Add the missing records to {r.to_table}, or correct the values at the source.")  # fmt: skip
    for r, rows in model.diagnostics.blank_keys:
        yield Finding(WARNING, "Data", f"{r.from_table}[{r.from_column}]", f"No value in {_count(rows, 'row')}.",
                      f"They appear under (Blank) and drop out when someone filters by {r.to_table}.",
                      "Fill in the value at the source, or exclude the rows if they are not valid.")  # fmt: skip
    for t in model.user_tables:
        rows = model.diagnostics.rows.get(t.name)
        if rows == 0 and t.columns and not t.measures:
            yield Finding(WARNING, "Data", t.name, "The table has no rows.", "Anything that uses it shows blank.",
                          "Check its query and refresh, or remove the table.")  # fmt: skip
        if t.kind == "Calculated" or not rows or rows < 2:
            continue  # small helper tables are often meant to be this way
        for state, text in (("empty", "No values at all in"), ("single", "The same value in every row of")):
            flat = [c.name for c in t.columns if model.diagnostics.flat_columns.get(key(t.name, c.name)) == state]
            if flat:
                yield Finding(WARNING if state == "empty" else SUGGESTION, "Data", t.name, f"{text} {_count(len(flat), 'column')}: {_names(flat)}",
                              "They cannot separate or group anything. If values were expected, the source may have a fault.",
                              "Check the source. Remove the columns if this is normal and nothing needs them.")  # fmt: skip


def _without_comments(dax: str) -> str:
    pattern = r'"(?:[^"]|"")*"|/\*.*?\*/|(?://|--)[^\n]*'
    return re.sub(pattern, lambda m: m.group() if m.group()[0] == '"' else " ", dax, flags=re.DOTALL)


def _relationships(model: Model):
    dax = "\n".join(_without_comments(f.expression) for t in model.user_tables for f in [*t.measures, *t.columns])

    def field(table: str, column: str) -> str:
        return rf"'?{re.escape(table)}'?\s*\[{re.escape(column)}\]"

    for r in model.user_relationships:
        item = f"{r.from_table}[{r.from_column}] to {r.to_table}[{r.to_column}]"
        if r.cardinality == "Many to Many":
            yield Finding(WARNING, "Model design", item, "The relationship is many-to-many.",
                          "Totals can be counted more than once, and it is slower.",
                          "Add a table with one row per value between them, unless this is intended.")  # fmt: skip
        elif r.direction == "Both" and r.cardinality != "One to One":
            yield Finding(WARNING, "Model design", item, "The relationship filters in both directions.",
                          "It can give unexpected results and slow the report.",
                          "Change it to Single, and use CROSSFILTER in the measures that need both.")  # fmt: skip
        if not r.active:
            a, b = field(r.from_table, r.from_column), field(r.to_table, r.to_column)
            if not re.search(rf"USERELATIONSHIP\s*\(\s*(?:{a}\s*,\s*{b}|{b}\s*,\s*{a})", dax, re.IGNORECASE):
                yield Finding(SUGGESTION, "Model design", item, "The relationship is inactive and no DAX turns it on.",
                              "It has no effect.", "Remove it, or use it with USERELATIONSHIP.")  # fmt: skip


def _used_by_other_dax(model: Model, table: Table) -> bool:
    """Whether DAX outside the table, including security rules, refers to it."""
    name = table.name.casefold()
    calculations = {"MEASURE", "MEASURE_FORMAT_STRING", "CALC_COLUMN", "CALC_TABLE", "ROWS_ALLOWED"}
    return any(
        d.object_type in calculations and d.ref_table.casefold() == name and d.table.casefold() != name
        for d in model.dependencies
    ) or any(f.table.casefold() == name for f in model.role_filters)


def _tables(model: Model, usage: dict[tuple[str, str], FieldUsage]):
    linked = {n for r in model.user_relationships for n in (r.from_table, r.to_table)}
    for t in model.user_tables:
        if not t.columns or t.measures or _used_by_other_dax(model, t):
            continue
        if all(usage[key(t.name, c.name)].status != USED for c in t.columns):
            yield Finding(SUGGESTION, "Unused", t.name, "Nothing in the model or this report uses any part of the table.",
                          "It adds size and clutter.", "Remove the table if no other report needs it.")  # fmt: skip
        elif (
            t.name not in linked
            and t.kind == "Import"
            and len(model.user_tables) > 1
            and model.diagnostics.rows.get(t.name, 2) > 1
        ):
            yield Finding(SUGGESTION, "Model design", t.name, "The table has no relationships, and no DAX refers to it.",
                          "Slicers and filters on other tables do not affect it.",
                          "Add a relationship if it should respond to them.")  # fmt: skip


_NUMBERS = ("Int64", "Double", "Decimal")
_NOT_ADDABLE = re.compile(
    r"(?:^|[ _])(?:id|key|code|no|pct|percent|percentage|latitude|longitude)$|%$"
    r"|^(?:year|quarter|month|week|day|year[ _]month|week[ _]of[ _]year)$",
    re.IGNORECASE,
)


def _summaries(model: Model):
    for t in model.user_tables:
        names = [
            c.name
            for c in t.columns
            if c.data_type in _NUMBERS
            and c.summarize_by in ("Sum", "Average")
            and _NOT_ADDABLE.search(re.sub(r"(?<=[a-z])(?=[A-Z])", " ", c.name))
            and not (c.hidden or t.hidden)
            and not (c.summarize_by == "Average" and re.search(r"pct|percent|%", c.name, re.IGNORECASE))
        ]
        if names:
            yield Finding(SUGGESTION, "Model design", t.name,
                          f"{_count(len(names), 'column')} will be added up or averaged by default, though the name suggests an ID, date part, percentage or coordinate: {_names(names)}",
                          "Dragging one into a visual shows a meaningless total.",
                          "Set Summarize by to None, or to Average for percentages. Hide ID columns.")  # fmt: skip


def _unused(model: Model, usage: dict[tuple[str, str], FieldUsage]):
    unused = [k for k, u in usage.items() if u.status != USED]
    if not unused:
        return
    columns = sum(usage[k].type == "Column" for k in unused)
    counts = [_count(n, noun) for n, noun in ((columns, "column"), (len(unused) - columns, "measure")) if n]
    sizes = model.diagnostics.sizes
    size, total = sum(sizes.get(k, 0) for k in unused), sum(sizes.values())
    share = f", taking {format_size(size)} ({size / total:.0%} of the model)" if size and total else ""
    yield Finding(SUGGESTION, "Unused", "Whole model",
                  f"Potentially unused: {' and '.join(counts)}{share}.",
                  "Unused columns make the file larger and refreshes slower.",
                  "See Unused Fields, which lists the largest first. Check other reports before removing anything.")  # fmt: skip


def _auto_dates(model: Model):
    tables = [t for t in model.tables if t.auto_date]
    if tables:
        size = sum(model.diagnostics.sizes.get(key(t.name, c.name), 0) for t in tables for c in t.columns)
        yield Finding(SUGGESTION, "Performance", "Whole model",
                      f"Power BI has created {_count(len(tables), 'hidden date table')}{f', taking {format_size(size)}' if size else ''}.",
                      "One is added for each date column, which adds size.",
                      "Turn off Auto date/time in Options if you have your own date table. Visuals that use the built-in date hierarchy must be changed first.")  # fmt: skip
