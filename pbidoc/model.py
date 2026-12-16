"""Plain data classes shared by extraction, analysis and export."""
from __future__ import annotations

from dataclasses import dataclass, field

# Hidden tables Power BI creates for "Auto date/time". They are not the author's work.
AUTO_DATE_PREFIXES = ("LocalDateTable_", "DateTableTemplate_")


def key(table: str, name: str) -> tuple[str, str]:
    """Identity of a column or measure. Power BI names are case-insensitive."""
    return (table.casefold(), name.casefold())


@dataclass
class Column:
    table: str
    name: str
    kind: str  # Data, Calculated, CalculatedTableColumn
    data_type: str
    hidden: bool = False
    format: str = ""
    summarize_by: str = ""
    sort_by: str = ""
    group_by: list[str] = field(default_factory=list)
    description: str = ""
    expression: str = ""


@dataclass
class Measure:
    table: str
    name: str
    expression: str
    data_type: str = ""
    hidden: bool = False
    format: str = ""
    folder: str = ""
    description: str = ""


@dataclass
class Hierarchy:
    table: str
    name: str
    levels: list[str]  # column names, top to bottom
    hidden: bool = False


@dataclass
class Table:
    name: str
    kind: str  # Import, DirectQuery, Calculated, Calculation group...
    hidden: bool = False
    description: str = ""
    expression: str = ""  # DAX, for calculated tables only
    columns: list[Column] = field(default_factory=list)
    measures: list[Measure] = field(default_factory=list)
    hierarchies: list[Hierarchy] = field(default_factory=list)

    @property
    def auto_date(self) -> bool:
        return self.name.startswith(AUTO_DATE_PREFIXES)


@dataclass
class Relationship:
    from_table: str
    from_column: str
    to_table: str
    to_column: str
    cardinality: str
    direction: str
    active: bool


@dataclass
class RoleFilter:
    role: str
    table: str
    expression: str


@dataclass
class Dependency:
    """One row of DISCOVER_CALC_DEPENDENCY: an object's DAX references another object."""

    object_type: str
    table: str
    name: str
    ref_table: str
    ref_name: str


@dataclass
class Model:
    name: str
    compatibility_level: int = 0
    tables: list[Table] = field(default_factory=list)
    relationships: list[Relationship] = field(default_factory=list)
    role_filters: list[RoleFilter] = field(default_factory=list)
    dependencies: list[Dependency] = field(default_factory=list)

    @property
    def user_tables(self) -> list[Table]:
        return [t for t in self.tables if not t.auto_date]

    @property
    def user_relationships(self) -> list[Relationship]:
        auto = {t.name for t in self.tables if t.auto_date}
        return [r for r in self.relationships if r.from_table not in auto and r.to_table not in auto]
