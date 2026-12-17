"""Main-window actions about the system itself: diagnostics, sandboxed Steam access, removing home2play."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QInputDialog,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from . import __app_name__
from .app_paths import env
from .i18n import tr
from .ui_cards import (
    PlainMessageBox,
    _dialog_parent,
)

if TYPE_CHECKING:
    from .settings_transfer import ImportPreview
    from .ui import MainWindow


def copy_diagnostics(win: MainWindow) -> None:
    """Run the --doctor checks in the background and put the text report on the clipboard."""
    from .doctor import collect_report, shareable_text

    win.btn_copy_diag.setEnabled(False)

    def _done(_ok: bool, text: str) -> None:
        win.btn_copy_diag.setEnabled(True)
        if win._closing_pending:
            return
        QApplication.clipboard().setText(text)
        win.status_label.setText(tr("maint.copy_diagnostics_done"))

    def _err(err: str) -> None:
        win.btn_copy_diag.setEnabled(True)
        if not win._closing_pending:
            PlainMessageBox.warning(_dialog_parent(win), __app_name__, err)

    win._run_pkexec(lambda: (True, shareable_text(collect_report())), on_result=_done, on_error=_err)


def offer_steam_sandbox_access(win: MainWindow, steam_root: Path, folders: list[Path]) -> None:
    """Flatpak Steam cannot open these game folders: offer the fix once per folder."""
    from .steam_paths import STEAM_FLATPAK, steam_variant
    from .steam_sandbox import grant_flatpak_access

    raw = win.settings.value("steam_sandbox/asked", [])
    # QSettings hands back a one-item list as a plain string.
    asked = {str(p) for p in raw if p} if isinstance(raw, (list, tuple)) else ({str(raw)} if raw else set())
    new = [p for p in folders if str(p) not in asked]
    if not new or getattr(win, "_sandbox_prompt_open", False):
        return
    win.settings.setValue("steam_sandbox/asked", sorted(asked | {str(p) for p in new}))
    listing = "\n".join(f"• {p}" for p in new)
    if steam_variant(steam_root) != STEAM_FLATPAK:
        return
    win._sandbox_prompt_open = True
    try:
        ans = PlainMessageBox.question(
            _dialog_parent(win), __app_name__, tr("steam_sandbox.flatpak_body", folders=listing),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
    finally:
        win._sandbox_prompt_open = False
    if ans != QMessageBox.StandardButton.Yes:
        return

    def _grant() -> tuple[bool, str]:
        import shlex

        from .system_changes import KIND_FLATPAK_ACCESS, record_change

        ok, out = grant_flatpak_access(new)
        if ok:
            for folder in new:
                record_change(
                    KIND_FLATPAK_ACCESS, str(folder),
                    f"flatpak override --user --nofilesystem={shlex.quote(str(folder))} com.valvesoftware.Steam",
                    needs_root=False, detail="Flatpak Steam can open this game folder",
                )
        return ok, out

    def _done(ok: bool, out: str) -> None:
        if win._closing_pending:
            return
        if ok:
            win.notify(tr("steam_sandbox.granted"), "success")
        else:
            PlainMessageBox.warning(_dialog_parent(win), __app_name__, tr("steam_sandbox.failed", err=out))

    win._run_pkexec(_grant, on_result=_done, on_error=lambda err: _done(False, err))


def remove_everything(win: MainWindow) -> None:
    """Remove the runtimes, settings, caches and recorded system changes, then quit."""
    from . import remove_all as ra
    from .ui_dialogs.remove_all_dialog import RemoveAllDialog

    if win._busy_count or win._play._runs:  # another operation, or a game is running
        PlainMessageBox.information(_dialog_parent(win), __app_name__, tr("remove_all.busy"))
        return
    parts = ra.plan()
    if not parts:
        PlainMessageBox.information(_dialog_parent(win), __app_name__, tr("remove_all.nothing"))
        return
    games = len(getattr(win, "_standalone_games", []) or [])
    kept = [str(p) for p in ra.unknown_data_entries()]
    dlg = RemoveAllDialog(parts, games, kept, _dialog_parent(win))
    if dlg.exec() != RemoveAllDialog.DialogCode.Accepted:
        return
    chosen = dlg.chosen()
    quits = any(p.key == ra.APP_DATA for p in chosen)
    win._begin_busy()

    def _job() -> tuple[bool, str]:
        res = ra.execute(chosen)
        lines = [tr("remove_all.done", count=len(res.removed))]
        if res.errors:
            lines.append(tr("remove_all.errors", errors="\n".join(res.errors[:10])))
        if res.root_commands:
            lines.append(tr("remove_all.root_commands", cmds="\n".join(res.root_commands)))
        appimage = ra.running_appimage_hint()
        if appimage and quits:
            lines.append(tr("remove_all.delete_appimage", path=appimage))
        return not res.errors, "\n\n".join(lines)

    def _done(ok: bool, text: str) -> None:
        win._end_busy()
        show = PlainMessageBox.information if ok else PlainMessageBox.warning
        show(_dialog_parent(win), __app_name__, text)
        if quits:
            # Settings were removed: leave without QSettings writing them back on the way out.
            from .ui import exit_now

            exit_now(0)
        win._refresh_shortcuts()

    def _err(err: str) -> None:
        win._end_busy()
        PlainMessageBox.critical(_dialog_parent(win), __app_name__, err)

    win._run_pkexec(_job, on_result=_done, on_error=_err)


def set_steamgriddb_key(win: MainWindow) -> None:
    """Ask for the user's SteamGridDB API key (empty removes it)."""
    from .steamgriddb import api_key, save_api_key

    text, ok = QInputDialog.getText(
        _dialog_parent(win), __app_name__, tr("sgdb.prompt"), QLineEdit.EchoMode.Password, api_key()
    )
    if not ok:
        return
    try:
        save_api_key(text)
    except OSError as exc:
        PlainMessageBox.warning(_dialog_parent(win), __app_name__, str(exc))
        return
    win.status_label.setText(tr("sgdb.saved") if text.strip() else tr("sgdb.removed"))
    from .ui_pages import update_sgdb_state

    update_sgdb_state(win)


