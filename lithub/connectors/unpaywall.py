"""Unpaywall connector - real implementation, requires an email address.

Unpaywall asks every client to identify itself with an email; without one the
connector reports NotConfigured instead of pretending to work.
"""
from __future__ import annotations

from pathlib import Path

import requests

from .base import NotConfigured, RemoteError

BASE = "https://api.unpaywall.org/v2"


def _email_from_file(path: Path) -> str:
    if not path.is_file():
        raise NotConfigured(
            "unpaywall",
            f"create file {path} containing your email address (see README)")
    email = path.read_text(encoding="utf-8").strip().splitlines()[0]
    if "@" not in email:
        raise NotConfigured("unpaywall", f"{path} must contain a valid email")
    return email


def best_oa_location(doi: str, email_file: Path) -> dict:
    email = _email_from_file(email_file)
    try:
        r = requests.get(f"{BASE}/{doi}", params={"email": email}, timeout=25)
        if r.status_code == 404:
            raise RemoteError(f"unpaywall: doi not found: {doi}")
        r.raise_for_status()
        data = r.json()
    except RemoteError:
        raise
    except Exception as e:
        raise RemoteError(f"unpaywall query failed: {type(e).__name__}: {e}") from e
    loc = data.get("best_oa_location") or {}
    return {
        "is_oa": bool(data.get("is_oa")),
        "oa_url": loc.get("url_for_pdf") or loc.get("url"),
        "license": loc.get("license"),
        "version": loc.get("version"),
    }
