"""The Wi-Fi catalogue (OPDS) runs as its own small server, apart from the app.

The app itself only listens on this computer. The catalogue has to be reachable from an e-reader on the same Wi-Fi, so
it is a second server that exposes nothing but the catalogue, only when the user turns it on, and only behind a secret
address (`/opds/<token>/`). Its settings are kept in `opds.json` in the data folder.
"""

import json
import os
import secrets
import socket
import threading
from pathlib import Path

import uvicorn

DEFAULT_PORT = 8061  # 8060 is the app; the reserved range for local servers is 8000-8099


def settings_file(data: Path) -> Path:
    return data / "opds.json"


def load(data: Path) -> dict:
    try:
        stored = json.loads(settings_file(data).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        stored = {}
    return {
        "enabled": bool(stored.get("enabled")),
        "port": int(stored.get("port") or DEFAULT_PORT),
        "token": stored.get("token") or "",
    }


def save(data: Path, settings: dict) -> None:
    path = settings_file(data)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # the token is a secret
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(settings, fh)
    tmp.replace(path)


def new_token() -> str:
    return secrets.token_urlsafe(16)


def lan_addresses() -> list[str]:
    """Names under which an e-reader can reach this computer: its Wi-Fi address, and its `.local` name."""
    found = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))  # nothing is sent: it only picks the interface of the default route
            found.append(s.getsockname()[0])
    except OSError:
        pass
    host = socket.gethostname().split(".")[0]
    if host:
        found.append(f"{host}.local")
    return [a for a in dict.fromkeys(found) if a and not a.startswith("127.") and a != "0.0.0.0"]


class Runner:
    """Starts and stops the catalogue server in a thread of the app."""

    def __init__(self) -> None:
        self.server: uvicorn.Server | None = None
        self.thread: threading.Thread | None = None
        self.port = 0
        self.error = ""

    @property
    def running(self) -> bool:
        return bool(self.thread and self.thread.is_alive() and self.server and self.server.started)

    def start(self, port: int) -> None:
        if self.thread and self.thread.is_alive():
            if self.port == port:
                return
            self.stop()
        from biblio.web.opds_app import app

        self.error = ""
        config = uvicorn.Config(app, host="0.0.0.0", port=port, log_level="warning")  # noqa: S104 - on purpose: Wi-Fi
        self.server = uvicorn.Server(config)
        self.port = port

        def run() -> None:
            try:
                self.server.run()  # type: ignore[union-attr]
            except (OSError, SystemExit) as exc:  # port already used...
                self.error = f"Le catalogue n'a pas pu démarrer sur le port {port} ({exc})."

        self.thread = threading.Thread(target=run, daemon=True, name="opds")
        self.thread.start()

    def stop(self) -> None:
        if self.server:
            self.server.should_exit = True
        if self.thread:
            self.thread.join(timeout=5)
        self.server = self.thread = None


runner = Runner()
