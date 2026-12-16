"""Decide whether the data in a model is ready for reporting, and score it."""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import date, timedelta

from .analyze import USED, FieldUsage
from .history import Run
from .model import Model, Table, key

FAILED, WARNING, NOTE, PASSED = "Failed", "Warning", "Note", "Passed"
RESULTS = (FAILED, WARNING, NOTE, PASSED)

_BLANK_WARNING = 0.05  # share of rows
_DUPLICATE_FAILURE = 0.05
_ROW_DROP_WARNING, _ROW_DROP_FAILURE, _ROW_GROWTH_WARNING = 0.2, 0.5, 1.0
_DAILY_COVERAGE = 0.5  # a date column with fewer days than this is not a daily record
_DAILY_MINIMUM = 7
_MOSTLY = 0.9
_DAYS_BEHIND = 7

_DAY_ZERO = date(1899, 12, 30)  # how DAX counts days
_PLACEHOLDERS = {"n/a", "#n/a", "na", "null", "none", "nan", "nil", "-", "--", "?", "unknown", "undefined", "tbd", "tbc"}
_NUMBER = re.compile(r"[+-]?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?")
_DATE = re.compile(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:[ T]\d.*)?|\d{1,2}[-/]\d{1,2}[-/]\d{2,4}(?: \d.*)?")
_CODE_NAME = re.compile(r"(?:^|[ _])(?:id|key|code|no|number|phone|mobile|contact|zip|postcode|vin)$", re.IGNORECASE)


@dataclass
class Check:
    result: str
    table: str
    check: str
    field: str
    details: str


@dataclass
class TableScore:
    table: str
    rows: int
    previous_rows: int | None
    parts: dict[str, float]  # check name -> share of good data, 0 to 1

    @property
    def score(self) -> float:
        return floor_percent(sum(self.parts.values()) / len(self.parts))


@dataclass
class Quality:
    checks: list[Check] = field(default_factory=list)
    tables: list[TableScore] = field(default_factory=list)

    @property
    def score(self) -> float | None:
        if not self.tables:
            return None
        return floor_percent(sum(sum(t.parts.values()) / len(t.parts) for t in self.tables) / len(self.tables))

    def count(self, result: str) -> int:
        return sum(c.result == result for c in self.checks)

    @property
    def status(self) -> str:
        if not self.tables and not self.checks:
            return "Not checked"
        if self.count(FAILED):
            return "Not ready"
        return "Review needed" if self.count(WARNING) else "Ready"


def floor_percent(share: float) -> float:
    """Rounded down, so 100 always means nothing was wrong."""
    return math.floor(share * 1000 + 1e-9) / 10


def _rows(count: int) -> str:
    return f"{count:,} row{'' if count == 1 else 's'}"


def check_quality(
    model: Model, usage: dict[tuple[str, str], FieldUsage], previous: Run | None, today: date | None = None
) -> Quality:
    quality = Quality()
    if not model.diagnostics.rows:
        return quality
    ends: dict[str, tuple[str, date]] = {}  # table -> its daily date column and last day
    for table in model.user_tables:
        rows = model.diagnostics.rows.get(table.name)
        if table.kind != "Import" or not table.columns or rows is None:
            continue  # tables typed into the model are not loaded data
        checks = quality.checks
        earlier = previous.rows.get(table.name) if previous else None
        _row_count(table, rows, earlier, previous, checks)
        if not rows:
            continue
        parts = {"Completeness": _completeness(model, table, rows, usage, checks)}
        for name, share in (
            ("Uniqueness", _duplicates(model, table, rows, checks)),
            ("Date coverage", _dates(model, table, checks, ends, today or date.today())),
            ("Valid types", _types(model, table, checks)),
            ("Matching keys", _keys(model, table, rows, checks)),
        ):
            if share is not None:
                parts[name] = share
        quality.tables.append(TableScore(table.name, rows, earlier, parts))
    _stops_early(model, ends, quality.checks)
    quality.checks.sort(key=lambda c: RESULTS.index(c.result))
    return quality


