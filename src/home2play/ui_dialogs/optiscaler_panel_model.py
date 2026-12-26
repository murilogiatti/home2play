"""Pure state-mapping model for the OptiScaler panel (no Qt)."""

from __future__ import annotations

from dataclasses import dataclass

from ..optiscaler import OptiScalerState


def normalize_fg_mode(raw: str | None) -> str:
    val = (raw or "auto").strip() or "auto"
    return "auto" if val == "default" else val


@dataclass(frozen=True)
class OptiScalerPanelView:
    """Declarative view state computed from an OptiScaler inspection result."""

    kind: str  # "unsupported" | "incomplete" | "installed" | "not_installed"
    unsupported_no_upscaler: bool = False
    needs_repair: bool = False
    proxy_dll: str = ""
    backend: str = ""
    version: str = "-"
    fg_mode: str = "auto"
    spoof_mode: str = "auto"
    overlay_menu: bool = True
    recommended_proxy: str = ""
    show_options: bool = True
    can_install: bool = True
    can_remove: bool = False


def build_optiscaler_panel_view(
    state: object,
    *,
    recommended: str = "",
    compatible: bool = True,
    tier: str = "verified",
) -> OptiScalerPanelView:
    """Map inspection state into widget visibility, selection targets and button states."""
    if state is None and not compatible:
        return OptiScalerPanelView(
            kind="unsupported",
            unsupported_no_upscaler=(tier == "no_upscaler"),
            show_options=False,
            can_install=False,
            can_remove=False,
        )
    if isinstance(state, OptiScalerState) and not state.complete:
        return OptiScalerPanelView(
            kind="incomplete",
            show_options=True,
            can_install=True,
            can_remove=True,
        )
    if isinstance(state, OptiScalerState):
        return OptiScalerPanelView(
            kind="installed",
            needs_repair=bool(state.needs_repair),
            proxy_dll=recommended if state.needs_repair else state.proxy_dll,
            backend=state.backend,
            version=state.version or "-",
            fg_mode=normalize_fg_mode(getattr(state, "fg_mode", "auto")),
            spoof_mode=getattr(state, "spoof_mode", "auto") or "auto",
            overlay_menu=bool(getattr(state, "overlay_menu", True)),
            recommended_proxy=recommended,
            show_options=True,
            can_install=True,
            can_remove=True,
        )
    return OptiScalerPanelView(
        kind="not_installed",
        recommended_proxy=recommended,
        show_options=True,
        can_install=True,
        can_remove=False,
    )
