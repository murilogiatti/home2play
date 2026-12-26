# Changelog

## 0.66.0

- **UI Responsiveness & Dialog Lifecycle Hardening**: moved remaining heavy disk/Steam operations off the Qt main thread (`switch_to_steam` when Steam is closed, post-transfer `apply_lan_saves_auto`, `scan_game_folder` in **Configure Game**, `prune_all_snapshots` on retention changes, and `list_save_archives`), serialized save retention pruning so raising the keep count cancels stale lower pending prunes, refreshed save archive counts directly in the worker with generation guards so stale scans never overwrite fresh backups, routed LAN game commit callbacks through a main-window bridge so closing **Receive game** or **Sync all** right at completion still applies extras, saves and Steam integration cleanly, prevented overlapping sync batches during offline Steam integration, and queued VDF fallbacks per failed game on partial batch errors.
- **LAN Transfer & Save Restore Durability**: guaranteed post-commit callbacks execute once even if sending the HTTP `200` response fails, wrote `lan_transfer` journals before clearing `STAGING_MARKER` and kept installed games intact if removing the completed journal fails, wrote prefix-state snapshot temp files directly via `os.fdopen()` with `fsync` and inode verification (eliminating reopen TOCTOU), and verified target file identity during immediate save-restore rollbacks so concurrent edits are never overwritten.
- **Modular Architecture Refactoring**: decomposed the largest domain, networking, save-sync and dialog modules into focused submodules (`lan_transport`, `lan_transfer/*`, `lan_identity`, `lan_discovery`, `save_sync_decision`, `save_discovery`, `save_snapshot`, `save_restore`, `archive_extract`, `installer_runner`, `cleanup_scan`, `cleanup_exec`, `adopt_plan`, `adopt_exec`, `runtime_catalog`, `runtime_install`, `umu_index`, `standalone_model`, `standalone_launch`, `standalone_install`, plus typed `QDialog` subclasses and non-Qt service modules) while preserving public facades and adding characterization/regression tests.

## 0.65.2

- **Release infrastructure**: populate GitHub release notes from the matching CHANGELOG section and update the pinned release-publishing action to 3.1.0. No application behavior changes. The AppImage release continues to require successful tests, distribution smoke checks, checksum verification, signed manifests, and build provenance.

## 0.65.1

- **Network Mount & `autofs` Hardening**: filtered network filesystems (SMB/CIFS, NFS, SSHFS, rclone, GVFS, 9p) and unmounted `autofs` (`x-systemd.automount`) entries out of disk polling and compatdata migration directly from `/proc/self/mounts` before `stat()`/`resolve()`, preventing D-state stalls when a remote host sleeps or disconnects, keeping Wine prefixes and shader caches on internal storage when a remote path is referenced, and skipping symlinked Steam libraries before `stat()`.
- **Documentation Alignment**: clarified in `docs/CONFIGURE_GAME.md` and `docs/INSTALL_AND_ADOPT.md` that **Run `.exe` in Prefix…** runs while the game is closed (pointing to dedicated tools for live trainers/memory editing) and that network mounts are excluded from local game libraries and compatdata migration.

## 0.65.0

- **Resumable LAN Game Transfers & Auto-Applied Saves**: added persistent intra-file `.part` resume for large push/pull transfers, stream-hashing with receiver-side pre-hash during `/manifest`, per-game or session-wide pull approval, automatic sleep inhibition (`systemd-inhibit --what=sleep`) with automatic low-battery pause (≤20%), optional save inclusion when sending games, automatic application of non-conflicting LAN saves after transfer/Sync All, and Cleanup detection for incomplete LAN staging folders and orphan LAN sync temp files.
- **360° Security, Recovery & Data-Safety Hardening**: validated `staged_hashes` against the manifest (blocking path traversal and SHA-256 oracle reads), switched LAN file `chmod` calls to `_safe_chmod` (fixing exFAT/NTFS SD cards), fixed manifest/pull-manifest TOCTOU races and `commit` error recovery, added inode-verified `lan_transfer` journal recovery and wired all journal types (`save_restore`, `runtime_publish`, `lan_transfer`) into startup reconciliation, prevented `pre-restore`/`pre-import` safety snapshots from deduplicating onto rotatable copies, required `committed` markers in `relocate`/`adopt` journals, prevented archive extraction from overwriting existing folders, protected external/standalone prefixes in orphan `compatdata` cleanup, serialized `vdf_queue` mutations with multi-account `localconfig.vdf` locks, blocked control characters in `.desktop` `Exec=` and VDF text, verified release signatures before downloading AppImages, and hardened `SingleInstanceGuard` and `PlayMonitor`.
- **Qt Lifecycle, Performance & CI/Docs Polish**: fixed Sync tab pairing after switching tabs, isolated `QSettings` access on HTTP threads, guarded closed-dialog callbacks and added `deleteLater()`, fixed initial 30s Library auto-refresh and `home2play.log` clipboard fallback, optimized Library grid placeholder tiles and row lookup/search filtering, pinned Python 3.13 CI test dependencies and distro OpenSSL checks, and updated `README.md` and `docs/` for the 6-tab layout.

