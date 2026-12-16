"""Assemble the content both exporters share, so Excel and PDF always agree."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .analyze import INDIRECT, UNUSED, USED, FieldUsage, NamingIssue, analyze_usage, check_naming, missing_fields
from .health import SEVERITIES, Finding, check_health
from .history import History, Run
from .model import Model, key
from .quality import FAILED, PASSED, WARNING, Quality, check_quality, floor_percent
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
    health: list[Finding]
    quality: Quality
    runs: list[Run]  # this check and earlier ones, newest first
    created: datetime

    @property
    def review(self) -> list[FieldUsage]:
        """Fields that look unused, largest first."""
        unused = [(k, u) for k, u in self.usage.items() if u.status != USED]
        return [u for _, u in sorted(unused, key=lambda pair: -self.model.diagnostics.sizes.get(pair[0], 0))]

    def size_kb(self, field) -> float | str:
        size = self.model.diagnostics.sizes.get(key(field.table, field.name))
        return "" if size is None else round(size / 1024, 1)

    @property
    def health_basis(self) -> str:
        found = self.model.diagnostics
        tested = f"{found.measures_run} measures were run once each, with no filters. " if found.measures_run else ""
        return (
            tested + "These checks find technical problems. They cannot tell whether a formula gives the right "
            "answer for your business. " + " ".join(found.notes)
        ).strip()

    @property
    def quality_basis(self) -> str:
        if self.quality.score is None:
            return "Data quality was not checked. " + " ".join(self.model.diagnostics.notes)
        return (
            f"Score: {self.quality.score:g} out of 100. Status: {self.quality.status}. Each table's score is the average "
            "of its checks, and the overall score is the average of the tables. Tables typed into the model are left out. "
            + " ".join(self.model.diagnostics.notes)
        ).strip()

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
            ("Data quality score", "Not checked" if self.quality.score is None else self.quality.score),
            ("Data status", self.quality.status),
            *((f"Health check: {s.lower()}s", sum(f.severity == s for f in self.health)) for s in SEVERITIES),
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
                "Health Check",
                ["Severity", "Area", "Item", "Problem", "Why it matters", "How to fix"],
                [(f.severity, f.area, f.item, f.problem, f.why, f.fix) for f in self.health],
                self.health_basis,
            ),
            Section(
                "Data Quality",
                ["Table", "Score", "Rows", "Rows last time", *_PARTS],
                [
                    (t.table, t.score, t.rows, "" if t.previous_rows is None else t.previous_rows,
                     *(f"{floor_percent(t.parts[p]):g}%" if p in t.parts else "Not applicable" for p in _PARTS))
                    for t in sorted(self.quality.tables, key=lambda t: t.score)
                ],
                self.quality_basis,
            ),
            Section(
                "Validation Results",
                ["Result", "Table", "Check", "Field", "Details"],
                [(c.result, c.table, c.check, c.field, c.details) for c in self.quality.checks],
                f"{self.quality.count(FAILED)} failed, {self.quality.count(WARNING)} warnings, "
                f"{self.quality.count(PASSED)} passed. Notes do not affect the status.",
            ),
            Section(
                "Quality History",
                ["Checked on", "Score", "Status", "Failed", "Warnings", "Total rows"],
                [
                    (f"{r.when:%Y-%m-%d %H:%M}", "Not checked" if r.score is None else r.score, r.status, r.failed,
                     r.warnings, sum(r.rows.values()))
                    for r in self.runs
                ],
                "One entry for each time a report with this name was checked on this computer.",
            ),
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
                ["Type", "Table", "Name", "Status", "Size (KB)", "Used by"],
                [
                    (u.type, u.field.table, u.field.name, u.status, self.size_kb(u.field), "\n".join(u.used_by))
                    for u in self.review
                ],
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


_PARTS = ["Completeness", "Uniqueness", "Date coverage", "Valid types", "Matching keys"]


def build_document(
    model: Model, report: ReportUsage | None, rules: dict, history: History | None = None
) -> Document:
    """Analyze a model. With a history, compare with the last check and record this one."""
    created = datetime.now()
    usage, missing = analyze_usage(model, report), missing_fields(model, report)
    runs = history.runs(model.name) if history else []
    quality = check_quality(model, usage, next((r for r in runs if r.rows), None))
    if history and quality.score is not None:
        loaded = {t.table: t.rows for t in quality.tables}
        loaded |= {c.table: 0 for c in quality.checks if c.table not in loaded}
        run = Run(created, quality.score, quality.status, quality.count(FAILED), quality.count(WARNING), loaded)
        history.add(model.name, run)
        runs.insert(0, run)
    return Document(
        model=model,
        report=report,
        usage=usage,
        naming=check_naming(model, rules),
        missing=missing,
        health=check_health(model, usage, missing),
        quality=quality,
        runs=runs,
        created=created,
    )


def yes_no(value: bool) -> str:
    return "Yes" if value else "No"