def _transfer_dialog_options() -> QFileDialog.Option:
    from .steam_paths import is_gamescope_session

    return QFileDialog.Option.DontUseNativeDialog if is_gamescope_session() else QFileDialog.Option(0)


def _transfer_blocked(win: MainWindow) -> bool:
    if win._busy_count or win._play._runs:
        PlainMessageBox.information(_dialog_parent(win), __app_name__, tr("transfer.busy"))
        return True
    return False


def export_settings_file(win: MainWindow) -> None:
    """Save the portable settings (see settings_transfer) to a ZIP the user picks."""
    from .settings_transfer import SettingsTransferError, export_settings

    start = str(Path.home() / f"{__app_name__}-settings-{datetime.now():%Y-%m-%d}.zip")
    picked, _ = QFileDialog.getSaveFileName(
        _dialog_parent(win), tr("transfer.export_title"), start, tr("transfer.filter"),
        options=_transfer_dialog_options(),
    )
    if not picked:
        return
    path = Path(picked)
    if path.suffix.lower() != ".zip":
        path = path.with_name(path.name + ".zip")
    win.settings.sync()  # the file on disk must hold what the window knows
    try:
        export_settings(path)
    except (OSError, SettingsTransferError) as exc:
        PlainMessageBox.warning(_dialog_parent(win), __app_name__, str(exc))
        return
    win.notify(tr("transfer.exported", path=path), "success")