## 0.64.1

- **Fix Random `none_dealloc` Crashes in AppImage**: upgraded the AppImage build from Python 3.11 + `PySide6`/`shiboken6` `6.12.0` (which leaked a `None` refcount on every null-returning Qt call on Python `< 3.12`) to **Python 3.13**, `PySide6`/`shiboken6` `6.12.1` (blocking `6.12.0` in `pyproject.toml`), and `Nuitka` `4.4.4`, with a regression test.
- **Smoother LAN Game Hashing Progress**: throttled `scan_game_files` hashing progress signals to ~20 Hz (while always emitting start and completion) to avoid flooding the Qt event queue on games with thousands of small files.
- **Tooling & Minimum Python Modernization**: raised `requires-python` to `>=3.11` (Python 3.10 EOL), updated CI `uv` to `0.14.0`, refreshed `urllib3`/`idna` build pins, and enabled `pytest` 9 / `mypy` 2 support.

## 0.64.0

- **Dedicated Cleanup Tab**: moved file cleanup, old save version review, expanded game uninstallation, components management (Proton, umu, Steam Runtime, MangoHud, OptiScaler, tools), and app removal into a top-level **Cleanup** tab that auto-scans on first open, shows item counts on filter pills, keeps installed game shader caches and saves out of automatic selection, and breaks down old save versions by origin (`Local network backup` vs `Sync folder`).
- **Event-Driven Storage Meters**: added free/used disk space indicators in **Games**, **Add**, **Sync**, **Cleanup**, and transfer dialogs targeting the relevant partition, refreshed on screen open and after disk-changing operations without periodic polling.
- **Local-First Saves & Cleaner Settings**: simplified **Saves** into a local backup/restore view (12-row table, one-click **Back up now** action directly in the warning banner when games lack a copy, unified **Ludusavi** menu), moved **Sync with a folder…** into **Sync**, and removed redundant **Components** and **Paired devices** sections from **Settings**.
- **Games Side Panel, Artwork & Dynamic Tables**: reorganized the game detail panel into a uniform 2×3 action grid below **Play** (**Configure**, **Saves**, **Send (LAN)**, **Move…**, **Learn more ▾**, **Options ▾**), restricted artwork fetching to standalone games or Steam shortcuts when Steam is installed, corrected the **Add** installer hint to `.zip/.7z/.iso`, reported games using **OptiScaler** and **MangoHud** in runtime uninstallation, and added proportional dynamic column resizing across all tables.

## 0.63.0

- **Dedicated Sync Tab**: added a top-level **Sync** tab (`Games | Add | Saves | Sync | Settings`) consolidating local LAN addresses, pairing mode with inline confirmation, trusted devices, LAN discovery / manual IP pairing, and all LAN actions (**Sync all…**, **Sync saves…**, **Send game…**, **Receive game…**, **Review network backups…**).
- **Sync All (Games + Saves)**: added mTLS remote catalog and pull endpoints (`GET /game-transfer/catalog`, `POST /game-transfer/pull-manifest`, `GET /game-transfer/pull-file`) plus a **Sync all…** dialog that compares both devices and lets you selectively sync saves, send local-only games, and pull remote-only games (with destination library/mode selection and a single Steam close/reopen prompt for pulled Steam-mode games on Desktop Mode).
- **Preserve Per-Device Graphics Settings**: save sync now skips known per-device graphics/display config files by default (e.g. `GameUserSettings.ini`, `Engine.ini`, `Scalability.ini`, `DeviceProfiles.ini`, `Hardware.ini` under `Saved/Config/Windows*`, `GraphicsConfig.xml`, `VideoSettings.json`, `hardware_settings_config.xml`) so different resolutions and refresh rates stay independent across devices while preserving `Input.ini`, `Game.ini`, save files, and full local snapshots.

