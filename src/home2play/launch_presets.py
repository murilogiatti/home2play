"""Launch presets (MangoHud, wined3d, sync, GPU and compatibility switches).

Every preset is one UMU-Proton 11 (the default Proton) really reads: checked in its `proton` script,
its protonfixes, wineserver/win32u and the DXVK/VKD3D-Proton DLLs, and in Valve's Proton 11 README
("Runtime Config Options").

One place to read the presets out of a launch-options string, re-apply them after a change
and describe them; the single presets dialog and every caller go through here.
"""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .launch_options import apply_launch_presets

# Boolean presets, in the order the dialog and the summary show them.
FLAGS: tuple[str, ...] = (
    "mangohud",
    "wined3d",
    "no_fsync",
    "debug_log",
)
MANGOHUD_LEVELS = (1, 2, 3, 4)


@dataclass(frozen=True)
class Toggle:
    """An on/off preset that is just environment variables (exact tokens, so a custom value the
    user typed, e.g. PROTON_FSR4_UPGRADE=4.0.1, is left alone and the box shows off), or one entry
    of DXVK_CONFIG (`dxvk`), which shares one variable with the user's own entries."""

    key: str
    tokens: tuple[str, ...]
    section: str  # "gpu", "upscaler" or "compat"
    dxvk: str = ""
    # On by default: on unless one of these is in the options (turning it off writes them).
    off_tokens: tuple[str, ...] = ()


# Data, not code: one line per preset.
TOGGLES: tuple[Toggle, ...] = (
    # Performance: a shader cache per game (umu gives each game its own folder). On by default:
    # every rewrite writes =1, and the Standalone launcher and the Steam import add it unless =0.
    Toggle("local_shader_cache", ("PROTON_LOCAL_SHADER_CACHE=1",), "performance",
           off_tokens=("PROTON_LOCAL_SHADER_CACHE=0",)),
    # GPU
    Toggle("disable_nvapi", ("PROTON_DISABLE_NVAPI=1",), "gpu"),
    Toggle("hide_nvidia_gpu", ("PROTON_HIDE_NVIDIA_GPU=1",), "gpu"),
    Toggle("vendor_amd", (), "gpu", dxvk="dxgi.customVendorId=1002"),
    Toggle("descriptor_heap", ("VKD3D_CONFIG=descriptor_heap",), "gpu"),
    Toggle("hdr", ("PROTON_ENABLE_HDR=1", "DXVK_HDR=1"), "gpu"),
    # Compatibility
    Toggle("no_ntsync", ("PROTON_NO_NTSYNC=1",), "compat"),
    Toggle("wayland", ("PROTON_ENABLE_WAYLAND=1",), "compat"),
)
TOGGLE_TOKENS = frozenset(
    tok for toggle in TOGGLES for tok in (*toggle.tokens, *toggle.off_tokens)
) | frozenset({"ENABLE_HDR_WSI=1"})
# The GPU is always automatic (DXVK and VKD3D-Proton pick the dedicated GPU of a hybrid laptop):
# the removed "dedicated GPU" option's variables are cut out of saved lines, nothing else is touched.
_PRIME_RE = re.compile(
    r"(?:__NV_PRIME_RENDER_OFFLOAD|__GLX_VENDOR_LIBRARY_NAME|__VK_LAYER_NV_optimus|DRI_PRIME)=\S*\s*"
)
_ENV_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=\S*\s*")
_DXVK_MANAGED = frozenset(t.dxvk.split("=", 1)[0] for t in TOGGLES if t.dxvk)
_MANAGED_KEYS = ("DXVK_CONFIG",)
FLAGS = FLAGS + tuple(toggle.key for toggle in TOGGLES)
_DEFAULT_ON = frozenset(toggle.key for toggle in TOGGLES if toggle.off_tokens)


DLL_OVERRIDE_MODES: tuple[str, ...] = ("n,b", "b,n", "n", "b")
_VULKAN_LAYER_DIRS: tuple[Path, ...] = (
    Path("/usr/share/vulkan/implicit_layer.d"),
    Path("/usr/share/vulkan/explicit_layer.d"),
)


