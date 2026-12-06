"""API keys, kept in one place: `secrets.toml` (never committed, readable by the owner only).

Environment variables win over the file, so a key can also be set for a single run.
Under Tauri this module is the one to swap for the macOS Keychain; nothing else reads keys directly.
"""

import json
import os
import tomllib
from pathlib import Path

# name -> (environment variable, where to get a free key)
KEYS: dict[str, tuple[str, str]] = {
    "comicvine": ("COMICVINE_API_KEY", "https://comicvine.gamespot.com/api/"),
    "googlebooks": ("GOOGLE_BOOKS_API_KEY", "https://developers.google.com/books/docs/v1/using#APIKey"),
    "openalex": ("OPENALEX_API_KEY", "https://openalex.org/settings/api"),
    "anthropic": ("ANTHROPIC_API_KEY", "https://console.anthropic.com/settings/keys"),  # paid: the AI helpers
}


def secrets_path() -> Path:
    return Path(os.environ.get("BIBLIO_SECRETS", "secrets.toml"))


def _from_file() -> dict[str, str]:
    path = secrets_path()
    if not path.exists():
        return {}
    data = tomllib.loads(path.read_text(encoding="utf-8")).get("keys", {})
    return {k: str(v) for k, v in data.items() if k in KEYS and v}


def load_keys() -> dict[str, str]:
    """Every key that is set, from the environment or the file."""
    stored = _from_file()
    found = {}
    for name, (env, _url) in KEYS.items():
        value = os.environ.get(env) or stored.get(name)
        if value:
            found[name] = value
    return found


def save_key(name: str, value: str | None) -> None:
    """Set (or clear, with None/empty) a key; the file is rewritten atomically with mode 600."""
    if name not in KEYS:
        raise KeyError(name)
    stored = _from_file()
    if value and value.strip():
        stored[name] = value.strip()
    else:
        stored.pop(name, None)
    path = secrets_path()
    lines = ["# API keys for the library tools. Keep this file private (it is ignored by git).", "[keys]"]
    lines += [f"{k} = {json.dumps(v)}" for k, v in sorted(stored.items())]  # JSON strings are valid TOML strings
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    tmp.replace(path)


def masked(value: str) -> str:
    return "…" + value[-4:] if len(value) > 8 else "…"