## 0.62.2

- **Mode Switch in Desktop Mode**: switching a game between Standalone and Steam in **Configure Game** now checks `is_gamescope_session()` instead of `should_queue_vdf_edits()`, so Desktop Mode with Steam running is no longer mistaken for Gaming Mode and closes/reopens Steam automatically.
- **Steam Integration Prompt After LAN Transfer**: receiving a game in **Steam** mode on Desktop Mode while Steam is open now asks to close Steam temporarily, add the shortcut with its artwork, and reopen Steam automatically (falling back to the VDF queue if declined or in Gaming Mode).

## 0.62.1

- **LAN Discovery with Stateful Firewalls**: `discover_peers()` now reuses the local `LanSyncServer` UDP `28842` socket when available so broadcast replies return to port `28842` instead of a random ephemeral port blocked by `ufw`/firewalls; discovery and displayed addresses stay strictly on LAN interfaces while manual IP entry still supports VPNs.
- **LAN Game Transfer Controls & Performance**: added **Pause / Resume** from either side during transfers, moved **Install from device…** to the main **Add** choices, increased negotiated block size to 32 MiB (with 4 MiB legacy fallback), enabled `TCP_NODELAY`, increased `_DeadlineReader` read chunks to 512 KiB, and fixed receiver speed/ETA calculation after cancel/resume or pause.
- **Dynamic Artwork Transfer**: LAN game transfer now sends all available artwork (`capsule`, `header`, `hero`, `logo`) from either standalone covers or Steam's grid folder, saves them under the library's real `standalone:<game_dir>` key, and copies them into Steam's grid folder automatically in `add_installed_game_to_steam()` (both immediate and queued VDF edits).
- **Clearer LAN Save Sync Flow**: hides the pairing section behind **Pair another device…** when trusted devices already exist, pre-selects the paired peer, shows a clear notice when opened from game transfer, updates the **Saves** tab button to **Sync over LAN…**, and checks the `saves-v4` capability before `/manifest` so an inactive peer reports that Save Sync is not open instead of claiming pairing was revoked.

## 0.62.0

- **LAN Game Transfer**: send complete managed games (files, portable metadata, cover and notes) directly to another paired device over pinned TLS 1.3 (HTTP/1.1 Keep-Alive, resumable staging, SHA-256 verification, atomic install, Wine prefix recreated cleanly on destination). Available via **Send (LAN)** in the **Games** side panel and **Install from device…** in **Add**.
- **Unified Paired Devices**: centralized on-demand LAN service with per-service isolation (`pairing`, `saves`, `game_receive`) and a shared **Paired devices** dialog under **Settings** (also reachable from Save Sync and LAN Game Transfer).
- **Simplified LAN Discovery**: removed vendor-specific Tailscale discovery; local UDP broadcast remains automatic while manual IP/hostname entry stays open for any VPN or custom network.
- **Games Side Panel & Configure**: moved technical details (Graphics API, Engine, executable path) into **Configure Game**, moved **Favorite** to a compact toggle next to the game title, and reorganized the **More** menu.
- **ProtonDB Startup Prefetch**: automatically fetches missing ProtonDB compatibility badges in a single cancelable background batch on initial library load, with batched cache writes and HTTP 429 `Retry-After` handling.

## 0.61.0

- **Add** now accepts `.zip` and `.7z` game archives directly, checking disk space and extraction limits before unpacking into a clean folder.
- **Games** adds a redesigned side detail panel with ProtonDB compatibility badges (cached locally from the public summary endpoint), game status (*Playing*, *Completed*, *Backlog*, *Paused*), personal notes saved in app settings, new sortable columns (*Status*, *ProtonDB*, *Last played*), a status filter and a sort selector.
- The **More** menu adds **Open in…** links to ProtonDB, SteamDB, ShareDeck (when a Steam AppID is known), PCGamingWiki, HowLongToBeat, AreWeAntiCheatYet, SteamDeckHQ and Nexus Mods.
- **Configure Game** adds **Apply patch / update / DLC**, which offers a forced save backup and Wine prefix snapshot before running the patch installer.
- Automatic after-play save backups now show a discreet desktop notification when they finish or fail.
- **Launch options** adds a structured DLL overrides editor (`WINEDLLOVERRIDES`) plus conditional **HDR** and **Wine Wayland** toggles.

