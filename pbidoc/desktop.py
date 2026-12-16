"""Find models open in Power BI Desktop and read them through TOM (read-only)."""
from __future__ import annotations

import ctypes
import os
import shutil
import sys
import tempfile
import time
from functools import cache
from ctypes import wintypes
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import psutil

from . import signin
from .diagnose import Query, diagnose
from .model import Column, Dependency, Hierarchy, Measure, Model, Relationship, RoleFilter, Table

_LOAD_TIMEOUT = 2400  # seconds; files of a few GB are slow to open
_IDLE_SECONDS = 20  # how long Desktop may do nothing before it is probably waiting for the user
_IDLE_CPU = 0.05  # share of one processor core
NEEDS_USER = "Waiting for you in Power BI Desktop"
UPLOAD_PREFIX = "pbidoc_"
OWNER_FILE = "owner.pid"


class DesktopError(Exception):
    """A problem the user can act on."""


@dataclass
class Instance:
    pid: int
    port: int
    title: str
    file: Path | None  # only known when Desktop was started by opening the file


def _window_title(pid: int) -> str:
    """Title of the process's first visible, titled top-level window."""
    user32 = ctypes.windll.user32
    titles: list[str] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(hwnd, _):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(hwnd):
            buffer = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(hwnd, buffer, 512)
            if buffer.value:
                titles.append(buffer.value)
                return False
        return True

    user32.EnumWindows(visit, 0)
    title = titles[0] if titles else ""
    return title.removesuffix(" - Power BI Desktop")


def _opened_file(args: list[str], title: str) -> Path | None:
    for arg in args[1:]:
        path = Path(arg)
        # The title check guards against a window that now shows a different file.
        if path.suffix.lower() in (".pbix", ".pbip") and path.is_file() and title.startswith(path.stem):
            return path
    return None


def _data_folder(engine: psutil.Process) -> Path:
    args = engine.cmdline()
    return Path(args[args.index("-s") + 1])


def _read_port(data_folder: Path) -> int:
    text = (data_folder / "msmdsrv.port.txt").read_text(encoding="utf-16-le")
    return int(text.strip("\ufeff\r\n "))


def find_instances() -> list[Instance]:
    """Running Desktop engines. Goes by live process, so leftover port files are ignored."""
    found = []
    for process in psutil.process_iter(["name"]):
        if (process.info["name"] or "").lower() != "msmdsrv.exe":
            continue
        try:
            parent = process.parent()
            if parent is None or parent.name().lower() != "pbidesktop.exe":
                continue  # for example, a SQL Server Analysis Services service
            port = _read_port(_data_folder(process))
            title = _window_title(parent.pid)
            found.append(Instance(parent.pid, port, title, _opened_file(parent.cmdline(), title)))
        except (psutil.Error, OSError, ValueError, IndexError):
            continue
    return sorted(found, key=lambda i: i.title.casefold())


def _find_desktop(path: Path) -> psutil.Process | None:
    """The Power BI Desktop process that was started to open this exact file."""
    wanted = os.path.normcase(path)
    for process in psutil.process_iter(["name"]):
        if (process.info["name"] or "").lower() == "pbidesktop.exe":
            try:
                if any(os.path.normcase(a) == wanted for a in process.cmdline()[1:]):
                    return process
            except psutil.Error:
                continue
    return None


def _close_desktop(process: psutil.Process, data_folder: Path | None) -> None:
    """End a Desktop session this tool started, and delete the engine's copy of the data."""
    try:
        family = [process, *process.children(recursive=True)]
    except psutil.Error:
        family = [process]
    for member in family:
        try:
            member.kill()
        except psutil.Error:
            pass
    psutil.wait_procs(family, timeout=15)
    if data_folder and data_folder.parent.name.startswith("AnalysisServicesWorkspace_"):
        shutil.rmtree(data_folder.parent, ignore_errors=True)


@contextmanager
def open_in_desktop(path: Path, timeout: int = _LOAD_TIMEOUT) -> Iterator[Instance]:
    """Open a temporary copy of a report in its own Desktop window, and close it afterwards.

    Desktop is ended without saving, so only pass a copy that nobody is editing.
    """
    path = path.resolve()
    deadline = time.monotonic() + timeout
    try:
        os.startfile(path)
    except OSError as error:
        raise DesktopError("Power BI Desktop could not be started. Check that it is installed.") from error
    desktop = data_folder = None
    try:
        while True:
            desktop = desktop or _find_desktop(path)
            try:
                engines = [c for c in desktop.children() if c.name().lower() == "msmdsrv.exe"] if desktop else []
                if engines:
                    data_folder = _data_folder(engines[0])
                    instance = Instance(desktop.pid, _read_port(data_folder), path.stem, path)
                    break
            except psutil.NoSuchProcess as error:
                raise DesktopError("Power BI Desktop closed before the file was read.") from error
            except (psutil.Error, OSError, ValueError, IndexError):
                pass  # still starting
            if time.monotonic() > deadline:
                raise DesktopError("Power BI Desktop did not start in time. Try again.")
            time.sleep(1)
        yield instance
    finally:
        desktop = desktop or _find_desktop(path)
        if desktop:
            _close_desktop(desktop, data_folder)


