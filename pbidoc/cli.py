"""Command line: list open models, or document one or all of them."""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

from .analyze import load_rules
from .desktop import DesktopError, Instance, find_instances, read_model
from .document import build_document
from .export_excel import export_excel
from .export_pdf import export_pdf
from .history import History
from .report import ReportError, read_report

_EXPORTERS = {"excel": (".xlsx", export_excel), "pdf": (".pdf", export_pdf)}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pbidoc", description="Document models open in Power BI Desktop.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="show the models that are open")
    app = commands.add_parser("app", help="open the app in your browser")
    app.add_argument("--share", action="store_true", help="let people on your network use it, with a password")
    app.add_argument("--port", type=int, default=8080, help="port to share on (default: 8080)")
    app.add_argument("--new-password", action="store_true", help="choose a new password for sharing")
    document = commands.add_parser("document", help="write Excel and PDF documentation")
    which = document.add_mutually_exclusive_group()
    which.add_argument("--port", type=int, help="document the model on this port (see 'list')")
    which.add_argument("--all", action="store_true", help="document every open model")
    document.add_argument("--report", type=Path, help="saved .pbix, .pbip or .Report folder to check for field usage")
    document.add_argument("--format", nargs="+", choices=list(_EXPORTERS), default=list(_EXPORTERS))
    document.add_argument("--output", type=Path, default=Path("output"), help="folder to write to (default: output)")
    document.add_argument("--rules", type=Path, help="JSON file that overrides the naming rules")
    return parser


def _describe(instance: Instance) -> str:
    return f"{instance.port}  {instance.title or '(loading)'}  {instance.file or ''}".rstrip()


def _choose(instances: list[Instance], port: int | None, everything: bool) -> list[Instance]:
    if not instances:
        raise DesktopError("No open models found. Open a report in Power BI Desktop first.")
    if port is not None:
        instances = [i for i in instances if i.port == port]
        if not instances:
            raise DesktopError(f"No open model on port {port}. Run 'list' to see the open ones.")
    if len(instances) > 1 and not everything:
        raise DesktopError(
            "More than one model is open. Choose one with --port, or use --all:\n  "
            + "\n  ".join(_describe(i) for i in instances)
        )
    return instances


def safe_file_name(name: str) -> str:
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .") or "model"


def _document(instance: Instance, args: argparse.Namespace, rules: dict, used_names: set[str]) -> None:
    model = read_model(instance)
    report_path = args.report or instance.file
    report = read_report(report_path) if report_path else None
    doc = build_document(model, report, rules, History())
    print(f"\n{model.name}")
    for label, value in doc.summary()[3:]:
        print(f"  {label}: {value}")
    if report is None:
        print("  Note: visuals were not checked. Add --report with the saved report file to include them.")

    name = safe_file_name(model.name)
    if name.casefold() in used_names:
        name += f" ({instance.port})"
    used_names.add(name.casefold())
    args.output.mkdir(parents=True, exist_ok=True)
    for choice in dict.fromkeys(args.format):
        suffix, export = _EXPORTERS[choice]
        path = args.output / f"{name} documentation{suffix}"
        try:
            export(doc, path)
        except PermissionError as error:
            raise DesktopError(f"Cannot write {path}. Close it if it is open in another program.") from error
        print(f"  Wrote {path}")


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = _parser().parse_args(argv)
    if args.command == "app":
        from .app import run

        return run(share=args.share, port=args.port, new_password=args.new_password)
    try:
        instances = find_instances()
        if args.command == "list":
            print("\n".join(_describe(i) for i in instances) or "No open models found.")
            return 0
        rules = load_rules(args.rules)
        chosen = _choose(instances, args.port, args.all)
        if args.report and len(chosen) > 1:
            raise DesktopError("--report applies to one model. Choose it with --port.")
        used_names: set[str] = set()
        for instance in chosen:
            _document(instance, args, rules, used_names)
        return 0
    except (DesktopError, ReportError, ValueError, OSError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