## 0.60.10

- Save sync cleanup now blocks pruning if the revision graph has cycles, missing ancestors or pending revision files, and verifies the full integrity (CRC, manifest and digest) of every kept revision before removing older copies.
- Direct LAN/VPN save sync now requires a valid revision manifest matching the revision ID, payload digest and entry uniqueness before accepting or sending a revision.
- Save restoration and runtime directory swaps now use durable, locked recovery journals so an interrupted restore or update can roll back safely on next start.
- Archive and folder extraction now propagate directory traversal errors instead of silently skipping unreadable subfolders before cleanup.
- AppArmor profile setup for `bwrap` now rejects symlinks, validates the profile before replacing it and keeps a backup for rollback on parser failure.

## 0.60.9

- Installers show the process exit code when the log gives no specific unpacking error. Long Proton messages keep the end of the line.
- Settings offers optional Wine diagnostics for the current session. Each installer gets a private local log of up to 16 MiB.
- New installations avoid a repeated game folder when a repack chooses a matching title under the Games folder on drive D or C. Existing games stay where they are.

## 0.60.8

- Every section with options is open: no more "More options", "Compatibility fixes", "Advanced" or "Automatic copies" rows to click before you see them.
- **Games**: Configure, Saves and More have the same size and their text is no longer cut; the cover shrinks on a short window instead of covering the name.
- **Saves**: the buttons under the table (and More under Other devices) share one size.
- **Add from an installer**: Back is at the bottom left and Install at the bottom right, on the same line.
- The save sync preview (dry run) is a readable list: one line per game with what would happen, the number of files and the size, the reason in grey and the first files below. The settings import preview is a short form with warnings in strips.
- Check boxes with long texts wrap everywhere, so they no longer widen windows and dialogs.
- The About text describes what home2play does today.

## 0.60.7

- In Portuguese (and any language with long texts), **Add**, **Games** and **Saves** no longer get a horizontal scroll bar on a narrow window: the "show other programs" and "show orphans" check boxes wrap onto more lines, and the filter pills and the Saves buttons move to a second row when the window is short of width.

## 0.60.6

- **Add** no longer shows a scroll bar over empty space: the first step (the three cards) fits the window, and the page is no longer as tall as the longest step. On a Steam Deck at any screen scale, no horizontal bar appears either: long lists of folders and the row of buttons now shrink or wrap with the window.
- The game table, the artwork preview and the **Saves** table take their height from the window, so **Games** and **Saves** fit a 1280x720 window without a bar for the page.
- The side column keeps to about 40% of a narrow window, and the leftover zoom settings from before 0.60.4 are cleared.

## 0.60.5

- Fixes the release build of 0.60.4, which failed a code check and was never published; this version carries the same changes.

## 0.60.4

- The cover size slider in **Games** and the text size slider in **Saves** were removed; covers and the table keep one fixed size.
- In **Settings**, the components list no longer marks Proton, umu-run and the performance overlay as "Missing" on SteamOS, where Steam provides them; they show "Not needed" with the reason.
- A `umu-run` or MangoHud installed on the system now counts as ready, and no longer offers a download.

## 0.60.3

- On the Steam Deck, raising the cover size in **Games** to the maximum no longer makes a scroll bar appear beside the game panel, so the slider reaches 150%.

## 0.60.2

- The guides and the README were rewritten in plainer English and brought up to date with the new window, and all the screenshots show the current screens.
- The **Add** guide says the flow has two steps (Choose and Confirm), matching the app.

## 0.60.0