def has_hdr_wsi_layer() -> bool:
    """Return True when the vk-hdr-layer Vulkan WSI manifest is installed on the system."""
    xdg_data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    dirs = (
        *_VULKAN_LAYER_DIRS,
        xdg_data / "vulkan/implicit_layer.d",
        xdg_data / "vulkan/explicit_layer.d",
    )
    for folder in dirs:
        try:
            for entry in folder.iterdir():
                low = entry.name.lower()
                if low.endswith(".json") and ("hdr_wsi" in low or "vk_hdr_layer" in low):
                    return True
        except OSError:
            continue
    return False


def proton_supports_wayland(proton_name: str) -> bool:
    """UMU-Proton 11 ignores PROTON_ENABLE_WAYLAND; GE/CachyOS/EM/Steam Proton 10+ support it."""
    low = proton_name.strip().lower()
    if not low:
        return True
    if "umu-proton" in low or "umu_proton" in low:
        return False
    return True


def parse_winedlloverrides(raw: str) -> list[tuple[str, str]]:
    """Parse a WINEDLLOVERRIDES string into [(dll_name, mode), ...]."""
    out: list[tuple[str, str]] = []
    for part in raw.split(";"):
        chunk = part.strip()
        if not chunk:
            continue
        if "=" in chunk:
            names_part, mode = chunk.split("=", 1)
            mode = mode.strip()
            for dll in names_part.split(","):
                name = dll.strip()
                if name:
                    out.append((name, mode))
        else:
            out.append((chunk, "n,b"))
    return out


def _dxvk_entries(tokens: list[str]) -> list[str]:
    """The `key=value` entries of every DXVK_CONFIG in the options, in order."""
    entries: list[str] = []
    for tok in tokens:
        if tok.startswith("DXVK_CONFIG="):
            entries += [e.strip().replace(" ", "") for e in tok.split("=", 1)[1].split(";") if e.strip()]
    return entries


@dataclass(frozen=True)
class Need:
    """What a preset needs, checked against the GPU the game runs on and its Proton.

    vendor: another vendor hides the preset (nothing to say); everything else greys it out with
    the reason, so the user knows why and what would make it work.
    """

    vendor: str = ""
    proprietary_nvidia: bool = False
    min_nvidia: int = 0


NEEDS: dict[str, Need] = {
    "descriptor_heap": Need(vendor="nvidia", proprietary_nvidia=True, min_nvidia=595),
    "disable_nvapi": Need(vendor="nvidia"),
    "hide_nvidia_gpu": Need(vendor="nvidia"),
    "vendor_amd": Need(vendor="intel"),
}

OK, HIDE, OFF = "ok", "hide", "off"


def availability(key: str, gpu: Any, profile: Any) -> tuple[str, str]:
    """(OK, "") or (HIDE | OFF, reason) for a preset on the game's GPU (a hardware.Gpu).

    Reasons: "need_nvidia_driver" and "need_nvidia_595". Unknown hardware never blocks.
    """
    need = NEEDS.get(key)
    if need is None:
        return OK, ""
    if gpu is not None:
        if need.vendor and gpu.vendor != need.vendor:
            return HIDE, ""
        if need.proprietary_nvidia and gpu.driver != "nvidia":
            return OFF, "need_nvidia_driver"
        if need.min_nvidia and profile is not None and 0 < profile.nvidia_major < need.min_nvidia:
            return OFF, "need_nvidia_595"
    return OK, ""




def recommended_upscaler(gpu: Any) -> str:
    """OptiScaler backend for a GPU: DLSS on RTX, XeSS on Intel, FSR 3.1 elsewhere (cheap on
    weak GPUs such as the Steam Deck's; XeSS without Intel hardware costs more); unknown: auto."""
    if gpu is None:
        return "auto"
    if gpu.vendor == "nvidia" and gpu.generation == "rtx" and gpu.driver == "nvidia":
        return "dlss"
    if gpu.vendor == "intel":
        return "xess"
    return "fsr3"


