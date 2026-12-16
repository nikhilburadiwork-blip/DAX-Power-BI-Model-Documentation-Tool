"""Local web app: upload a Power BI file, review its documentation, download it.

Uploads are read by Power BI Desktop on this computer. The app listens here only,
unless it is shared, and then everyone needs the password.
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
import tempfile
import threading
import uuid
import webbrowser
import zipfile
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path, PureWindowsPath

from flask import Flask, abort, jsonify, redirect, request, send_file, send_from_directory, session
from werkzeug.security import check_password_hash
from werkzeug.serving import make_server

from .analyze import DEFAULT_RULES
from .cli import _EXPORTERS, safe_file_name
from .desktop import NEEDS_USER, OWNER_FILE, UPLOAD_PREFIX, DesktopError, close_abandoned, read_file
from .document import Document, build_document
from .history import History
from .report import ReportError, read_report
from .sharing import GuessLimit, addresses, get_password_hash, is_port_free

_STATIC = Path(__file__).parent / "static"
_MOST_WAITING = 10  # files in the queue, so uploads cannot fill the disk
_KEEP = 30  # finished jobs held in memory for download
_GB = 1024**3
_MAX_UPLOAD = 3 * _GB
_SPARE_DISK = 2 * _GB  # left free for Windows and other programs
_MAX_UNZIPPED = 4 * _GB
_STAGES = ["Waiting for the previous file", "Checking the file", "Starting Power BI Desktop", "Loading the model",
           "Running health checks", "Building the documentation"]  # fmt: skip


@dataclass
class Job:
    owner: str = ""  # the visitor who uploaded the file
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


def _check_size(size: int) -> None:
    """Refuse a file that is over the limit, or that this computer's disk has no room to process."""
    if size > _MAX_UPLOAD:
        raise ValueError(f"That file is larger than the {_MAX_UPLOAD // _GB} GB limit.")
    # Receiving a file takes two copies for a moment, and then Desktop unpacks its own.
    needed = 3 * size + _SPARE_DISK
    free = shutil.disk_usage(tempfile.gettempdir()).free
    if free < needed:
        raise ValueError(f"The computer that runs this app needs about {needed / _GB:.1f} GB of free disk space "
                         f"for this file, and has {free / _GB:.1f} GB. Free some space, then try again.")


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
    temporary = f"{path.parent}{os.sep}"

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
            job.error = str(error).replace(temporary, "")  # visitors need not see this computer's folders
        except Exception as error:  # .NET errors arrive as their own types
            logging.exception("Could not process %s", path.name)
            job.error = f"The file could not be processed: {error}".replace(temporary, "")


def create_app(password_hash: str = "") -> Flask:
    """The app. With a password hash it can be shared: visitors sign in, and see only their own files."""
    app = Flask(__name__, static_folder=None)
    app.config.update(
        MAX_CONTENT_LENGTH=_MAX_UPLOAD,
        SECRET_KEY=secrets.token_hex(32),  # new each time, so everyone signs in again after a restart
        SESSION_COOKIE_NAME="pbidoc",
        SESSION_COOKIE_SAMESITE="Strict",
    )
    guesses = GuessLimit()
    jobs: dict[str, Job] = {}
    turn = threading.Lock()  # one Desktop session at a time

    def login_page(message: str = "", code: int = 200):
        page = (_STATIC / "login.html").read_text(encoding="utf-8")
        return page.replace("<!--message-->", message), code

    @app.before_request
    def check_visitor():
        if not password_hash:
            # Stops other websites from reaching the app through a disguised address.
            if request.host.rsplit(":", 1)[0] not in ("127.0.0.1", "localhost"):
                abort(403)
        elif "visitor" not in session and request.endpoint not in ("login", "static_file"):
            if request.path.startswith("/api/"):
                return jsonify(error="Please sign in again.", signIn=True), 401
            return login_page()
        return None

    @app.after_request
    def protect(response):
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        if request.endpoint != "static_file":
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST" and password_hash:
            address = request.remote_addr or ""
            if guesses.is_blocked(address):
                return login_page("Too many wrong passwords. Wait 5 minutes, then try again.", 429)
            if not check_password_hash(password_hash, request.form.get("password", "")):
                guesses.failed(address)
                return login_page("That password is not right.", 401)
            guesses.succeeded(address)
            session["visitor"] = uuid.uuid4().hex
        return redirect("/")

    def find_job(job_id: str) -> Job:
        job = jobs.get(job_id)
        if job is None or job.owner != session.get("visitor", ""):
            abort(404)
        return job

    @app.errorhandler(404)
    def not_found(_):
        return jsonify(error="That result is no longer available. Upload the file again."), 404

    @app.errorhandler(ValueError)
    def problem(error):
        return jsonify(error=str(error)), 400

    @app.errorhandler(413)
    def too_large(_):
        return jsonify(error=f"That file is larger than the {_MAX_UPLOAD // _GB} GB limit."), 413

    @app.get("/")
    def page():
        return send_from_directory(_STATIC, "index.html")

    @app.get("/static/<path:name>")
    def static_file(name):
        return send_from_directory(_STATIC, name)

    @app.get("/api/settings")
    def settings():
        return jsonify(rules=DEFAULT_RULES, shared=bool(password_hash))

    @app.get("/api/check")
    def check():
        """Asked before an upload, so a file that cannot be processed is not sent first."""
        _check_size(request.args.get("size", 0, int))
        return jsonify(ok=True)

    @app.post("/api/upload")
    def upload():
        if "X-Pbidoc" not in request.headers:  # other websites cannot send this header
            abort(403)
        if sum(not (j.document or j.error) for j in list(jobs.values())) >= _MOST_WAITING:
            raise ValueError("The app is busy with other files. Try again in a few minutes.")
        if (request.content_length or 0) <= _MAX_UPLOAD:  # larger ones get the 413 message
            _check_size(request.content_length or 0)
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
        job_id, job = uuid.uuid4().hex, Job(owner=session.get("visitor", ""))
        jobs[job_id] = job
        threading.Thread(target=_process, args=(job, folder, path, chosen, turn), daemon=True).start()
        return jsonify(job=job_id)

    @app.get("/api/jobs/<job_id>")
    def status(job_id):
        job = find_job(job_id)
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
        job = find_job(job_id)
        if job.document is None or kind not in _EXPORTERS:
            abort(404)
        suffix, export = _EXPORTERS[kind]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / f"document{suffix}"
            export(job.document, path)
            content = BytesIO(path.read_bytes())
        name = f"{safe_file_name(job.document.model.name)} documentation{suffix}"
        return send_file(content, as_attachment=True, download_name=name)

    return app


def run(open_browser: bool = True, share: bool = False, port: int = 8080, new_password: bool = False) -> int:
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    close_abandoned()
    if share:
        if not is_port_free(port):
            print(f"Port {port} is already in use. Close the other program, or choose another with --port.")
            return 1
        server = make_server("0.0.0.0", port, create_app(get_password_hash(new_password)), threaded=True)
        print("Power BI Model Documentation is shared on your network. Give people the password and an address:")
        for shared_address in addresses(port):
            print(f"  {shared_address}")
        print("Keep this computer on and signed in. Share only on a network you trust.")
    else:
        server = make_server("127.0.0.1", 0, create_app(), threaded=True)  # 0 picks a free port
    address = f"http://127.0.0.1:{server.server_port}"
    print(f"On this computer, open {address}")
    print("Close this window, or press Ctrl+C, to stop it.", flush=True)
    if open_browser:
        webbrowser.open(address)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0
