<picture>
  <source media="(prefers-color-scheme: light)" srcset="assets/brand/banner-light.svg">
  <img alt="home2play — Your Windows games, at home on Linux." src="assets/brand/banner-dark.svg">
</picture>

# home2play

**Your Windows games, at home on Linux.**

Install and play Windows games on Linux and SteamOS. home2play uses Proton to run them. You can start with an installer, a game folder or a game you already play through another launcher.

Open home2play full screen on your Linux desktop. On Steam Deck, manage games in **Desktop Mode** and play them through Steam in **Gaming Mode**. The home2play window itself doesn’t support Gaming Mode or Big Picture.

The app is available in **English** and **Brazilian Portuguese**. Change the language in **Settings → Preferences → Language**.

[![Latest release](https://img.shields.io/github/v/release/murilogiatti/home2play?label=latest%20release)](https://github.com/murilogiatti/home2play/releases/latest)

[Download home2play](https://github.com/murilogiatti/home2play/releases/latest) · [Watch the videos](#video-guides) · [Open the AppImage](#download-and-open-the-appimage) · [Install your first game](docs/GETTING_STARTED.md#3-install-your-first-game)

<a id="install-and-download-appimage"></a>

## Download and open the AppImage

The AppImage is the app itself. Keep the file somewhere you can find it again. On Steam Deck, switch to **Desktop Mode** first.

1. Open the [latest release](https://github.com/murilogiatti/home2play/releases/latest) and download the file ending in `.AppImage` under **Assets**.
2. Open **Downloads** in your file manager. Right-click the file and choose **Properties → Permissions**. Turn on **Allow executing file as program** or **Is executable**. The wording depends on your desktop.
3. Close Properties and double-click the file. If asked, choose **Run** or **Execute**.

Want a shortcut in your applications menu? Open the file with **Gear Lever** or another AppImage manager and choose the option to add it to the menu.

If you see a [FUSE error](docs/TROUBLESHOOTING.md#the-appimage-fails-with-a-fuse-error), follow the troubleshooting guide.

## How it works

1. Open **Install game** and choose your Windows installer (`.exe` or `.msi`) or the folder where you unpacked the game.
2. Check that the suggested `.exe` starts the game. Choose where to store it and click **Add to library**.
3. Open **Library**, select the game and click **Play**. You’ll find available backups in **Saves**.

## Video guides

### Add a game to your library (30 seconds)

https://github.com/user-attachments/assets/fdbd58a5-a49d-4641-bfbe-02f949763784

### Sync saves and review conflicts (35 seconds)

https://github.com/user-attachments/assets/c34f5ad4-c71c-4d13-a043-9f6c9ff416ea

Both videos use fictional games. The sync demo pairs two profiles on one computer.

## Features

### Two ways to play, one library

- **Steam mode:** home2play adds your game to Steam as a non-Steam shortcut with cover artwork. Steam runs the game with its own Proton and overlay.
- **Standalone mode:** home2play runs the game itself with `umu-run` and UMU-Proton, without needing Steam. You launch from the Library, the application menu, or the desktop.

SteamOS offers Steam mode only. On desktop Linux with Steam installed, use **Configure** to switch eligible games between modes.

### Find a game

Browse your games in a sortable List view or a Steam-style Covers view, mark favorites (`★`), track playtime, and filter by `All`, `Steam`, `Standalone`, `External`, or `★ Favorites` (`Ctrl+F` to search).

### Supported installers

If your game came in an archive, unpack the `.zip`, `.rar` or `.7z` archive in your file manager first. home2play also supports GOG offline installers (via `innoextract`), FitGirl and DODI repacks, Inno Setup, NSIS, MSI and InstallShield. It looks for the main `.exe` automatically.

### Adopt what you already have

Already playing through Heroic, Lutris, Bottles, Faugus or Hydra? Try **Library → External → Play** to launch the game through its original app. You can also adopt the game and its prefix without reinstalling. The wizard supports UMU, Steam shortcuts and loose folders too. Check which files will move before you confirm. Moving them can break the original shortcut.

### Back up and sync your saves

If you enable after-play backups, leave home2play open while you play in Standalone mode. After a successful session, home2play can save a local copy. Open **Saves** to check the latest recorded session if you closed the window. Games you start through Steam are copied when home2play sees them close, or the first time you open **Saves** after you start the app.

**Before uninstalling**, leave the backup option selected. Copy any saves in the game folder or elsewhere outside the Wine prefix separately. See [Coverage and limits](docs/SAVE_SYNC.md).

To sync between devices, use a shared folder (Syncthing, rclone, rsync or SFTP), a shared microSD card, or a direct connection over your local network or a VPN. Direct sync uses a 6-digit pairing code and TLS 1.3. Away from home, you can use Tailscale, ZeroTier, WireGuard, Cloudflare Mesh or another VPN that lets your devices connect to each other. Review conflicts before syncing. If you’re unsure which save to keep, leave *Skip* selected.

### Updates and diagnostics

home2play manages UMU-Proton, `umu-launcher` (`umu-run`), MangoHud and OptiScaler. The built-in updater checks digital signatures.

Need help? Choose **Settings → System → Copy diagnostics**. Review the report before sharing it. If the app won’t open, see [Troubleshooting](docs/TROUBLESHOOTING.md).

### Cleanup and recovery

Review the selected files before cleanup or removal. Check the last 100 receipts under **Settings > Cleanup Candidates > History**. After an interruption, verify the installation and any recovery notices before retrying. Third-party patches can affect compatibility.

## Screenshots

These screenshots use fictional games and devices. The LAN walkthrough runs two copies of home2play on one computer.

| Library (List view) | Library (Covers view) |
|---|---|
| ![home2play Library list view](docs/screenshots/library_list.png) | ![home2play Library covers view](docs/screenshots/library_grid.png) |

| Install game | Save sync over a local network or VPN |
|---|---|
| ![home2play Install game tab](docs/screenshots/install_game.png) | ![home2play Save Sync review after a LAN exchange](docs/screenshots/lan_step5_pc_review.png) |

| Saves | Settings (Updates and Components) |
|---|---|
| ![home2play Saves tab](docs/screenshots/saves.png) | ![home2play Settings tab](docs/screenshots/settings.png) |

| Configure a game | Adopt games from other launchers |
|---|---|
| ![home2play Configure Game dialog](docs/screenshots/configure_game.png) | ![home2play Adopt games wizard](docs/screenshots/adopt_games.png) |

Step-by-step pairing and save sync between a PC and a SteamOS device, with screenshots: [Save sync and backups](docs/SAVE_SYNC.md#option-a-direct-sync-over-a-local-network-or-vpn).

## Optional checks and offline setup

<details>
<summary>Optional terminal commands and startup checks</summary>

Open a terminal in the download folder. These commands select the newest home2play AppImage there, allow it to run, print its version, check that it loads and open it.

```bash
APP=$(ls home2play-*-x86_64.AppImage | sort -V | tail -n 1)
chmod +x "$APP"
"./$APP" --version
QT_QPA_PLATFORM=offscreen "./$APP" --smoke-test
"./$APP"
```

</details>

Prepare Proton and UMU online before offline use. Updates, artwork and some games may need a connection.

New to home2play? Read [Getting started](docs/GETTING_STARTED.md) next.

### Verify the download

<details>
<summary>Check the signature, checksum and build provenance (optional)</summary>

Open a terminal in a folder containing only one release and its verification files.

Releases include `SHA256SUMS`, its Ed25519 signature `SHA256SUMS.sig`, `release.json`, `release.json.sig`, and Sigstore build provenance. The signed manifest records the version, filename, architecture, and SHA-256 of each AppImage.

```bash
echo "release ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAICzxaLnAqYnH2TJe2bgkF3G5f4dcXa/Vv1W4XvGGmIrF" > allowed_signers
ssh-keygen -Y verify -f allowed_signers -I release -n deckinstall-release -s SHA256SUMS.sig < SHA256SUMS
sha256sum -c SHA256SUMS
gh attestation verify home2play-*-x86_64.AppImage --repo murilogiatti/home2play
```

Verify `release.json` with the same public key and namespace:

```bash
ssh-keygen -Y verify -f allowed_signers -I release -n deckinstall-release -s release.json.sig < release.json
```

Compare the manifest's version with the release tag (without `v`), and check that the entry for your AppImage matches its architecture and the output of `sha256sum`.

</details>

The built-in updater downloads from this repository's GitHub Releases over HTTPS, verifies the manifest signature itself with its bundled OpenSSL (`ssh-keygen` is not needed), and checks the version, architecture, and SHA-256 before replacing the AppImage.

## Coming from DeckInstall?

- **Updating:** Version `0.51.1` updates automatically to `home2play` through the built-in updater. If you are on `0.51.0`, download the latest version manually once from [GitHub Releases](https://github.com/murilogiatti/home2play/releases).
- **Config and data folders:** On first launch, `DeckInstall` folders under `~/.config`, `~/.local/share`, `~/.local/state`, and `~/.cache` are renamed to `home2play`, and the old `DeckInstall` name stays as a symlink so existing shortcuts continue to work.
- **Game libraries:** On first launch, the internal library `~/DeckInstall` is renamed to `~/home2play` (same disk only, nothing is copied, never while a game runs), and `~/DeckInstall` stays as a symlink so Steam shortcuts and prefixes keep working. Libraries on other disks (`<disk>/DeckInstall`) stay where they are. New libraries use `home2play`.
- **Save copies:** The default folder is now `~/home2play/saves`. On startup, home2play moves the former default folder when the new one is missing or empty and leaves a symbolic link at the old path. Saves inside games and prefixes stay where they are.
- **Command and environment variables:** The CLI command is `home2play` (the `deckinstall` symlink remains). Environment variables use the `HOME2PLAY_*` names; the old `DECKINSTALL_*` names are no longer read.
- **App menu shortcut:** Desktop `.desktop` shortcuts created by AppImage integrators (such as AppManager or Gear Lever) for `DeckInstall` are automatically renamed to `home2play` with the updated icon when the AppImage launches.
- **LAN / network sync:** Existing network sync pairings need to be paired again, and both devices must run the same version.

## Guides

[Browse all guides by task](docs/README.md) or go straight to a topic.

- [Install your first game](docs/GETTING_STARTED.md) or [bring in an existing game](docs/INSTALL_AND_ADOPT.md).
- [Manage your library](docs/LIBRARY.md) or [change how a game starts](docs/CONFIGURE_GAME.md).
- [Back up saves and sync two devices](docs/SAVE_SYNC.md).
- [Update home2play or free up space](docs/SETTINGS_AND_CLEANUP.md).
- [Troubleshoot a problem](docs/TROUBLESHOOTING.md).

## Translating home2play

English (`en`) is the main language. To add a translation:

1. Copy [`src/home2play/locales/en.json`](src/home2play/locales/en.json) to `src/home2play/locales/<locale>.json`, for example `es.json`, `fr.json` or `de.json`.
2. Translate the values. Keep every `{placeholder}` exactly as it is.
3. Restart home2play. It finds new `*.json` files in `locales/` and lists them in **Settings > Preferences > Language**.

## Local development

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
python main.py
```

Run the tests, linter and type checks:

```bash
QT_QPA_PLATFORM=offscreen PYTHONPATH=src python3 -W error::ResourceWarning -m pytest -q -n auto -W error::ResourceWarning
ruff check .
mypy src
```

## Building the AppImage (GitHub Actions)

Every push to `main` runs the full test suite on Python 3.10, 3.11 and 3.13, plus `ruff` and `mypy`. When `VERSION` changes, CI also builds the AppImage with Nuitka (`--require-hashes`), smoke-tests it in Ubuntu 24.04, Fedora and Arch containers, and stores the artifact. Pushing a tag `v` + `VERSION` verifies checksums, signs the build provenance with Sigstore and publishes the GitHub Release.

## License

Released under the [MIT License](LICENSE).