def _idle_watch(pid: int) -> Callable[[], bool | None]:
    """Returns a check for whether Desktop has been idle lately, or None if it is too soon to tell.

    Desktop does nothing while a message or sign-in window is open. A large file that
    is loading keeps the processor busy.
    """

    def used() -> float:
        total = 0.0
        for process in (psutil.Process(pid), *psutil.Process(pid).children(recursive=True)):
            try:
                times = process.cpu_times()
                total += times.user + times.system
            except psutil.Error:
                continue
        return total

    since, before = time.monotonic(), used()

    def check() -> bool | None:
        nonlocal since, before
        elapsed = time.monotonic() - since
        if elapsed < _IDLE_SECONDS:
            return None
        try:
            now = used()
        except psutil.Error as error:
            raise DesktopError("Power BI Desktop closed before the file was read.") from error
        idle = 0 <= now - before < elapsed * _IDLE_CPU
        since, before = time.monotonic(), now
        return idle

    return check


def close_abandoned() -> None:
    """Clean up after an app that was closed while it was processing a file."""
    for folder in Path(tempfile.gettempdir()).resolve().glob(f"{UPLOAD_PREFIX}*"):
        try:
            owner = psutil.Process(int((folder / OWNER_FILE).read_text()))
            if "python" in owner.name().lower():
                continue  # another copy of the app is still using it
        except (OSError, ValueError):
            continue  # not ours
        except psutil.NoSuchProcess:
            pass
        for report in [*folder.glob("*.pbix"), *folder.rglob("*.pbip")]:
            desktop = _find_desktop(report)
            if desktop:
                try:
                    engines = [c for c in desktop.children() if c.name().lower() == "msmdsrv.exe"]
                    data_folder = _data_folder(engines[0]) if engines else None
                except (psutil.Error, ValueError, IndexError):
                    data_folder = None
                _close_desktop(desktop, data_folder)
        shutil.rmtree(folder, ignore_errors=True)


def read_file(path: Path, progress: Callable[[str], None], timeout: int = _LOAD_TIMEOUT) -> Model:
    """Read the model in a saved report. Pass a temporary copy, not the user's own file."""
    progress("Starting Power BI Desktop")
    already_open = signin.open_sign_ins()
    with open_in_desktop(path, timeout) as instance:
        progress("Loading the model")
        is_idle = _idle_watch(instance.pid)

        def while_waiting() -> None:
            signin.dismiss(instance.pid, already_open)
            idle = is_idle()
            if idle is not None:
                progress(NEEDS_USER if idle else "Loading the model")

        try:
            return read_model(instance, timeout, progress, while_waiting)
        finally:
            signin.dismiss(instance.pid, already_open)  # or it would stay on screen after Desktop has gone


def _library_dirs(dll: str) -> list[Path]:
    program_files = [Path(os.environ[v]) for v in ("ProgramFiles", "ProgramFiles(x86)") if v in os.environ]
    dirs = [Path(os.environ["PBIDOC_TOM_DIR"])] if os.environ.get("PBIDOC_TOM_DIR") else []
    dirs += [p / n for p in program_files for n in ("Tabular Editor", "Tabular Editor 3", "DAX Studio", "DAX Studio/bin")]
    gac = Path(os.environ["WINDIR"]) / "Microsoft.NET/assembly/GAC_MSIL" / dll.removesuffix(".dll")
    dirs += sorted(gac.glob("v4.0_*"), reverse=True)
    return dirs


def _load_library(dll: str) -> None:
    import clr

    for folder in _library_dirs(dll):
        if (folder / dll).is_file():
            sys.path.append(str(folder))  # lets .NET find the library's own dependencies
            clr.AddReference(str(folder / dll))
            return
    raise DesktopError(
        f"{dll} was not found. Install Tabular Editor 2 and SQL Server Management Studio (or the "
        "Analysis Services client libraries), or set PBIDOC_TOM_DIR to the folder that holds it."
    )


@cache
def _load_dotnet() -> None:
    from pythonnet import load

    load("netfx")
    _load_library("Microsoft.AnalysisServices.Tabular.dll")
    _load_library("Microsoft.AnalysisServices.AdomdClient.dll")