def _row_count(table: Table, rows: int, earlier: int | None, previous: Run | None, checks: list[Check]) -> None:
    def add(result: str, details: str) -> None:
        checks.append(Check(result, table.name, "Row count", "", details))

    if not rows:
        add(FAILED, "The table has no rows.")
    elif not previous:
        add(NOTE, f"{_rows(rows)}. Nothing to compare with until this report is checked again.")
    elif earlier is None:
        add(NOTE, f"{_rows(rows)}. The table is new since the last check.")
    elif not earlier:
        add(NOTE, f"{_rows(rows)}. The table was empty at the last check.")
    else:
        change = (rows - earlier) / earlier
        amount = f"{change:+.1%} from {earlier:,}" if rows != earlier else "unchanged"
        text = f"{_rows(rows)}, {amount} since {previous.when:%Y-%m-%d %H:%M}."
        if change <= -_ROW_DROP_FAILURE:
            add(FAILED, text)
        elif change <= -_ROW_DROP_WARNING or change >= _ROW_GROWTH_WARNING:
            add(WARNING, text)
        else:
            add(PASSED, text)


def _completeness(model: Model, table: Table, rows: int, usage, checks: list[Check]) -> float:
    blanks = model.diagnostics.blanks
    known = [c for c in table.columns if key(table.name, c.name) in blanks]
    used = [c for c in known if usage[key(table.name, c.name)].status == USED]
    groups: dict[tuple[int, bool], list[str]] = {}  # columns blank in the same number of rows, often for one reason
    for c in known:
        count = blanks[key(table.name, c.name)]
        if count / rows >= _BLANK_WARNING:
            groups.setdefault((count, c in used), []).append(c.name)
    for (count, in_use), names in groups.items():
        result = NOTE if not in_use else FAILED if count >= rows else WARNING
        text = f"{count:,} of {rows:,} rows are blank ({count / rows:.0%})"
        text += f" in each of these {len(names)} columns." if len(names) > 1 else "."
        text += "" if in_use else " Not used by this report or the model."
        checks.append(Check(result, table.name, "Missing values", ", ".join(names), text))
    if known and not groups:
        checks.append(Check(PASSED, table.name, "Missing values", "", f"Every column is more than {1 - _BLANK_WARNING:.0%} filled in."))
    scored = used or known
    if not scored:
        return 1.0
    return 1 - sum(blanks[key(table.name, c.name)] for c in scored) / (rows * len(scored))


def _duplicates(model: Model, table: Table, rows: int, checks: list[Check]) -> float | None:
    if table.name not in model.diagnostics.duplicates:
        return None
    count, ignored = model.diagnostics.duplicates[table.name]
    apart = f" apart from {', '.join(ignored)}" if ignored else ""
    if count:
        result = FAILED if count / rows >= _DUPLICATE_FAILURE else WARNING
        text = f"{count:,} of {rows:,} rows repeat another row in every column{apart}."
    else:
        result, text = PASSED, f"No two rows are the same{apart}."
    checks.append(Check(result, table.name, "Duplicate rows", "", text))
    return 1 - count / rows


def _dates(model: Model, table: Table, checks: list[Check], ends: dict, today: date) -> float | None:
    """Look for gaps in the column that best records the table day by day."""
    best = None
    for column, numbers in model.diagnostics.days.get(table.name, {}).items():
        days = {_DAY_ZERO + timedelta(days=n) for n in numbers if -600_000 < n < 2_900_000}
        odd = sorted(d for d in days if d.year < 1950 or d.year > today.year + 10)
        if odd:
            shown = ", ".join(map(str, odd[:5]))
            checks.append(Check(WARNING, table.name, "Unlikely dates", column, f"{len(odd):,} dates are before 1950 or over 10 years ahead, such as {shown}."))
        days -= set(odd)
        if len(days) < _DAILY_MINIMUM:
            continue
        span = (max(days) - min(days)).days + 1
        if len(days) / span >= _DAILY_COVERAGE and (best is None or len(days) / span > best[0]):
            best = (len(days) / span, column, days, span)
    if best is None:
        return None
    coverage, column, days, span = best
    first, last = min(days), max(days)
    ends[table.name] = (column, last)
    missing = [d for d in (first + timedelta(days=i) for i in range(span)) if d not in days]
    period = f"{first} to {last}"
    if not missing:
        checks.append(Check(PASSED, table.name, "Missing dates", column, f"Every day from {period} is present."))
        return 1.0
    shown = ", ".join(map(str, missing[:8])) + (f" and {len(missing) - 8:,} more" if len(missing) > 8 else "")
    weekdays = {d.weekday() for d in missing}
    if len(weekdays) <= 2 and weekdays <= {4, 5, 6} and len(missing) > 2:
        checks.append(Check(NOTE, table.name, "Missing dates", column, f"{len(missing):,} days from {period} are missing, all at weekends: {shown}."))
        return 1.0
    checks.append(Check(WARNING, table.name, "Missing dates", column, f"{len(missing):,} of {span:,} days from {period} are missing: {shown}."))
    return coverage


