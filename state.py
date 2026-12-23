"""Small JSON store so the bot never posts the same course twice."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

STATE_FILE = Path(os.getenv("STATE_FILE", "state/seen.json"))
MAX_REJECT_AGE_DAYS = float(os.getenv("STATE_MAX_AGE_DAYS", "45"))


def load() -> dict:
    try:
        with STATE_FILE.open(encoding="utf-8") as handle:
            data = json.load(handle)
    except (FileNotFoundError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save(store: dict) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        json.dump(store, handle, ensure_ascii=False, separators=(",", ":"))
    tmp.replace(STATE_FILE)


def prune(store: dict) -> int:
    """Drop old rejected entries only. Posted entries are kept forever."""
    cutoff = time.time() - MAX_REJECT_AGE_DAYS * 86400
    stale = [
        key
        for key, value in store.items()
        if isinstance(value, dict)
        and value.get("status") != "posted"
        and float(value.get("ts") or 0) < cutoff
    ]
    for key in stale:
        del store[key]
    return len(stale)


def seen_urls(store: dict) -> set[str]:
    return {
        value["url"]
        for value in store.values()
        if isinstance(value, dict) and value.get("url")
    }


def remember(store: dict, key: str, url: str, status: str) -> None:
    store[key] = {"url": url, "status": status, "ts": time.time()}


def is_posted(store: dict, course_id: str) -> bool:
    entry = store.get(f"id:{course_id}")
    return bool(entry) and entry.get("status") == "posted"