def confirm_import(parent: QWidget | None, info: ImportPreview) -> bool:
    """What an import would do, as facts and warning strips instead of one wall of text."""
    from .ui_cards import clamp_dialog_size
    from .ui_kit import label as kit_label

    dlg = QDialog(parent)
    dlg.setWindowTitle(tr("transfer.import_title"))
    clamp_dialog_size(dlg, 600, 420, parent)
    lay = QVBoxLayout(dlg)
    lay.setSpacing(10)
    lay.addWidget(kit_label(tr("transfer.preview_title"), "H2", wrap=True))
    made = tr("transfer.preview_made", version=info.app_version, date=info.created_at)
    lay.addWidget(kit_label(made, "MutedText", wrap=True))
    facts = QFormLayout()
    facts.setHorizontalSpacing(16)
    for name, value in (
        (tr("transfer.fact_settings"), str(info.settings_keys)),
        (tr("transfer.fact_libraries"), str(len(info.libraries))),
        (tr("transfer.fact_covers"), str(info.covers)),
        (tr("transfer.fact_presets"), tr("transfer.yes") if info.has_presets else tr("transfer.no")),
    ):
        facts.addRow(kit_label(name, "MutedText"), kit_label(value))
    lay.addLayout(facts)

    def strip(text: str, items: list[str] | None = None, *, warn: bool = False) -> None:
        box = QFrame()
        box.setObjectName("BannerWarn" if warn else "BannerOk")
        inner = QVBoxLayout(box)
        inner.setContentsMargins(14, 10, 14, 10)
        inner.setSpacing(4)
        inner.addWidget(kit_label(text, "Sub", wrap=True))
        for item in items or []:
            inner.addWidget(kit_label(f"• {item}", "", wrap=True))
        lay.addWidget(box)

    if info.home_changed:
        strip(tr("transfer.warn_home", old=info.source_home, new=Path.home()))
    if info.missing_paths:
        strip(tr("transfer.warn_missing"), list(info.missing_paths[:15]))
    if info.launch_options:
        shown = list(info.launch_options)
        if info.launch_more:
            shown.append(tr("transfer.preview_more", count=info.launch_more))
        strip(tr("transfer.warn_launch"), shown, warn=True)
    if info.safety_off:
        strip(tr("transfer.warn_safety", keys=", ".join(info.safety_off)), warn=True)
    lay.addWidget(kit_label(tr("transfer.foot"), "MutedText", wrap=True))
    lay.addStretch(1)
    btn_import = QPushButton(tr("transfer.btn_import"))
    btn_import.setObjectName("primaryBtn")
    btn_cancel = QPushButton(tr("install.btn_cancel"))
    btn_cancel.setDefault(True)  # No is the default for anything that rewrites settings
    btn_import.clicked.connect(dlg.accept)
    btn_cancel.clicked.connect(dlg.reject)
    from .ui_cards import dialog_footer

    lay.addLayout(dialog_footer(btn_import, btn_cancel))
    accepted = dlg.exec() == int(QDialog.DialogCode.Accepted)
    dlg.deleteLater()
    return accepted


def import_settings_file(win: MainWindow) -> None:
    """Pick a settings ZIP, show what it holds, import it and close (the settings load at start)."""
    from .settings_transfer import SettingsTransferError, import_settings, preview_import

    if _transfer_blocked(win):
        return
    picked, _ = QFileDialog.getOpenFileName(
        _dialog_parent(win), tr("transfer.import_title"), str(Path.home()), tr("transfer.filter"),
        options=_transfer_dialog_options(),
    )
    if not picked:
        return
    src = Path(picked)

    def _fail(exc: SettingsTransferError) -> None:
        messages = {
            "bad_zip": tr("transfer.err.bad_zip", detail=exc.detail),
            "bad_format": tr("transfer.err.bad_format"),
            "too_new": tr("transfer.err.too_new", detail=exc.detail),
            "unsafe_entry": tr("transfer.err.unsafe_entry", detail=exc.detail),
            "too_large": tr("transfer.err.too_large", detail=exc.detail),
            "bad_content": tr("transfer.err.bad_content", detail=exc.detail),
            "busy_window": tr("transfer.err.busy_window"),
            "busy_ops": tr("transfer.err.busy_ops"),
            "write_failed": tr("transfer.err.write_failed", detail=exc.detail),
        }
        PlainMessageBox.warning(_dialog_parent(win), __app_name__, messages.get(exc.code, str(exc)))

    try:
        info = preview_import(src)
    except SettingsTransferError as exc:
        _fail(exc)
        return
    if not confirm_import(_dialog_parent(win), info):
        return
    if _transfer_blocked(win):  # the dialogs above are modal: an operation may have started meanwhile
        return
    try:
        result = import_settings(src)
    except SettingsTransferError as exc:
        _fail(exc)
        return
    PlainMessageBox.information(
        _dialog_parent(win), __app_name__, tr("transfer.imported", backup=result.backup),
    )
    # Leave without QSettings writing the old values back on the way out.
    from .ui import exit_now

    exit_now(0)


def show_welcome(win: MainWindow) -> None:
    """First start only (no settings saved yet): a short welcome in the message bar with the two
    things a new user needs first. Never a modal box; the daily update check waits for the next start."""
    if win._closing_pending or env("NO_WELCOME").strip() == "1":
        return
    from .ui import PAGE_RUNTIMES, PAGE_SETTINGS
    from .ui_updates import check_updates

    def _updates() -> None:
        win._show_page(PAGE_RUNTIMES)
        check_updates(win)

    win.settings.setValue("onboarding/welcomed", True)
    win.message_bar.show_message(
        tr("welcome.text"),
        "info",
        actions=(
            (tr("welcome.btn_runtimes"), _updates),
            (tr("welcome.btn_settings"), lambda: win._show_page(PAGE_SETTINGS)),
        ),
        key="welcome",
    )

