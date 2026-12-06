"""Turn the Wi-Fi catalogue (OPDS) on and off from the settings page (this API stays on the local server)."""

import os
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from biblio import opds_server

router = APIRouter(prefix="/api/opds")


def data_dir() -> Path:
    return Path(os.environ.get("BIBLIO_DATA", "data"))


def state() -> dict:
    s = opds_server.load(data_dir())
    running = opds_server.runner.running
    urls = [f"http://{a}:{s['port']}/opds/{s['token']}/" for a in opds_server.lan_addresses()] if s["token"] else []
    return {
        "enabled": s["enabled"],
        "running": running,
        "port": s["port"],
        "urls": urls if s["enabled"] else [],
        "error": opds_server.runner.error,
    }


def apply(settings: dict) -> None:
    if settings["enabled"]:
        opds_server.runner.start(settings["port"])
    else:
        opds_server.runner.stop()


def resume() -> None:
    """At the start of the app: the catalogue comes back if it was on."""
    settings = opds_server.load(data_dir())
    if settings["enabled"] and settings["token"]:
        apply(settings)


@router.get("")
def read() -> dict:
    return state()


class Change(BaseModel):
    enabled: bool
    new_token: bool = False
    port: int | None = Field(None, ge=1024, le=65535)


@router.put("")
def write(body: Change) -> dict:
    settings = opds_server.load(data_dir())
    if body.port:
        settings["port"] = body.port
    if body.enabled and (not settings["token"] or body.new_token):
        settings["token"] = opds_server.new_token()  # a new token ends every address given out before
    elif body.new_token:
        raise HTTPException(422, "Activez d'abord le catalogue.")
    settings["enabled"] = body.enabled
    opds_server.save(data_dir(), settings)
    apply(settings)
    return state()
