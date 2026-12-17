"""Obunalarni JSON faylda saqlash (Railway volume: /app/data)."""

import json
import os
import uuid
from pathlib import Path

DATA_DIR = Path(os.getenv("DATA_DIR", "data"))
DATA_FILE = DATA_DIR / "subscriptions.json"


def _load() -> list[dict]:
    if not DATA_FILE.exists():
        return []
    try:
        return json.loads(DATA_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []


def _save(subs: list[dict]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = DATA_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(subs, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(DATA_FILE)


def all_subs() -> list[dict]:
    return _load()


def user_subs(user_id: int) -> list[dict]:
    return [s for s in _load() if s["user_id"] == user_id]


def add_sub(sub: dict) -> dict | None:
    """Bir xil reys ikki marta qo'shilmasin. Yangi bo'lsa obunani qaytaradi."""
    subs = _load()
    for s in subs:
        if s["user_id"] == sub["user_id"] and s["train_key"] == sub["train_key"] \
                and s["from_code"] == sub["from_code"] and s["to_code"] == sub["to_code"]:
            return None
    sub["id"] = uuid.uuid4().hex[:8]
    subs.append(sub)
    _save(subs)
    return sub


def remove_sub(sub_id: str, user_id: int | None = None) -> bool:
    subs = _load()
    new = [s for s in subs if not (s["id"] == sub_id and (user_id is None or s["user_id"] == user_id))]
    if len(new) == len(subs):
        return False
    _save(new)
    return True


def update_seats(sub_id: str, seats: int) -> None:
    subs = _load()
    for s in subs:
        if s["id"] == sub_id:
            s["last_seats"] = seats
    _save(subs)


def update_sub(sub_id: str, **fields) -> None:
    subs = _load()
    for s in subs:
        if s["id"] == sub_id:
            s.update(fields)
    _save(subs)
