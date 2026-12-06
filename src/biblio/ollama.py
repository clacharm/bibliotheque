"""A small client for Ollama, the local model server (http://127.0.0.1:11434 unless OLLAMA_HOST says otherwise).

Only what the translation needs: is it running, which models are installed, one chat request, and pulling a model
with its progress. Nothing leaves the computer: the models run on it, for free.
"""

import json
import os
import threading

import httpx

TIMEOUT = 900.0  # a long paragraph on a slow machine, the model loading first


class OllamaError(Exception):
    """Something the user can act on (message in French, shown as is)."""


def base_url() -> str:
    host = os.environ.get("OLLAMA_HOST", "127.0.0.1:11434").strip()
    if not host.startswith(("http://", "https://")):
        host = "http://" + host
    return host.rstrip("/").replace("://0.0.0.0", "://127.0.0.1")


def _get(path: str, timeout: float = 3.0) -> dict:
    try:
        response = httpx.get(base_url() + path, timeout=timeout)
        response.raise_for_status()
    except httpx.HTTPError as exc:
        raise OllamaError("Ollama ne répond pas : lancez l'application Ollama.") from exc
    return response.json()


def version() -> str | None:
    """Ollama's version, or None when it is not running."""
    try:
        return _get("/api/version").get("version")
    except OllamaError:
        return None


def installed() -> list[dict]:
    """[{name, size (bytes)}] of the models already downloaded."""
    return [{"name": m["name"], "size": m.get("size", 0)} for m in _get("/api/tags").get("models", [])]


def same_model(a: str, b: str) -> bool:
    """Ollama adds ':latest' to a name given without a tag, and keeps the case of hf.co names as typed."""

    def norm(name: str) -> str:
        name = name.strip().lower()
        return name if ":" in name.rsplit("/", 1)[-1] else name + ":latest"

    return norm(a) == norm(b)


class Client:
    """One chat request at a time; `chat` returns (text, prompt tokens, answer tokens)."""

    def __init__(self, timeout: float = TIMEOUT) -> None:
        self.http = httpx.Client(base_url=base_url(), timeout=timeout)

    def chat(
        self, model: str, user: str, system: str | None = None, options: dict | None = None
    ) -> tuple[str, int, int]:
        messages = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": user}]
        body = {"model": model, "messages": messages, "stream": False, "keep_alive": "10m", "options": options or {}}
        try:
            response = self.http.post("/api/chat", json=body)
        except httpx.TimeoutException as exc:
            raise OllamaError("Ollama a mis trop de temps à répondre (paragraphe trop long ?).") from exc
        except httpx.HTTPError as exc:
            raise OllamaError("Ollama ne répond pas : lancez l'application Ollama.") from exc
        if response.status_code == 404:
            raise OllamaError(f"Le modèle « {model} » n'est pas installé dans Ollama : téléchargez-le d'abord.")
        if response.status_code >= 400:
            try:
                detail = response.json().get("error", response.text)
            except ValueError:
                detail = response.text
            raise OllamaError(f"Ollama a répondu une erreur ({response.status_code}) : {detail[:300]}")
        data = response.json()
        return data.get("message", {}).get("content", ""), data.get("prompt_eval_count", 0), data.get("eval_count", 0)


# ----------------------------------------------------------------------------------------------- pulling a model
PULLS: dict[str, dict] = {}  # model -> {status, total, completed, error, running}
_PULL_LOCK = threading.Lock()


def pull(model: str) -> dict:
    """Start downloading a model in the background (once); its progress is in PULLS[model]."""
    with _PULL_LOCK:
        if PULLS.get(model, {}).get("running"):
            return PULLS[model]
        PULLS[model] = {"running": True, "status": "démarrage", "total": 0, "completed": 0, "error": ""}
    threading.Thread(target=_pull, args=(model,), daemon=True).start()
    return PULLS[model]


def _pull(model: str) -> None:
    state = PULLS[model]
    try:
        with httpx.stream("POST", base_url() + "/api/pull", json={"model": model, "stream": True}, timeout=None) as r:
            for line in r.iter_lines():
                if not line.strip():
                    continue
                event = json.loads(line)
                if event.get("error"):
                    state["error"] = event["error"]
                    break
                state["status"] = event.get("status", state["status"])
                if event.get("total"):
                    state["total"], state["completed"] = event["total"], event.get("completed", 0)
    except httpx.HTTPError as exc:
        state["error"] = f"Ollama ne répond pas ({exc.__class__.__name__}) : lancez l'application Ollama."
    except ValueError:
        state["error"] = "Réponse illisible d'Ollama."
    finally:
        state["running"] = False