- **Games** has a size slider for covers (70% to 150%), and you can drag the edge of the game panel to make it wider or narrower. **Saves** has the same for its right column and a text size slider. Both are remembered.
- **Configure game** has a new layout: the game's cover, name and folder on top, a **How it runs** card (mode, executable, Proton, shortcuts), Performance, OptiScaler and per-game Saves always visible, and Compatibility fixes, Advanced options and Wine prefix and tools in sections that start closed.
- The **Saves** list shows one line per installed game: backups filed under the game's plain name no longer appear as a second "not installed" line.
- home2play no longer moves or renames folders, settings or shortcuts from earlier names, and no longer reads the old `DECKINSTALL_*` variables.

## 0.59.0

- The window was redesigned. The tabs are now **Games**, **Add**, **Saves** and **Settings**, and every screen shows what will happen before you confirm.
- **Games** has a panel for the selected game with **Play**, **Configure**, **Saves** and a **More** menu (favorite, cover, move, add to Steam, import saves, uninstall). Bulk actions moved to the **All games** menu. There is no Refresh button: the list reloads when you return to the window, and with F5.
- **Add** guides you in three steps. It recommends Steam or Standalone for this computer, with **Change** to pick the other one, and keeps rarer options under **More options**.
- **Saves** opens with a status banner and a table of your games. Use **Pair a device…** for a direct, encrypted connection, or **Sync with a folder…** for Syncthing, an SD card or another PC.
- **Settings** is a single page: appearance and language, updates and components, free up space, backup and diagnostics, and removing home2play data.
- **Remove game** and **Remove everything** list what will be removed and what will be kept, and update the lists as you change the checkboxes. Cancel is the default button.
- The light and dark themes keep readable contrast on the new chips, banners and buttons.

## 0.58.3

- Games started through Steam now get a save snapshot when home2play sees them close. Sessions played while home2play was closed are picked up the first time you open Saves after starting the app. Unchanged saves are not copied again.

## 0.58.2

- If you started the AppImage in extraction mode, **Play** now uses the same mode for Standalone games. This avoids exit code 127 on systems where FUSE cannot mount the AppImage.
- When the scanner finds only programs it cannot identify as games, the list shows how to reveal them.
- LAN sync now blocks a second transfer in the opposite direction. After a transfer, review the copies and choose **Sync Now** to apply pending saves.
- When you sync saves, home2play asks you to close Steam only if the incoming copy includes Steam Cloud files for a configured destination. Conflict reviews keep the local save details.
- The window uses about 3.5 MiB less memory at startup (median PSS 107.4 to 103.8 MiB in a synthetic offscreen run).

## 0.58.1

- If a save exceeds a backup limit by so little that both sizes round to the same number, home2play now shows the extra bytes. The limits remain 512 MiB per file and 2 GiB per backup before compression.
- The updated guides show how to reuse an existing installation, check which saves are backed up and review conflicts before syncing.

## 0.58.0

- If you enable after-play backups and leave home2play open, it can now save a local copy when a Standalone game exits successfully. It checks the run log and whether any process still uses the prefix. Refresh **Saves** to check the latest recorded session. Sync still requires your confirmation.
- When you refresh the Library several times in quick succession, home2play measures folder sizes once. It pauses these checks while a monitored game starts or runs.
- Automatic Steam artwork searches show errors in the status bar. Manual searches still report them in a dialog.
- The guides explain how to try an external game before adopting it, including games detected from Faugus Launcher.

## 0.57.1

- home2play checks the paths and contents of each local save ZIP before reusing it or keeping a new copy. If you request a backup during uninstall and verification fails, the uninstall stops. The suspect ZIP stays on disk for manual recovery.
- Each managed installation now keeps its own backup history and applies its own retention limit, even when two games share a name. For external games, home2play uses the title and prefix path. Older backups stay on disk. **Saves** lists them separately if several installations could match.

## 0.57.0

- Library covers and initials share a smaller cache. It shrinks when a game starts, the grid is hidden or memory pressure persists. Large covers can decode at thumbnail size, and switching views cancels queued work.
- Play warns about low available physical RAM even when swap is plentiful. You can still choose to play.
- Monitoring a running Standalone game reads less process information while retaining checks for stalled launchers and games that hand off to another process.

## 0.56.0