def parse_presets(opts: str) -> dict[str, Any]:
    """Parse known preset flags and values from a LaunchOptions string."""
    try:
        tokens_list = shlex.split(opts) if opts.strip() else []
    except ValueError:
        tokens_list = opts.split()
    tokens_now = set(tokens_list)
    command_idx = tokens_list.index("%command%") if "%command%" in tokens_now else len(tokens_list)

    mh_level = 0
    mh_position = ""
    for tok in tokens_list:
        if tok.startswith("MANGOHUD_CONFIG="):
            val = tok.split("=", 1)[1]
            parts = [part.strip() for part in val.split(",") if part.strip()]
            parts_set = set(parts)
            if "horizontal" in parts_set and ("hud_compact" in parts_set or "position=top-center" in parts_set):
                mh_level = 2
            else:
                for part_s in parts:
                    for lv in MANGOHUD_LEVELS:
                        if part_s == f"preset={lv}":
                            mh_level = lv
                            break
            for part_s in parts:
                if part_s.startswith("position="):
                    mh_position = part_s.split("=", 1)[1].strip()

    winedll_from_tokens = ""
    dxvk = _dxvk_entries(tokens_list)
    for tok in tokens_list:
        key, _, value = tok.partition("=")
        if key == "WINEDLLOVERRIDES":
            winedll_from_tokens = value
    toggles = {
        toggle.key: (
            (toggle.dxvk in dxvk) if toggle.dxvk
            else not any(tok in tokens_now for tok in toggle.off_tokens) if toggle.off_tokens
            else all(tok in tokens_now for tok in toggle.tokens)
        )
        for toggle in TOGGLES
    }

    return {
        "tokens_list": tokens_list,
        "tokens_now": tokens_now,
        "mangohud": "MANGOHUD=1" in tokens_now or "mangohud" in tokens_list[:command_idx],
        "mh_level": mh_level,
        "mh_position": mh_position,
        "wined3d": "PROTON_USE_WINED3D=1" in tokens_now,
        "no_fsync": "PROTON_NO_FSYNC=1" in tokens_now,
        "debug_log": "UMU_LOG=1" in tokens_now or "PROTON_LOG=1" in tokens_now,
        "winedll": winedll_from_tokens,
        "dxvk_custom": [e for e in dxvk if e.partition("=")[0] not in _DXVK_MANAGED],
        **toggles,
    }


def apply_presets(
    opts: str,
    state: Mapping[str, Any] | None = None,
    *,
    winedlloverrides: str | None = None,
    **changes: Any,
) -> str:
    """Rewrite `opts` with the presets in `state` (default: the ones already in `opts`) plus `changes`.

    Custom options are preserved.
    """
    merged: dict[str, Any] = dict(parse_presets(opts) if state is None else state)
    merged.update(changes)

    def flag(key: str) -> bool:
        return bool(merged.get(key))

    level = merged.get("mh_level")

    def toggle_tokens(toggle: Toggle) -> tuple[str, ...]:
        if not toggle.off_tokens:
            return toggle.tokens if flag(toggle.key) else ()
        # On by default (also when missing from `state`), written out so Steam's Proton gets it too.
        return toggle.tokens if merged.get(toggle.key, True) else toggle.off_tokens

    extra = [tok for toggle in TOGGLES for tok in toggle_tokens(toggle)]
    if flag("hdr") and has_hdr_wsi_layer():
        extra.append("ENABLE_HDR_WSI=1")
    # One DXVK_CONFIG: the user's own entries (always from `opts`), then managed DXVK toggles.
    dxvk = list(parse_presets(opts)["dxvk_custom"])
    dxvk += [toggle.dxvk for toggle in TOGGLES if toggle.dxvk and flag(toggle.key)]
    if dxvk:
        extra.append("DXVK_CONFIG=" + ";".join(dxvk))
    return apply_launch_presets(
        opts,
        gamemode=None,
        mangohud=flag("mangohud"),
        wined3d=flag("wined3d"),
        no_fsync=flag("no_fsync"),
        winedlloverrides=winedlloverrides,
        mangohud_level=level if isinstance(level, int) and level in MANGOHUD_LEVELS else None,
        mangohud_position=str(merged.get("mh_position") or ""),
        debug_log=flag("debug_log"),
        extra_envs=extra,
        managed_tokens=TOGGLE_TOKENS,
        managed_keys=_MANAGED_KEYS,
    )


def active_flags(opts: str) -> list[str]:
    """Names (from FLAGS) of the presets turned on in `opts`, in display order.

    Default-on presets (the shader cache) are left out: every game has them, so naming them says nothing.
    """
    state = parse_presets(opts)
    return [key for key in FLAGS if state.get(key) and key not in _DEFAULT_ON]


def turned_off_defaults(opts: str) -> list[str]:
    """Names of the default-on presets turned off in `opts` (the only way such a game differs)."""
    state = parse_presets(opts)
    return [key for key in FLAGS if key in _DEFAULT_ON and not state.get(key)]
