"""Ask the running engine about the model: do measures run, do keys match, what takes space."""
from __future__ import annotations

import re
import time
from collections.abc import Callable

from .model import Column, Diagnostics, Model, Table, key

Query = Callable[[str, int], list[tuple]]  # (text, timeout in seconds) -> rows

_MEASURE_TIMEOUT = 15
_MEASURE_BUDGET = 180  # seconds for all measures together
_QUERY_TIMEOUT = 60
_PROFILE_BUDGET = 300  # seconds for all data quality queries together
_MOST_TEXT_VALUES = 20_000
_MOST_DAYS = 100_000


def diagnose(model: Model, query: Query) -> Diagnostics:
    found = Diagnostics()
    _measure_sizes(query, found)
    if any(t.kind not in ("Import", "Calculated", "Calculation group") for t in model.user_tables):
        found.notes.append(
            "Data checks and measure tests were skipped, because this model reads from a live source (DirectQuery)."
        )
        return found
    _read_statistics(model, query, found)
    if found.rows and not any(found.rows.get(t.name) for t in model.user_tables):
        found.notes.append("Data checks and measure tests were skipped, because the file contains no data.")
        found.rows.clear()
        found.flat_columns.clear()
        return found
    _check_relationships(model, query, found)
    _profile_data(model, query, found)
    _run_measures(model, query, found)
    return found


def _message(error: Exception) -> str:
    """First line of an engine error. .NET errors keep their text in Message."""
    lines = str(getattr(error, "Message", None) or error).strip().splitlines()
    return lines[0] if lines else type(error).__name__


def _try(query: Query, text: str, what: str, found: Diagnostics) -> list[tuple]:
    try:
        return query(text, _QUERY_TIMEOUT)
    except Exception as error:
        found.notes.append(f"{what} could not be checked: {_message(error)}")
        return []


def dax_name(table: str, field: str) -> str:
    return "'{}'[{}]".format(table.replace("'", "''"), field.replace("]", "]]"))


def _table_name(table: str) -> str:
    return "'{}'".format(table.replace("'", "''"))


def _measure_sizes(query: Query, found: Diagnostics) -> None:
    """Size in memory of each column: its data, dictionary and built-in hierarchy."""
    columns = _try(
        query,
        "SELECT DIMENSION_NAME, TABLE_ID, COLUMN_ID, ATTRIBUTE_NAME, DICTIONARY_SIZE "
        "FROM $SYSTEM.DISCOVER_STORAGE_TABLE_COLUMNS",
        "Column sizes",
        found,
    )
    names = {}
    for table, table_id, column_id, name, dictionary in columns:
        if table and name:
            names[(table_id, column_id)] = key(table, name)
            found.sizes[key(table, name)] = found.sizes.get(key(table, name), 0) + int(dictionary or 0)
    segments = _try(
        query,
        "SELECT TABLE_ID, COLUMN_ID, USED_SIZE FROM $SYSTEM.DISCOVER_STORAGE_TABLE_COLUMN_SEGMENTS",
        "Column sizes",
        found,
    )
    for table_id, column_id, size in segments:
        if (table_id, column_id) in names:
            found.sizes[names[(table_id, column_id)]] += int(size or 0)


def _read_statistics(model: Model, query: Query, found: Diagnostics) -> None:
    for table, column, low, high, distinct, *_ in _try(query, "EVALUATE COLUMNSTATISTICS()", "Column contents", found):
        if re.match(r"RowNumber-[0-9A-F]{8}-", column):  # internal column with one value for each row
            found.rows[table] = int(distinct or 0)
            continue
        found.distinct[key(table, column)] = int(distinct or 0)
        if (distinct or 0) <= 1:
            found.flat_columns[key(table, column)] = "empty" if low is None and high is None else "single"


def _check_relationships(model: Model, query: Query, found: Diagnostics) -> None:
    for r in model.user_relationships:
        if not r.cardinality.endswith("to One"):
            continue
        many, one = dax_name(r.from_table, r.from_column), dax_name(r.to_table, r.to_column)
        table = _table_name(r.from_table)
        rows = _try(
            query,
            f"EVALUATE VAR Orphans = FILTER(EXCEPT(DISTINCT({many}), DISTINCT({one})), NOT ISBLANK({many})) "
            f'RETURN ROW("k", COUNTROWS(Orphans), "r", CALCULATE(COUNTROWS({table}), TREATAS(Orphans, {many})), '
            f'"b", COUNTBLANK({many}))',
            f"The relationship from {r.from_table} to {r.to_table}",
            found,
        )
        for keys, orphan_rows, blank_rows in rows:
            if keys:
                found.orphans.append((r, int(keys), int(orphan_rows or 0)))
            if blank_rows:
                found.blank_keys.append((r, int(blank_rows)))


