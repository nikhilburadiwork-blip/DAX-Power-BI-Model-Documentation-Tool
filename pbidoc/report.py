"""Find which model fields a saved report uses (.pbix, .pbip or .Report folder)."""
from __future__ import annotations

import json
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from .model import key

# 'Table name'[Field], Table[Field] or [Field], inside report-level measure DAX
_DAX_REFERENCE = re.compile(r"(?:'((?:[^']|'')+)'|([^\W\d]\w*))?\[([^\[\]]+)\]")


class ReportError(Exception):
    """A problem with the report file that the user can act on."""


@dataclass
class ReportUsage:
    path: Path
    pages: list[str] = field(default_factory=list)
    # (table, field) as written in the report -> places that use it
    fields: dict[tuple[str, str], set[str]] = field(default_factory=dict)
    hierarchies: dict[tuple[str, str], set[str]] = field(default_factory=dict)
    # [Field] references with no table, from report-level measures
    unqualified: dict[str, set[str]] = field(default_factory=dict)

    def places(self, table: str, name: str) -> set[str]:
        wanted = key(table, name)
        return {p for k, places in self.fields.items() if key(*k) == wanted for p in places}

    def hierarchy_places(self, table: str, name: str) -> set[str]:
        wanted = key(table, name)
        return {p for k, places in self.hierarchies.items() if key(*k) == wanted for p in places}


def read_report(path: Path) -> ReportUsage:
    files = _load_files(path)
    usage = ReportUsage(path)
    if "Layout" in files:
        _read_legacy(_parse(files["Layout"]), usage)
    elif "report.json" in files:
        _read_legacy(_parse(files["report.json"]), usage)
    elif any(name.startswith("definition/") for name in files):
        _read_pbir(files, usage)
    else:
        raise ReportError(f"No report layout found in {path}.")
    return usage


def _load_files(path: Path) -> dict[str, bytes]:
    """Report definition files, keyed by their path inside the report."""
    if not path.exists():
        raise ReportError(f"Report file not found: {path}")
    if path.suffix.lower() == ".pbix":
        try:
            with zipfile.ZipFile(path) as archive:
                names = [n for n in archive.namelist() if n == "Report/Layout" or n.startswith("Report/definition/")]
                return {n.removeprefix("Report/"): archive.read(n) for n in names}
        except zipfile.BadZipFile as error:
            raise ReportError(f"{path} is not a readable .pbix file.") from error
    if path.suffix.lower() == ".pbip":
        artifacts = json.loads(path.read_text(encoding="utf-8-sig")).get("artifacts", [])
        folders = [path.parent / a["report"]["path"] for a in artifacts if "report" in a]
        if not folders:
            raise ReportError(f"{path} does not point to a report.")
        path = folders[0]
    if not path.is_dir():
        raise ReportError(f"{path} is not a .pbix file, .pbip file or .Report folder.")
    found = [path / "report.json", *path.glob("definition/**/*.json")]
    return {f.relative_to(path).as_posix(): f.read_bytes() for f in found if f.is_file()}


def _parse(raw: bytes):
    utf16 = raw[:2] == b"\xff\xfe" or raw[1:2] == b"\x00"
    return json.loads(raw.decode("utf-16-le" if utf16 else "utf-8-sig").lstrip("\ufeff"))


def _unpack(value):
    """Legacy layouts store JSON inside JSON strings; return the parsed value if so."""
    if isinstance(value, str) and value[:1] in ("{", "["):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            pass
    return value


def _read_legacy(layout: dict, usage: ReportUsage) -> None:
    sections = layout.pop("sections", [])
    _walk(layout, {}, "Whole report", usage)
    for section in sections:
        page = section.get("displayName") or section.get("name", "Page")
        usage.pages.append(page)
        visuals = section.pop("visualContainers", [])
        _walk(section, {}, page, usage)
        for visual in visuals:
            config = _unpack(visual.get("config"))
            single = config.get("singleVisual", {}) if isinstance(config, dict) else {}
            _walk(visual, {}, f"{page} / {single.get('visualType', 'visual')}", usage)


def _read_pbir(files: dict[str, bytes], usage: ReportUsage) -> None:
    parsed = {name: _parse(raw) for name, raw in files.items() if name.endswith(".json")}
    pages = {
        name.split("/")[2]: data.get("displayName", name.split("/")[2])
        for name, data in parsed.items()
        if name.startswith("definition/pages/") and name.endswith("/page.json")
    }
    usage.pages.extend(pages.values())
    for name, data in parsed.items():
        parts = name.split("/")
        place = "Whole report"
        if name.startswith("definition/bookmarks/"):
            place = "Bookmark"
        elif name.startswith("definition/pages/") and len(parts) > 3:
            place = pages.get(parts[2], parts[2])
            if parts[-1] == "visual.json":
                place += f" / {data.get('visual', {}).get('visualType', 'visual')}"
        _walk(data, {}, place, usage)


def _source_table(expression, aliases: dict[str, str]) -> str | None:
    source = expression.get("SourceRef") if isinstance(expression, dict) else None
    if not isinstance(source, dict):
        return None
    return source.get("Entity") or aliases.get(source.get("Source"))


def _walk(node, aliases: dict[str, str], place: str, usage: ReportUsage) -> None:
    node = _unpack(node)
    if isinstance(node, list):
        for item in node:
            _walk(item, aliases, place, usage)
        return
    if not isinstance(node, dict):
        return
    if isinstance(node.get("From"), list):
        # Queries name their tables once, then refer to them by alias.
        aliases = aliases | {
            f["Name"]: f["Entity"] for f in node["From"] if isinstance(f, dict) and "Name" in f and "Entity" in f
        }
    if "Property" in node:  # column, measure, or date-hierarchy source
        table = _source_table(node.get("Expression"), aliases)
        if table:
            usage.fields.setdefault((table, node["Property"]), set()).add(place)
    if isinstance(node.get("Hierarchy"), str):
        table = _source_table(node.get("Expression"), aliases)
        if table:
            usage.hierarchies.setdefault((table, node["Hierarchy"]), set()).add(place)
    if isinstance(node.get("entities"), list):
        _read_report_measures(node["entities"], usage)
    for value in node.values():
        _walk(value, aliases, place, usage)


def _read_report_measures(entities: list, usage: ReportUsage) -> None:
    """Measures defined in the report itself, which can use model fields."""
    for entity in entities:
        for measure in entity.get("measures", []) if isinstance(entity, dict) else []:
            place = f"Report-level measure [{measure.get('name')}]"
            for quoted, plain, name in _DAX_REFERENCE.findall(str(measure.get("expression", ""))):
                table = quoted.replace("''", "'") or plain
                if table:
                    usage.fields.setdefault((table, name), set()).add(place)
                else:
                    usage.unqualified.setdefault(name.casefold(), set()).add(place)
