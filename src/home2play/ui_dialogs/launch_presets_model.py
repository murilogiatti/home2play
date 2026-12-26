"""Pure launch-option preset and DLL override transformation helpers (no Qt)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..launch_options import merge_winedlloverride, remove_winedlloverride
from ..launch_presets import apply_presets, parse_presets, parse_winedlloverrides
from ..standalone import merge_dll_overrides


@dataclass(frozen=True)
class InitialLaunchState:
    opts_now: str
    winedll_now: str
    dll_in_line: bool
    dll_arg: str | None
    parsed: dict[str, Any]


def normalize_initial_launch_options(
    kind: str,
    initial_opts: str,
    initial_winedll: str,
    *,
    mangohud_note: str,
    parsed_state: dict[str, Any],
) -> InitialLaunchState:
    """Normalize initial launch options and WINEDLLOVERRIDES for Steam/external vs Standalone."""
    opts_now = initial_opts or ""
    winedll_now = initial_winedll or ""
    dll_in_line = kind in ("steam", "external")
    dll_arg = None if dll_in_line else ""
    extracted_dll = str(parsed_state.get("winedll") or "").strip()
    if not dll_in_line and extracted_dll:
        winedll_now = merge_dll_overrides(winedll_now, extracted_dll) if winedll_now.strip() else extracted_dll
    if not dll_in_line:
        try:
            opts_now = apply_presets(opts_now, winedlloverrides="")
        except ValueError:
            pass
    if mangohud_note and parsed_state.get("mangohud"):
        try:
            opts_now = apply_presets(opts_now, mangohud=False, winedlloverrides=dll_arg)
        except ValueError:
            pass
    return InitialLaunchState(
        opts_now=opts_now,
        winedll_now=winedll_now,
        dll_in_line=dll_in_line,
        dll_arg=dll_arg,
        parsed=parsed_state,
    )


def normalize_dll_name(raw: str) -> str:
    """Normalize a user-entered DLL name, returning '' if invalid."""
    cleaned = raw.strip().removesuffix(".dll").removesuffix(".DLL")
    if not cleaned or any(ch in cleaned for ch in ("=", ";", " ", "\t")):
        return ""
    return cleaned


def add_dll_override_entry(current_overrides: str, raw_name: str, mode: str) -> tuple[str, bool]:
    """Return (updated_overrides, changed) after adding a DLL override entry."""
    cleaned = normalize_dll_name(raw_name)
    if not cleaned:
        return current_overrides, False
    return merge_winedlloverride(current_overrides, cleaned, mode or "n,b"), True


def remove_dll_override_entry(current_overrides: str, raw_name: str) -> tuple[str, bool]:
    """Remove named DLL override, or the last override when raw_name is empty."""
    cleaned = normalize_dll_name(raw_name)
    if cleaned:
        return remove_winedlloverride(current_overrides, cleaned), True
    entries = parse_winedlloverrides(current_overrides)
    if entries:
        return remove_winedlloverride(current_overrides, entries[-1][0]), False
    return current_overrides, False


def compute_updated_launch_line(
    current_raw: str,
    state: dict[str, object],
    previous: dict[str, object],
    *,
    mangohud_note: str,
    dll_arg: str | None,
) -> str | None:
    """Apply changed preset flags onto current_raw, returning None when unchanged or invalid."""
    changes = {key: value for key, value in state.items() if value != previous.get(key)}
    if not changes:
        return None
    if mangohud_note:
        changes["mangohud"] = False
    try:
        return apply_presets(current_raw, {**parse_presets(current_raw), **changes}, winedlloverrides=dll_arg)
    except ValueError:
        return None
