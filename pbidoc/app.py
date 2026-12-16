"""Local web app: upload a Power BI file, review its documentation, download it.

Uploads are read by Power BI Desktop on this computer, so the app listens here only.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import uuid
import webbrowser
import zipfile
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path, PureWindowsPath

from flask import Flask, abort, jsonify, request, send_file, send_from_directory
from werkzeug.serving import make_server

from .analyze import DEFAULT_RULES
from .cli import _EXPORTERS, safe_file_name
from .desktop import NEEDS_USER, OWNER_FILE, UPLOAD_PREFIX, DesktopError, close_abandoned, read_file
from .document import Document, build_document
from .history import History
from .report import ReportError, read_report

_STATIC = Path(__file__).parent / "static"
_KEEP = 10  # finished jobs held in memory for download
_MAX_UPLOAD = 1024**3
_MAX_UNZIPPED = 4 * 1024**3
_STAGES = ["Waiting for the previous file", "Checking the file", "Starting Power BI Desktop", "Loading the model",
           "Running health checks", "Building the documentation"]  # fmt: skip


@dataclass
class Job:
    stage: str = _STAGES[0]
    needs_user: bool = False
    error: str = ""
    document: Document | None = None


def _read_rules(sent: dict) -> dict:
    rules = dict(DEFAULT_RULES)
    for name, value in sent.items():
        if name not in rules:
            raise ValueError(f"Unknown naming rule: {name}")
        if isinstance(rules[name], list):
            rules[name] = [str(v).strip() for v in value if str(v).strip()]
        else:
            rules[name] = bool(value)
    return rules


def _unpack_project(archive: Path, folder: Path) -> Path:
    """Extract a zipped PBIP project and return its .pbip file."""
    try:
        with zipfile.ZipFile(archive) as z:
            if sum(i.file_size for i in z.infolist()) > _MAX_UNZIPPED:
                raise ReportError("The .zip file is too large once unpacked.")
            z.extractall(folder)
    except zipfile.BadZipFile as error:
        raise ReportError("That is not a readable .zip file.") from error
    projects = list(folder.rglob("*.pbip"))
    if len(projects) != 1:
        raise ReportError(f"The .zip must contain exactly one .pbip file. This one has {len(projects)}.")
    return projects[0]


def _process(job: Job, folder: tempfile.TemporaryDirectory, path: Path, rules: dict, turn: threading.Lock) -> None:
    def progress(stage: str) -> None:
        job.needs_user = stage == NEEDS_USER
        if not job.needs_user:
            job.stage = stage

    with folder, turn:
        try:
            progress("Checking the file")
            if path.suffix.lower() == ".zip":
                path = _unpack_project(path, Path(folder.name) / "project")
            report = read_report(path)  # first, because it catches bad files quickly
            model = read_file(path, progress)
            progress("Building the documentation")
            model.name = path.stem
            job.document = build_document(model, report, rules, History())
        except (DesktopError, ReportError, ValueError, OSError) as error:
            job.error = str(error)
        except Exception as error:  # .NET errors arrive as their own types
            logging.exception("Could not process %s", path.name)
            job.error = f"The file could not be processed: {error}"


def create_app() -> Flask:
    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = _MAX_UPLOAD
    jobs: dict[str, Job] = {}
    turn = threading.Lock()  # one Desktop session at a time

    @app.before_request
    def only_this_computer():
        # Stops other websites from reaching the app through a disguised address.
        if request.host.rsplit(":", 1)[0] not in ("127.0.0.1", "localhost"):
            abort(403)

    @app.errorhandler(ValueError)
    def problem(error):
        return jsonify(error=str(error)), 400

    @app.errorhandler(413)
    def too_large(_):
        return jsonify(error="That file is larger than the 1 GB limit."), 413

    @app.get("/")
    def page():
        return send_from_directory(_STATIC, "index.html")

    @app.get("/static/<path:name>")
    def static_file(name):
        return send_from_directory(_STATIC, name)

    @app.get("/api/rules")
    def rules():
        return jsonify(DEFAULT_RULES)

    @app.post("/api/upload")
    def upload():
        if "X-Pbidoc" not in request.headers:  # other websites cannot send this header
            abort(403)
        sent = request.files.get("file")
        name = PureWindowsPath(sent.filename or "").name if sent else ""
        suffix = PureWindowsPath(name).suffix.lower()
        if suffix not in (".pbix", ".zip"):
            raise ValueError("Choose a .pbix file, or a .zip of a PBIP project folder.")
        chosen = _read_rules(json.loads(request.form.get("rules", "{}")))
        folder = tempfile.TemporaryDirectory(prefix=UPLOAD_PREFIX, ignore_cleanup_errors=True)
        (Path(folder.name) / OWNER_FILE).write_text(str(os.getpid()))
        path = Path(folder.name).resolve() / f"{safe_file_name(PureWindowsPath(name).stem)}{suffix}"
        sent.save(path)

        finished = [k for k, j in jobs.items() if j.document or j.error]
        for old in finished[: max(0, len(jobs) - _KEEP + 1)]:
            del jobs[old]
        job_id, job = uuid.uuid4().hex, Job()
        jobs[job_id] = job
        threading.Thread(target=_process, args=(job, folder, path, chosen, turn), daemon=True).start()
        return jsonify(job=job_id)

    @app.get("/api/jobs/<job_id>")
    def status(job_id):
        job = jobs.get(job_id)
        if job is None:
            abort(404)
        result = None
        if job.document:
            result = {
                "summary": job.document.summary(),
                "sections": [
                    {"title": s.title, "headers": s.headers, "rows": s.rows, "note": s.note}
                    for s in job.document.sections()
                ],
            }
        stages = _STAGES if job.stage == _STAGES[0] else _STAGES[1:]
        return jsonify(stage=job.stage, stages=stages, needsUser=job.needs_user, error=job.error, result=result)

    @app.get("/api/download/<job_id>/<kind>")
    def download(job_id, kind):
        job = jobs.get(job_id)
        if job is None or job.document is None or kind not in _EXPORTERS:
            abort(404)
        suffix, export = _EXPORTERS[kind]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / f"document{suffix}"
            export(job.document, path)
            content = BytesIO(path.read_bytes())
        name = f"{safe_file_name(job.document.model.name)} documentation{suffix}"
        return send_file(content, as_attachment=True, download_name=name)

    return app


def run(open_browser: bool = True) -> int:
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    close_abandoned()
    server = make_server("127.0.0.1", 0, create_app(), threaded=True)  # 0 picks a free port
    address = f"http://127.0.0.1:{server.server_port}"
    print(f"Power BI Model Documentation is running at {address}")
    print("Close this window, or press Ctrl+C, to stop it.", flush=True)
    if open_browser:
        webbrowser.open(address)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0