def _run_measures(model: Model, query: Query, found: Diagnostics) -> None:
    """Run every measure once with no filters. Broken ones are reported from the model itself."""
    started = time.monotonic()
    unfinished = 0
    for table in model.user_tables:
        for measure in table.measures:
            if measure.error:
                continue
            if time.monotonic() - started > _MEASURE_BUDGET:
                unfinished += 1
                continue
            began = time.monotonic()
            try:
                query(f'EVALUATE ROW("v", {dax_name(table.name, measure.name)})', _MEASURE_TIMEOUT)
                found.measures_run += 1
            except Exception as error:
                if time.monotonic() - began >= _MEASURE_TIMEOUT * 0.9:
                    found.slow_measures.append((table.name, measure.name))
                else:
                    found.measures_run += 1
                    found.failed_measures.append((table.name, measure.name, _message(error)))
    if unfinished:
        found.notes.append(f"{unfinished} measures were not tested, because the time limit was reached.")


def _profile_data(model: Model, query: Query, found: Diagnostics) -> None:
    """Collect what the data quality checks need from each loaded table."""
    deadline = time.monotonic() + _PROFILE_BUDGET
    for table in model.user_tables:
        if table.kind != "Import" or not found.rows.get(table.name):
            continue
        if time.monotonic() > deadline:
            found.notes.append(f"Data quality was not fully checked from {table.name} on, because the time limit was reached.")
            return
        columns = [c for c in table.columns if not c.error]
        _count_blanks(table, columns, query, found)
        _count_duplicates(table, columns, query, found)
        for c in columns:
            size = found.distinct.get(key(table.name, c.name), 0)
            if c.data_type == "DateTime" and size > 1:
                _read_days(table, c, query, found)
            elif c.data_type == "String" and c.kind == "Data" and 1 < size <= _MOST_TEXT_VALUES:
                _read_text(table, c, query, found)


def _count_blanks(table: Table, columns: list[Column], query: Query, found: Diagnostics) -> None:
    if not columns:
        return
    counts = ", ".join(f'"c{i}", COUNTBLANK({dax_name(table.name, c.name)})' for i, c in enumerate(columns))
    for row in _try(query, f"EVALUATE ROW({counts})", f"Missing values in {table.name}", found):
        for c, count in zip(columns, row, strict=True):
            found.blanks[key(table.name, c.name)] = int(count or 0)


def _count_duplicates(table: Table, columns: list[Column], query: Query, found: Diagnostics) -> None:
    """Rows that repeat another row, leaving out ID columns that number every row."""
    rows = found.rows[table.name]
    data = [c for c in columns if c.kind == "Data"]
    ids = [
        c.name
        for c in data
        if re.search(r"(?:^|[ _a-z])(?:id|key|ID|Id|Key|KEY)$", c.name)
        and found.distinct.get(key(table.name, c.name)) == rows
    ]
    compared = [c for c in data if c.name not in ids]
    if rows < 2 or len(compared) < 3:
        return
    names = ", ".join(dax_name(table.name, c.name) for c in compared)
    text = f'EVALUATE ROW("n", COUNTROWS(SUMMARIZE({_table_name(table.name)}, {names})))'
    for (different,) in _try(query, text, f"Duplicate rows in {table.name}", found):
        found.duplicates[table.name] = (rows - int(different or 0), ids)


def _read_days(table: Table, column: Column, query: Query, found: Diagnostics) -> None:
    name = dax_name(table.name, column.name)
    text = (
        f"EVALUATE TOPN({_MOST_DAYS}, DISTINCT(SELECTCOLUMNS("
        f'FILTER(DISTINCT({name}), NOT ISBLANK({name})), "d", INT({name}))))'
    )
    rows = _try(query, text, f"Dates in {table.name}[{column.name}]", found)
    found.days.setdefault(table.name, {})[column.name] = [int(d) for (d,) in rows if d is not None]


def _read_text(table: Table, column: Column, query: Query, found: Diagnostics) -> None:
    text = f'EVALUATE SUMMARIZECOLUMNS({dax_name(table.name, column.name)}, "n", COUNTROWS({_table_name(table.name)}))'
    rows = _try(query, text, f"Text in {table.name}[{column.name}]", found)
    found.texts[key(table.name, column.name)] = {str(v): int(n or 0) for v, n in rows if v is not None}
