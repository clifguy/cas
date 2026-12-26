"""Release fixed vocabulary, never results, and only on the owner's word."""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Any

from .custody import digest, encode, open_root, read_private, write_new
from .evidence import verify
from .experiments import REGISTRY
from .refusals import Reason, Refused
from .settings import check_signature, strict_json

_AUTHORIZATION_FIELDS = {"authorized_by", "authorized_at", "candidate_sha256"}


def _permitted(name: object) -> dict[str, Any]:
    """Build the whole export from source constants, so a run cannot reach it."""
    known = REGISTRY.get(name) if isinstance(name, str) else None
    if known is None:
        raise Refused(Reason.EXPORT_VOCABULARY)
    return {
        "format": 1,
        "experiment": known.name,
        "description": known.description,
        "metrics": list(known.metrics),
    }


def prepare(run: Path, folder: Path) -> None:
    """Write a candidate for the owner to read. Nothing leaves the output."""
    if verify(run) != "fresh":
        raise Refused(Reason.EXPORT_UNAUTHORIZED)
    root = open_root(run)
    try:
        manifest = strict_json(read_private(root, "manifest.json"))
    finally:
        os.close(root)
    candidate = encode(_permitted(manifest.get("experiment")))
    folder.mkdir(mode=0o700)
    write_new(folder / "candidate.json", candidate)


def release(folder: Path, destination: Path, now: datetime) -> None:
    """Write the reviewed candidate, provided it is still exactly that."""
    root = open_root(folder)
    try:
        candidate = read_private(root, "candidate.json")
        authorization = strict_json(read_private(root, "authorization.json"))
    finally:
        os.close(root)
    if set(authorization) != _AUTHORIZATION_FIELDS:
        raise Refused(Reason.APPROVAL_FIELDS)
    check_signature(authorization, "authorized_by", "authorized_at", now)
    if authorization["candidate_sha256"] != digest(candidate):
        raise Refused(Reason.EXPORT_UNAUTHORIZED)
    permitted = encode(_permitted(strict_json(candidate).get("experiment")))
    if candidate != permitted:
        raise Refused(Reason.EXPORT_VOCABULARY)
    write_new(destination, permitted)
