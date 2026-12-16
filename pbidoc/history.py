"""Remember each check, so later ones can show what changed. Kept in a file on this computer."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


@dataclass
class Run:
    when: datetime
    score: float | None
    status: str
    failed: int
    warnings: int
    rows: dict[str, int]  # by table


def default_path() -> Path:
    if os.environ.get("PBIDOC_HISTORY"):
        return Path(os.environ["PBIDOC_HISTORY"])
    return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "pbidoc" / "history.db"


class History:
    """Past runs by report name. Holds scores and row counts only, never data from the report."""

    def __init__(self, path: Path | None = None):
        self._path = path or default_path()

    def _connect(self) -> sqlite3.Connection:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self._path, timeout=10)
        connection.execute(
            "CREATE TABLE IF NOT EXISTS runs (id INTEGER PRIMARY KEY, model TEXT NOT NULL, at TEXT NOT NULL, "
            "score REAL, status TEXT NOT NULL, failed INTEGER NOT NULL, warnings INTEGER NOT NULL, rows TEXT NOT NULL)"
        )
        return connection

    def runs(self, model: str) -> list[Run]:
        """Newest first."""
        with closing(self._connect()) as connection:
            found = connection.execute(
                "SELECT at, score, status, failed, warnings, rows FROM runs WHERE model = ? ORDER BY id DESC",
                (model.casefold(),),
            ).fetchall()
        return [Run(datetime.fromisoformat(at), *rest, json.loads(rows)) for at, *rest, rows in found]

    def add(self, model: str, run: Run) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                "INSERT INTO runs (model, at, score, status, failed, warnings, rows) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (model.casefold(), run.when.isoformat(), run.score, run.status, run.failed, run.warnings,
                 json.dumps(run.rows)),
            )  # fmt: skip
