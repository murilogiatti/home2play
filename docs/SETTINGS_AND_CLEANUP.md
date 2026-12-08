# Settings, components and cleanup

**Settings** is a single scrolling page with Updates, Components, Preferences, System, Cleanup and Remove home2play.

![home2play Settings tab](screenshots/settings.png)

## Updates and components

1. Click **Check now** to compare your installed versions with GitHub Releases. home2play checks components in parallel, caches results and waits at least 60 seconds between checks. If GitHub is unavailable or rate-limited, it can show cached versions. Use **Release notes** to see what changed.
2. Select the updates you want, then click **Update selected (N)**. home2play updates the runtimes first and the AppImage last. From 0.48.0, it requires a signed `release.json` (`release.json.sig`) verified by home2play itself (no `ssh-keygen` needed), checks the version, architecture and SHA-256 before replacing the AppImage, and shows a summary. App update downloads show progress and can be canceled.
3. Confirm the restart in the summary. If you choose not to restart, the row shows *downloaded: restart home2play to use it*, and **Update selected** only offers the restart again, without downloading it a second time.

Enable **Check once a day when home2play opens** to look for updates in the background. A successful check starts a 24-hour interval. When updates are available, the app shows a badge and a **See updates** banner. Downloads start when you choose to update. Untick the option or set `HOME2PLAY_NO_UPDATE_CHECK=1` to disable automatic checks.

The **Components** card shows what is installed. Hover over a component name for details.

