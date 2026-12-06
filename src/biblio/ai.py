"""Claude (Haiku) as a helper for the library: one small client, a cost estimate shown before every call, a spending log.

Nothing here writes to the library: each feature returns suggestions that the user reviews. Every call is announced
with an estimated cost (`estimate`), and the API routes refuse to run without the ceiling the user confirmed.
"""

import base64
import json
import math
import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path

import anthropic

MODEL = "claude-haiku-5-5"
# US dollars per million tokens, for prompts up to 100K tokens (Anthropic price list of October 2026)
PRICE_IN, PRICE_OUT = 0.10, 0.50
CHARS_PER_TOKEN = 3.0  # French text, rounded down so the estimate errs on the high side
IMAGE_TOKENS = 1900  # a page rendered at IMAGE_SIDE pixels on its long side
IMAGE_SIDE = 1400
OVERHEAD_TOKENS = 400  # instructions and schema sent with every request
TIMEOUT = 90.0
MIN_OUTPUT = 4096  # tokens: room for the model's short reasoning plus the answer
MAX_OUTPUT = 16384

SCHEMA_USAGE = """
CREATE TABLE IF NOT EXISTS ai_usage (
    at TEXT DEFAULT (datetime('now')), feature TEXT, input_tokens INTEGER, output_tokens INTEGER, usd REAL
);
"""


class AIError(Exception):
    """The request could not be made or the answer could not be used (message in French, shown as is)."""


@dataclass
class Cost:
    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def usd(self) -> float:
        return self.input_tokens * PRICE_IN / 1e6 + self.output_tokens * PRICE_OUT / 1e6

    def __add__(self, other: "Cost") -> "Cost":
        return Cost(self.input_tokens + other.input_tokens, self.output_tokens + other.output_tokens)

    def as_dict(self) -> dict:
        return {**asdict(self), "usd": round(self.usd, 6)}


def estimate(text_chars: int = 0, images: int = 0, output_tokens: int = 300, requests: int = 1) -> Cost:
    """What a call (or `requests` similar calls) is expected to cost, before it is made. Never below the real cost by much."""
    per_request = math.ceil(text_chars / CHARS_PER_TOKEN) + images * IMAGE_TOKENS
    return Cost(input_tokens=(per_request + OVERHEAD_TOKENS) * requests, output_tokens=output_tokens * requests)


def make_client(key: str) -> anthropic.Anthropic:  # replaced in tests
    return anthropic.Anthropic(api_key=key, timeout=TIMEOUT, max_retries=2)


def _create(client: anthropic.Anthropic, system: str, content: list[dict], schema: dict, max_tokens: int):
    try:
        return client.messages.create(
            model=MODEL,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": content}],
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": schema}},
        )
    except anthropic.AuthenticationError as exc:
        raise AIError("Clé Anthropic refusée : vérifiez-la dans Réglages.") from exc
    except anthropic.RateLimitError as exc:
        raise AIError("Trop de demandes envoyées à Anthropic : réessayez dans une minute.") from exc
    except anthropic.APIConnectionError as exc:
        raise AIError("Anthropic est injoignable : le réseau est-il connecté ?") from exc
    except anthropic.APIStatusError as exc:
        raise AIError(f"Anthropic a répondu une erreur ({exc.status_code}) : {exc.message}") from exc


def ask(key: str, system: str, content: list[dict], schema: dict, max_tokens: int = 1500) -> tuple[dict, Cost]:
    """One request answered as JSON that follows `schema`; returns the data and what it really cost.

    The model thinks a little before it answers and that counts in `max_tokens`: the limit never goes below
    MIN_OUTPUT, and an answer cut short is asked again once with a limit four times higher (only the tokens
    really used are billed, both attempts are counted in the cost).
    """
    if not key:
        raise AIError("Aucune clé Anthropic : ajoutez-la dans Réglages.")
    client = make_client(key)
    budget, total = max(max_tokens, MIN_OUTPUT), Cost()
    for _ in range(2):
        response = _create(client, system, content, schema, budget)
        total += Cost(response.usage.input_tokens, response.usage.output_tokens)
        if response.stop_reason != "max_tokens":
            break
        budget = min(budget * 4, MAX_OUTPUT)
    if response.stop_reason == "refusal":
        raise AIError("L'IA a refusé de répondre à cette demande.")
    if response.stop_reason == "max_tokens":
        raise AIError("La réponse de l'IA est restée incomplète, même avec plus de place : réessayez avec moins de pages ou de livres.")
    text = next((b.text for b in response.content if b.type == "text"), "")
    try:
        return json.loads(text), total
    except json.JSONDecodeError as exc:
        raise AIError("La réponse de l'IA n'est pas lisible : réessayez.") from exc


def text_block(text: str) -> dict:
    return {"type": "text", "text": text}


def image_block(jpeg: bytes) -> dict:
    return {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/jpeg", "data": base64.standard_b64encode(jpeg).decode()},
    }


def log_usage(manifest: Path, feature: str, cost: Cost) -> None:
    """Remember what was spent, to show the total in Réglages."""
    db = sqlite3.connect(manifest, timeout=60)
    try:
        db.executescript(SCHEMA_USAGE)
        db.execute(
            "INSERT INTO ai_usage(feature, input_tokens, output_tokens, usd) VALUES (?, ?, ?, ?)",
            (feature, cost.input_tokens, cost.output_tokens, cost.usd),
        )
        db.commit()
    finally:
        db.close()


def spent(manifest: Path) -> dict:
    db = sqlite3.connect(manifest, timeout=60)
    try:
        db.executescript(SCHEMA_USAGE)
        calls, usd = db.execute("SELECT count(*), coalesce(sum(usd), 0) FROM ai_usage").fetchone()
        month = db.execute(
            "SELECT coalesce(sum(usd), 0) FROM ai_usage WHERE at >= date('now', 'start of month')"
        ).fetchone()[0]
    finally:
        db.close()
    return {"calls": calls, "usd": round(usd, 4), "usd_this_month": round(month, 4)}
