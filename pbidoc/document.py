"""Assemble the content both exporters share, so Excel and PDF always agree."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .analyze import INDIRECT, UNUSED, USED, FieldUsage, NamingIssue, analyze_usage, check_naming, missing_fields
from .model import Model, key
from .report import ReportUsage


@dataclass
class Section:
    """One table of the documentation: an Excel sheet, or a tab in the app."""

    title: str
    headers: list[str]
    rows: list[tuple]
    note: str = ""


@dataclass
class Document:
    model: Model
    report: ReportUsage | None
    usage: dict[tuple[str, str], FieldUsage]
    naming: list[NamingIssue]
    missing: list[tuple[str, str, str]]
    created: datetime

    @property
    def review(self) -> list[FieldUsage]:
        """Fields that look unused, columns and measures together."""
        return [u for u in self.usage.values() if u.status != USED]

    @property
    def usage_basis(self) -> str:
        if self.report:
            return (
                f"Checked against the model and the last saved version of {self.report.path.name}. "
                "Other reports, Excel workbooks and ad hoc queries were not checked, so confirm before deleting."
            )
        return (
            "Checked against the model only. No report file was supplied, so fields that are used "
            "only in visuals are listed here too. Confirm before deleting."
        )

    def summary(self) -> list[tuple[str, object]]:
        tables = self.model.user_tables
        statuses = [u.status for u in self.usage.values()]
        return [
            ("Model", self.model.name),
            ("Documented on", self.created.strftime("%Y-%m-%d %H:%M")),
            ("Compatibility level", self.model.compatibility_level),
            ("Report checked", self.report.path.name if self.report else "None"),
            ("Report pages", len(self.report.pages) if self.report else "Not checked"),
            ("Tables", len(tables)),
            ("Columns", sum(len(t.columns) for t in tables)),
            ("Measures", sum(len(t.measures) for t in tables)),
            ("Relationships", len(self.model.user_relationships)),
            ("Row-level security filters", len(self.model.role_filters)),
            ("Automatic date tables (not documented)", len(self.model.tables) - len(tables)),
            (UNUSED, statuses.count(UNUSED)),
            (INDIRECT, statuses.count(INDIRECT)),
            ("Items with naming issues", len(self.naming)),
            ("Report fields missing from the model", len(self.missing) if self.report else "Not checked"),
        ]

    def sections(self) -> list[Section]:
        tables = self.model.user_tables

        def usage(field) -> tuple[str, str]:
            item = self.usage[key(field.table, field.name)]
            return item.status, "\n".join(item.used_by)

        result = [
            Section(
                "Tables",
                ["Table", "Type", "Hidden", "Columns", "Measures", "Description", "DAX (calculated tables)"],
                [
                    (t.name, t.kind, yes_no(t.hidden), len(t.columns), len(t.measures), t.description, t.expression)
                    for t in tables
                ],
            ),
            Section(
                "Columns",
                ["Table", "Column", "Type", "Data type", "Hidden", "Format", "Summarize by", "Sort by", "Description",
                 "DAX (calculated columns)", "Usage", "Used by"],
                [
                    (c.table, c.name, "Calculated" if c.kind == "Calculated" else "Data", c.data_type,
                     yes_no(c.hidden), c.format, c.summarize_by, c.sort_by, c.description, c.expression, *usage(c))
                    for t in tables
                    for c in t.columns
                ],
            ),
            Section(
                "Measures",
                ["Table", "Measure", "DAX", "Data type", "Format", "Folder", "Hidden", "Description", "Usage",
                 "Used by"],
                [
                    (m.table, m.name, m.expression, m.data_type, m.format, m.folder, yes_no(m.hidden), m.description,
                     *usage(m))
                    for t in tables
                    for m in t.measures
                ],
            ),
            Section(
                "Relationships",
                ["From table", "From column", "To table", "To column", "Cardinality", "Filter direction", "Active"],
                [
                    (r.from_table, r.from_column, r.to_table, r.to_column, r.cardinality, r.direction,
                     yes_no(r.active))
                    for r in self.model.user_relationships
                ],
            ),
            Section(
                "Hierarchies",
                ["Table", "Hierarchy", "Levels", "Hidden"],
                [(h.table, h.name, " > ".join(h.levels), yes_no(h.hidden)) for t in tables for h in t.hierarchies],
            ),
            Section(
                "Security",
                ["Role", "Table", "DAX filter"],
                [(f.role, f.table, f.expression) for f in self.model.role_filters],
            ),
            Section(
                "Unused Fields",
                ["Type", "Table", "Name", "Status", "Used by"],
                [(u.type, u.field.table, u.field.name, u.status, "\n".join(u.used_by)) for u in self.review],
                self.usage_basis,
            ),
            Section(
                "Naming Issues",
                ["Type", "Table", "Name", "Issue", "Suggested name"],
                [(i.type, i.table, i.name, i.issue, i.suggestion) for i in self.naming],
            ),
        ]  # fmt: skip
        if self.report:
            note = "Fields the report refers to that are not in the model."
            result.append(Section("Missing Fields", ["Table", "Field", "Used in"], self.missing, note))
        return result


def build_document(model: Model, report: ReportUsage | None, rules: dict) -> Document:
    return Document(
        model=model,
        report=report,
        usage=analyze_usage(model, report),
        naming=check_naming(model, rules),
        missing=missing_fields(model, report),
        created=datetime.now(),
    )


def yes_no(value: bool) -> str:
    return "Yes" if value else "No"
