"""Entry point of the standalone app: `bibliotheque-server serve --port N [--data DIR]`.

The Tauri window starts this program (a PyInstaller executable) on a free port and shows http://127.0.0.1:N/.
Everything the server writes goes to one per-user data folder instead of the project folder, so the app runs the
same wherever it is installed. A guard stops the server when the window disappears (crash, kill).
"""

import argparse
import os
import shutil
import signal
import sys
import threading
import time
from pathlib import Path

APP_NAME = "Bibliotheque"
EXTRA_PATH = (str(Path.home() / ".local" / "bin"), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin")  # a Finder/GNOME launch has a bare PATH


def default_data_dir() -> Path:
    home = Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / APP_NAME
    return Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share") / APP_NAME.lower()


def bundled_structure() -> Path | None:
    """structure.toml shipped with the app (PyInstaller bundle) or the one of the project folder (development)."""
    for base in (getattr(sys, "_MEIPASS", None), "."):
        if base and (Path(base) / "structure.toml").is_file():
            return Path(base) / "structure.toml"
    return None


def prepare(data: Path) -> None:
    """Create the data folder, give it its own structure.toml, and point every module at it."""
    data.mkdir(parents=True, exist_ok=True)
    structure = data / "structure.toml"
    if not structure.exists() and (default := bundled_structure()):
        shutil.copy2(default, structure)  # editable copy: the user's rules live with the user's data
    os.environ.update(
        BIBLIO_DATA=str(data),
        BIBLIO_DB=str(data / "library.db"),
        BIBLIO_STRUCTURE=str(structure),
        BIBLIO_SECRETS=str(data / "secrets.toml"),
    )
    os.environ["PATH"] = os.pathsep.join([os.environ.get("PATH", ""), *EXTRA_PATH])


def log_config(data: Path) -> dict:
    """uvicorn's logging, plus its warnings and errors (with their traceback) kept in <data>/logs/serveur.log.

    The window shows only « Internal Server Error »: the file says what went wrong, after the app has been closed."""
    import copy

    from uvicorn.config import LOGGING_CONFIG

    (data / "logs").mkdir(parents=True, exist_ok=True)
    config = copy.deepcopy(LOGGING_CONFIG)
    config["formatters"]["file"] = {"format": "%(asctime)s %(levelname)s %(name)s: %(message)s"}
    config["handlers"]["file"] = {
        "class": "logging.handlers.RotatingFileHandler",
        "filename": str(data / "logs" / "serveur.log"),
        "maxBytes": 1_000_000,
        "backupCount": 3,
        "encoding": "utf-8",
        "formatter": "file",
        "level": "WARNING",
    }
    config["loggers"]["uvicorn"]["handlers"].append("file")
    return config


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def watch_parent(interval: float = 1.0) -> None:
    """SIGTERM ourselves when the app (BIBLIO_PARENT_PID) or our launcher process is gone."""
    parent = os.getppid()
    try:
        app_pid = int(os.environ.get("BIBLIO_PARENT_PID", "0"))
    except ValueError:
        app_pid = 0
    watched = {p for p in (parent, app_pid) if p > 1}
    while watched:
        time.sleep(interval)
        if (parent > 1 and os.getppid() != parent) or not all(_alive(p) for p in watched):
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(10)
            os._exit(0)  # the server did not stop in time


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="start the local server")
    serve.add_argument("--port", type=int, required=True)
    serve.add_argument("--data", type=Path, default=None)
    args = parser.parse_args(argv)
    data_dir = args.data or Path(os.environ.get("BIBLIO_DATA") or default_data_dir())
    prepare(data_dir)
    threading.Thread(target=watch_parent, daemon=True).start()
    import uvicorn  # imported late: the environment above must be set before the app module reads it

    from biblio.web.app import app

    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning", log_config=log_config(data_dir))
    return 0


if __name__ == "__main__":
    sys.exit(main())