- Configure game → **Saves**: choose per game whether automatic save snapshots follow the global setting, are off, or keep only the last N. Snapshots you take by hand, and the safety snapshots before removing, adopting or moving a game, always happen.
- Configure game → **Don't sync this game**: the game stays out of folder and LAN save sync on this device and is listed as excluded. Nothing already synced is deleted, and turning it back on resumes syncing with the full history. When this device shares over LAN, it can still pass along that game's older copies to other devices, but never applies or creates new ones here.

## 0.55.0

- Settings → System: **Export settings / Import settings** to move home2play to another computer or SteamOS. The file carries your settings, library list, external launch options and custom covers; device keys, paired devices, the SteamGridDB key, logs and saves are never included. Importing shows what will change (including launch options and safety settings), saves your current settings first, refuses damaged or oversized files and rewrites paths when your home folder changed. Per-game Proton and launch options already travel with each library folder.
- Games from **Faugus Launcher** (native and Flatpak) now show up in the library and can be adopted, alongside Lutris, Heroic and Bottles.
- Install and launch error messages have a **Copy log** button that copies the end of the relevant log, with your home folder shown as `~`.
- The installer sandbox always gets its own container, even when umu's container re-entry is turned on.

## 0.54.1

- Save sync checks the size of a ZIP's index before opening any revision or snapshot, so an oversized file in a synced folder can't exhaust memory.
- LAN pairing: a device whose offer was refused, cancelled, failed or expired can't take the pairing slot again until pairing is reopened.
- `home2play run <uid> --version` (or `--doctor`) now starts the game and passes the option to it.
- Each external launcher game has its own Play state, even when two games share a name.
- SteamGridDB covers from both of its image servers load again; Steam store search no longer follows redirects.
- Smaller hardening: the AppArmor fix runs with a clean environment, the "another window open" check reads the same lock folder as the app, and invalid playtime values are ignored.

## 0.54.0

- Installers that run through `umu-run` (no Steam Proton on the computer) now run in a container that can't see your home folder, with throwaway copies of Proton and the Steam Runtime, so an installer can't read your files or plant changes in the Proton your games use. Preparing the copies takes a few seconds per install. A folder with `:` in its name is refused instead of running without the container.
- Messages and confirmations show game and device names as plain text, never as formatted text.
- Save sync refuses archives that use unusual compression, and LAN sharing keeps room for paired devices when unknown connections pile up.
- Downloads refuse ambiguous addresses, and Steam shortcuts refuse paths with control characters.

## 0.53.8

- Save sync keeps recognising this device's previous syncs after its settings folder is lost (for example after "Remove everything"), instead of showing a false conflict. Another computer sharing the same microSD still never inherits them.
- Folder sync says when the LAN copies hold a newer version than the folder it compares with, and the conflict window shows when this device's saves last changed and their size.
- LAN sync no longer brings back old save versions that a device's cleanup removed.

## 0.53.7

- Reviewing received saves keeps LAN/Tailscale sharing available. Closing the share promptly releases active connections; a refused connection shows how to reconnect.
- Show transferred backups even when the game is not installed on this device. Settings cleanup can flag old save revisions without deleting them automatically.

## 0.53.6

- Folder-based save sync shows when a copy is ready in the folder, without claiming another device received it.

## 0.53.5

- The Library no longer scans or shows installed game versions and build IDs. Proton versions and local patch diagnostics are unchanged.
- Cleanup lists more verified regenerable graphics caches and older rotated game logs. The scan does not copy saves, and Safe Clean respects unchecked items.
- Linux packages exclude unused Qt PDF and printing components.
- Running a local update in a prefix now explains verified file/runtime failures and can display a short local diagnostic. Windows Installer packages and .msp patches are dispatched to msiexec; missing innoextract is described as optional.

## 0.53.4

- The selected Library game's details and tooltip show its local version or build and the source when it can be identified. The app never substitutes a runner version for the game's version.
- A local GOG patch warns when the selected game's GOG registration is missing or points elsewhere, and offers to run the original offline setup in the same prefix after confirmation.

## 0.53.3

- After adding a game, Home2Play returns to the Library and clears the next installation form. Failed or cancelled operations preserve the draft; pending Steam shortcuts still show the restart notice.
- In Steam mode, **Run an executable in the prefix** uses the game's existing Steam prefix, Proton and Steam Linux Runtime to open local .exe/.msi patches, without fetching UMU. Standalone mode keeps its UMU runner.