| Component | What it does |
|---|---|
| Proton (UMU-Proton) | Runs Windows games in Standalone mode. home2play verifies the download with SHA-512. This row also lists Steam's Proton builds. **Remove…** lists Proton builds in your user `compatibilitytools.d` folder and shows which games use them now or keep them for rollback. |
| umu-run and Steam Runtime | Starts Standalone games in Valve's runtime container. home2play uses a system `umu-run` if it finds one on your `PATH`. If UMU-Proton or Steam Runtime verification fails, home2play shows an error instead of falling back to system Wine. |
| MangoHud | Shows FPS and hardware usage for Standalone games. |
| OptiScaler | Shows whether the shared package is installed. home2play downloads it when you first install OptiScaler on a game. Use [Configure a game and its Wine prefix](CONFIGURE_GAME.md#optiscaler-dlss-fsr-xess) for per-game options. |
| System tools | Shows whether optional helpers are available. `7z` or `7zz` unpacks OptiScaler and `innoextract` unpacks GOG offline installers. |

Use **Download** to install missing Standalone components and the **Updates** card to update installed ones. Use **Remove…** on a component row to review the packages available for removal. Removing runtimes shows progress and can be canceled. Canceling stops before the next runtime (the one being removed may still finish) and the dialog stays open with what was removed and what remains. Closing home2play while a write operation is running asks first. On SteamOS, home2play uses Steam mode and disables the download controls for UMU-Proton, `umu-run` and MangoHud.

## Preferences and system

In **Preferences**, choose a **Theme** of Auto, Dark or Light. Auto follows the desktop or Qt color scheme. The **Language** list includes English, Brazilian Portuguese and any additional translations in `locales/`. Restart to apply a language change.

Add a **SteamGridDB API key** to use **Artwork** or **Fetch missing artwork** in the Library. home2play saves the key in `~/.config/home2play/steamgriddb.key` with `0600` permissions and keeps it out of the game environment.

In **System**, check the selected Steam installation (native or Flatpak) and use **Re-detect Steam** if it changes. Set `HOME2PLAY_STEAM_ROOT` to choose a specific installation. If several Steam accounts are available, use **Steam account** to choose where shortcuts and artwork go.

Hover over the hardware summary for CPU, GPU and driver details. Use **About** for version information or **Copy diagnostics** to copy a masked `--doctor --share` report for a bug report.

**System** also shows whether NTSync is active, available, inaccessible or unsupported. On mutable systems, **Enable NTSync** can load the available module, configure it to load at boot and grant all local users read and write access to `/dev/ntsync`. SteamOS and other immutable systems show only the status. If `pkexec` is missing, home2play shows a command you can run in a terminal.

The app also accepts `HOME2PLAY_GAMES_DIR`, `HOME2PLAY_LIBRARY_DIR`, `HOME2PLAY_STEAMGRIDDB_KEY`,
`HOME2PLAY_GITHUB_TOKEN`, `HOME2PLAY_NO_WELCOME`, `HOME2PLAY_KEEP_PORTAL` and `HOME2PLAY_STEAM_ROOT`.
The old `DECKINSTALL_` names are no longer read.

## Cleanup

![The Cleanup card after a scan](screenshots/settings_cleanup.png)

1. Click **Scan Now** to find candidates across the groups below. The scan does not copy or delete saves; use the explicit backup action if a prefix needs review.
2. Use **All** or a group filter to narrow the list. The largest items are shown first. Click a column header to change the sort.
3. Select a row to use **Open folder** or **Back up saves (.zip)** below the table. **Open folder** opens the containing folder for file entries. The backup button is available when the selected prefix is flagged as containing saves. It creates a ZIP and shows where it was saved.
4. Use **1-Click Safe Clean** to review the size and remove the checked items in the current filter eligible for automatic cleanup. Use **Delete Selected** to review and remove the items you checked. Both **Scan Now** and cleanup deletion show progress and can be canceled. Destructive confirmations default to *No*, so `Enter` and `Esc` never delete anything. **Select All in Filter** and **Deselect All in Filter** change only the checks for selectable items in the current view.

| Filter | What it finds |
|---|---|
| Games | Empty game folders, orphaned Steam `compatdata` and `shadercache`, leftover desktop entries, caches and logs of removed games, verified imported save backups and duplicate save snapshots. Unregistered game folders or prefixes can also appear for inspection. |
| Runtimes | Old Proton or runtime builds, plus leftover download and extraction folders. Builds in use or kept for rollback are protected. |
| Other launchers' leftovers | Unused prefixes from other launchers. If a launcher scan fails, home2play leaves this group empty. |
| Game caches and logs | Temporary files, verified regenerable Mesa/DXVK caches, Steam logs, app caches and trash. Old per-game log rotations over seven days may appear; the current log and most recent rotation are kept. |

Inspection-only rows cannot be selected for deletion. Regenerable GPU caches are opt-in under Delete Selected, and the next launch may rebuild them. **1-Click Safe Clean** skips prefixes with unverified saves. If you explicitly select one of those prefixes and click **Delete Selected**, you can back up its saves first with **Back up saves (.zip) & delete**, choose **Delete anyway**, or cancel. home2play rechecks candidates under the cleanup and Steam transaction locks before deleting them.

After you confirm, home2play moves each eligible item to a hidden discard folder on the same filesystem, then deletes it. On the next launch, it finishes deleting items already in discard. Items that cannot be moved are deleted directly after the same safety checks and marked accordingly in the receipt. If a disk is unavailable, reconnect it and reopen home2play to retry recovery.

Click **History** in the **Cleanup Candidates** card to see the latest 100 installation, cleanup and uninstall receipts, newest first. Each receipt lists when the operation finished, the paths affected and their sizes. The history is stored locally in `$XDG_DATA_HOME/home2play/receipts.json` (by default `~/.local/share/home2play/receipts.json`).

## Game streaming

For Steam-to-Steam streaming, enable **Remote Play** in Steam on the host. Open Steam on the other device, select the game in the library and start streaming from the host. Steam Link is another way to connect to that host.

For Standalone games or a mix of Steam and Standalone games, run Sunshine on the gaming PC and Moonlight on the device you play from. Add the game or use the Desktop entry in Sunshine, then pair Moonlight with the host and choose the entry to stream.

Set up Standalone games in Sunshine's web interface and connect from Moonlight. See [Moonlight connects but the Wayland stream is blank](TROUBLESHOOTING.md#moonlight-connects-but-the-wayland-stream-is-blank) if the host has capture trouble.

## Remove home2play from this PC

At the bottom of **Settings**, open **Remove home2play from this PC** and choose what to remove. The options include managed runtimes, caches, logs, settings and Flatpak Steam overrides. For recorded system changes that need root to undo, such as the `/etc/apparmor.d/bwrap` profile, the dialog shows the undo commands from `system-changes.json`.

For NTSync activation through home2play, the undo command removes the boot configuration and the udev rule. The module stays loaded until you reboot.

This leaves your games, prefixes and saves on disk. Removing app data also removes the compatibility link from `~/Games/saves` to `~/home2play/saves`, when present. When the dialog finishes, you can delete the AppImage yourself.