def read_model(
    instance: Instance,
    wait_seconds: float = 60,
    progress: Callable[[str], None] = lambda stage: None,
    while_waiting: Callable[[], None] = lambda: None,
) -> Model:
    _load_dotnet()
    from Microsoft.AnalysisServices.Tabular import Server

    server = Server()
    server.Connect(f"Data Source=localhost:{instance.port}")
    try:
        deadline = time.monotonic() + wait_seconds
        while server.Databases.Count == 0:
            if time.monotonic() > deadline:
                raise DesktopError(
                    f"Power BI Desktop (port {instance.port}) has no model loaded yet. "
                    "If it is asking you to sign in, close that window. Otherwise wait until the report is open, then try again."
                )
            while_waiting()
            time.sleep(2)
            server.Refresh(True)
        database = server.Databases[0]
        model = _convert(database, instance.title or str(database.Name))
        with _open_query(instance.port, str(database.Name)) as query:
            model.dependencies = _read_dependencies(query)
            progress("Running health checks")
            model.diagnostics = diagnose(model, query)
        return model
    finally:
        server.Disconnect()


def _text(value) -> str:
    return "" if value is None else str(value)


def _convert(database, name: str) -> Model:
    source = database.Model
    model = Model(name=name, compatibility_level=int(database.CompatibilityLevel))
    for t in source.Tables:
        model.tables.append(_convert_table(t, _text(source.DefaultMode)))
    for r in source.Relationships:
        model.relationships.append(
            Relationship(
                from_table=r.FromTable.Name,
                from_column=r.FromColumn.Name,
                to_table=r.ToTable.Name,
                to_column=r.ToColumn.Name,
                cardinality=f"{r.FromCardinality} to {r.ToCardinality}",
                direction="Both" if _text(r.CrossFilteringBehavior) == "BothDirections" else "Single",
                active=bool(r.IsActive),
            )
        )
    for role in source.Roles:
        for permission in role.TablePermissions:
            if permission.FilterExpression:
                model.role_filters.append(
                    RoleFilter(role.Name, permission.Table.Name, _text(permission.FilterExpression))
                )
    return model


def _convert_table(t, default_mode: str) -> Table:
    kind, expression = default_mode, ""
    for partition in t.Partitions:
        source_type = _text(partition.SourceType)
        if source_type == "Calculated":
            kind, expression = "Calculated", _text(partition.Source.Expression)
        elif source_type == "CalculationGroup":
            kind = "Calculation group"
        elif _text(partition.Mode) != "Default":
            kind = _text(partition.Mode)
        break
    errors = [_text(p.ErrorMessage) for p in t.Partitions if p.ErrorMessage]
    table = Table(t.Name, kind, bool(t.IsHidden), _text(t.Description), expression, "; ".join(errors))
    for c in t.Columns:
        column_kind = _text(c.Type)
        if column_kind == "RowNumber":
            continue  # internal engine column
        related = c.RelatedColumnDetails
        table.columns.append(
            Column(
                table=t.Name,
                name=c.Name,
                kind=column_kind,
                data_type=_text(c.DataType),
                hidden=bool(c.IsHidden),
                format=_text(c.FormatString),
                summarize_by=_text(c.SummarizeBy),
                sort_by=c.SortByColumn.Name if c.SortByColumn is not None else "",
                group_by=[g.GroupingColumn.Name for g in related.GroupByColumns] if related is not None else [],
                description=_text(c.Description),
                expression=_text(c.Expression) if column_kind == "Calculated" else "",
                error=_text(c.ErrorMessage),
            )
        )
    for m in t.Measures:
        table.measures.append(
            Measure(
                table=t.Name,
                name=m.Name,
                expression=_text(m.Expression),
                data_type=_text(m.DataType),
                hidden=bool(m.IsHidden),
                format=_text(m.FormatString),
                folder=_text(m.DisplayFolder),
                description=_text(m.Description),
                error=_text(m.ErrorMessage),
            )
        )
    for h in t.Hierarchies:
        levels = sorted(h.Levels, key=lambda level: level.Ordinal)
        table.hierarchies.append(Hierarchy(t.Name, h.Name, [x.Column.Name for x in levels], bool(h.IsHidden)))
    return table


@contextmanager
def _open_query(port: int, database: str) -> Iterator[Query]:
    from Microsoft.AnalysisServices.AdomdClient import AdomdCommand, AdomdConnection

    connection = AdomdConnection(f"Data Source=localhost:{port};Initial Catalog={database}")
    connection.Open()

    def query(text: str, timeout: int) -> list[tuple]:
        command = AdomdCommand(text, connection)
        command.CommandTimeout = timeout
        reader = command.ExecuteReader()
        try:
            rows = []
            while reader.Read():
                rows.append(tuple(reader.GetValue(i) for i in range(reader.FieldCount)))
            return rows
        finally:
            reader.Close()

    try:
        yield query
    finally:
        connection.Close()


def _read_dependencies(query: Query) -> list[Dependency]:
    """Ask the engine itself which objects each DAX expression uses."""
    rows = query(
        "SELECT OBJECT_TYPE, [TABLE], OBJECT, REFERENCED_TABLE, REFERENCED_OBJECT "
        "FROM $SYSTEM.DISCOVER_CALC_DEPENDENCY",
        120,
    )
    return [Dependency(*map(_text, row)) for row in rows]
