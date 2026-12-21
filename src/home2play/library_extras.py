"""Library comforts kept in the app settings: favorite games and home2play's own play time.

Keys are the Library row keys ("standalone:<dir>", "steam:<appid>", "external:..."). Steam keeps
its own play time for Steam shortcuts, so only games home2play starts itself are counted here.
"""

from __future__ import annotations

import json
import math
import time
from typing import Any, Protocol

FAVORITES_KEY = "library/favorites"
PLAYTIME_KEY = "library/playtime"
STATUS_KEY = "library/status"
NOTES_KEY = "library/notes"
MIN_SESSION_SECONDS = 10  # shorter runs are failed starts, not play
GAME_STATUSES: tuple[str, ...] = ("", "playing", "completed", "backlog", "paused")
_VALID_STATUSES = frozenset(GAME_STATUSES)
MAX_NOTE_CHARS = 2000


class _Settings(Protocol):
    def value(self, key: str, default: Any = ...) -> Any: ...
    def setValue(self, key: str, value: Any) -> None: ...  # noqa: N802 (Qt name)


def _string_list(raw: object) -> list[str]:
    # QSettings hands back a one-item list as a plain string.
    if isinstance(raw, (list, tuple)):
        return [str(x) for x in raw if x]
    return [str(raw)] if raw else []


def _json_str_dict(settings: _Settings, key: str) -> dict[str, str]:
    try:
        data = json.loads(str(settings.value(key, "") or "{}"))
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}


def favorites(settings: _Settings) -> set[str]:
    return set(_string_list(settings.value(FAVORITES_KEY, [])))


def toggle_favorite(settings: _Settings, key: str) -> bool:
    """Flip key in the favorites; True when it is a favorite now."""
    favs = favorites(settings)
    now_favorite = key not in favs
    if now_favorite:
        favs.add(key)
    else:
        favs.discard(key)
    settings.setValue(FAVORITES_KEY, sorted(favs))
    return now_favorite


def status_table(settings: _Settings) -> dict[str, str]:
    """Every game's status ("playing", "completed", "backlog", "paused")."""
    return {k: v for k, v in _json_str_dict(settings, STATUS_KEY).items() if v in _VALID_STATUSES and v}


def game_status(
    settings: _Settings, key: str, table: dict[str, str] | None = None,
) -> str:
    return (status_table(settings) if table is None else table).get(key, "")


def set_game_status(settings: _Settings, key: str, status: str) -> str:
    """Persist status for key ("" clears it). Returns the normalized status."""
    norm = status.strip().lower()
    if norm not in _VALID_STATUSES:
        raise ValueError(f"Unknown game status: {status!r}")
    table = status_table(settings)
    if norm:
        table[key] = norm
    else:
        table.pop(key, None)
    settings.setValue(STATUS_KEY, json.dumps(table, separators=(",", ":")))
    return norm


def notes_table(settings: _Settings) -> dict[str, str]:
    """Every game's personal note, kept in app settings rather than the game folder."""
    return {k: v[:MAX_NOTE_CHARS] for k, v in _json_str_dict(settings, NOTES_KEY).items() if v.strip()}


def game_note(
    settings: _Settings, key: str, table: dict[str, str] | None = None,
) -> str:
    return (notes_table(settings) if table is None else table).get(key, "")


def set_game_note(settings: _Settings, key: str, note: str) -> str:
    """Persist a personal note for key (blank clears it). Returns the stored text."""
    cleaned = note.strip()[:MAX_NOTE_CHARS]
    table = notes_table(settings)
    if cleaned:
        table[key] = cleaned
    else:
        table.pop(key, None)
    settings.setValue(NOTES_KEY, json.dumps(table, ensure_ascii=False, separators=(",", ":")))
    return cleaned


def playtime_table(settings: _Settings) -> dict[str, list[float]]:
    """Every game's [total seconds, last played]: read it once to show many games."""
    try:
        data = json.loads(str(settings.value(PLAYTIME_KEY, "") or "{}"))
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, list[float]] = {}
    for key, row in data.items():
        if not isinstance(row, list) or len(row) != 2 or not all(type(x) in (int, float) for x in row):
            continue
        try:
            values = [float(x) for x in row]
        except OverflowError:
            continue
        if all(map(math.isfinite, values)):
            out[str(key)] = values
    return out


def add_session(settings: _Settings, key: str, seconds: float, ended_at: float | None = None) -> None:
    """Add one play session to key's total (sessions under MIN_SESSION_SECONDS are ignored)."""
    if seconds < MIN_SESSION_SECONDS:
        return
    table = playtime_table(settings)
    total, _last = table.get(key, [0.0, 0.0])
    table[key] = [total + seconds, ended_at if ended_at is not None else time.time()]
    settings.setValue(PLAYTIME_KEY, json.dumps(table, separators=(",", ":")))


def playtime(
    settings: _Settings, key: str, table: dict[str, list[float]] | None = None,
) -> tuple[float, float]:
    """(total seconds, last played as a Unix time); (0, 0) when never played from home2play."""
    total, last = (playtime_table(settings) if table is None else table).get(key, [0.0, 0.0])
    return total, last


def format_duration(seconds: float) -> str:
    minutes = int(seconds // 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes:02d} min" if hours else f"{minutes} min"
