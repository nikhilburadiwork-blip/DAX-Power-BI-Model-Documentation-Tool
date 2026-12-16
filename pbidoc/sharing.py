"""What sharing the app on a network needs: a password, a limit on guesses, and an address to give out."""
from __future__ import annotations

import getpass
import os
import socket
import time
from pathlib import Path

from werkzeug.security import generate_password_hash

SHORTEST_PASSWORD = 10
_MOST_FAILURES = 5
_LOCKED_SECONDS = 300


def _password_file() -> Path:
    if os.environ.get("PBIDOC_PASSWORD_FILE"):
        return Path(os.environ["PBIDOC_PASSWORD_FILE"])
    return Path(os.environ.get("LOCALAPPDATA", Path.home())) / "pbidoc" / "password.txt"


def get_password_hash(change: bool = False) -> str:
    """The saved password, scrambled so it cannot be read back. Asks for one the first time."""
    path = _password_file()
    if path.is_file() and not change:
        return path.read_text(encoding="utf-8").strip()
    print(f"Choose a password for people who will use the app, at least {SHORTEST_PASSWORD} characters.")
    print("Nothing is shown while you type.")
    while True:
        password = getpass.getpass("Password: ")
        if len(password) < SHORTEST_PASSWORD:
            print(f"That is too short. Use at least {SHORTEST_PASSWORD} characters.")
        elif getpass.getpass("Type it again: ") != password:
            print("Those did not match. Try again.")
        else:
            break
    hashed = generate_password_hash(password)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(hashed, encoding="utf-8")
    return hashed


class GuessLimit:
    """Blocks an address for a while after too many wrong passwords."""

    def __init__(self):
        self._failures: dict[str, list[float]] = {}

    def _recent(self, address: str) -> list[float]:
        since = time.monotonic() - _LOCKED_SECONDS
        return [t for t in self._failures.get(address, []) if t > since]

    def is_blocked(self, address: str) -> bool:
        return len(self._recent(address)) >= _MOST_FAILURES

    def failed(self, address: str) -> None:
        self._failures[address] = [*self._recent(address), time.monotonic()]

    def succeeded(self, address: str) -> None:
        self._failures.pop(address, None)


def is_port_free(port: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(1)
        return probe.connect_ex(("127.0.0.1", port)) != 0


def addresses(port: int) -> list[str]:
    """Addresses other people can try, the computer's name first."""
    name = socket.gethostname()
    numbers = {info[4][0] for info in socket.getaddrinfo(name, None, socket.AF_INET)}
    usable = sorted(n for n in numbers if not n.startswith(("127.", "169.254.")))
    return [f"http://{host}:{port}" for host in (name, *usable)]