def _stops_early(model: Model, ends: dict[str, tuple[str, date]], checks: list[Check]) -> None:
    """Daily tables whose data ends well before the others, as when one load has stopped working."""
    lookups = {r.to_table for r in model.user_relationships}  # a date table can run into the future
    ends = {t: e for t, e in ends.items() if t not in lookups}
    if not ends:
        return
    newest = max(ends, key=lambda t: ends[t][1])
    latest = ends[newest][1]
    for table, (column, last) in ends.items():
        behind = (latest - last).days
        if behind > _DAYS_BEHIND:
            text = f"The data stops on {last}, {behind:,} days before {newest} ({latest})."
            checks.append(Check(WARNING, table, "Out of date", column, text))


def _types(model: Model, table: Table, checks: list[Check]) -> float | None:
    """Find text columns that should hold numbers or dates, and the values that do not fit."""
    shares = []
    problem = False
    for c in table.columns:
        values = model.diagnostics.texts.get(key(table.name, c.name))
        if not values:
            continue
        real, fillers = {}, {}
        for value, count in values.items():
            text = value.strip()
            if text:
                (fillers if text.casefold() in _PLACEHOLDERS else real)[text] = count
        if fillers:
            shown = ", ".join(f'"{v}"' for v in list(fillers)[:3])
            checks.append(Check(NOTE, table.name, "Placeholder values", c.name, f"Found {shown} in {_rows(sum(fillers.values()))}, which may mean the value is missing."))
        share = 1.0
        name = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", c.name)
        if len(real) >= 5 and not _CODE_NAME.search(name):
            for pattern, noun in ((_NUMBER, "numbers"), (_DATE, "dates")):
                bad = {v: n for v, n in real.items() if not pattern.fullmatch(v)}
                if len(bad) > len(real) * (1 - _MOSTLY):
                    continue
                problem = True
                if bad:
                    share = 1 - sum(bad.values()) / sum(real.values())
                    shown = ", ".join(f'"{v[:30]}"' for v in list(bad)[:3])
                    checks.append(Check(WARNING, table.name, "Data types", c.name, f"Most values are {noun}, but not in {_rows(sum(bad.values()))}, such as {shown}."))
                else:
                    checks.append(Check(NOTE, table.name, "Data types", c.name, f"The values are all {noun}, but the column is stored as text."))
                break
        shares.append(share)
    if not shares:
        return None
    if not problem:
        checks.append(Check(PASSED, table.name, "Data types", "", f"No misplaced values. Text columns checked: {len(shares)}."))
    return sum(shares) / len(shares)


def _keys(model: Model, table: Table, rows: int, checks: list[Check]) -> float | None:
    links = [r for r in model.user_relationships if r.from_table == table.name and r.cardinality.endswith("to One")]
    if not links:
        return None
    unmatched = {id(r): n for r, _, n in model.diagnostics.orphans}
    blank = {id(r): n for r, n in model.diagnostics.blank_keys}
    bad = 0
    for r in links:
        for count, text in ((unmatched.get(id(r), 0), f"have no match in {r.to_table}"), (blank.get(id(r), 0), "are blank")):
            if count:
                bad += count
                checks.append(Check(WARNING, table.name, "Matching keys", r.from_column, f"{count:,} of {rows:,} rows {text}."))
    if not bad:
        checks.append(Check(PASSED, table.name, "Matching keys", "", "Every row matches its related tables."))
    return max(0.0, 1 - bad / (rows * len(links)))
