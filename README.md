<picture>
  <source media="(prefers-color-scheme: light)" srcset="assets/brand/banner-light.svg">
  <img alt="home2play — Your Windows games, at home on Linux." src="assets/brand/banner-dark.svg">
</picture>

# home2play

**Your Windows games, at home on Linux.**

A Windows game installer for Linux and SteamOS, powered by Proton.

Already have the Windows installer for a game? Start there. home2play helps you install and launch it on Linux, using the Proton setup that fits your system. Whether you're on a Linux desktop or on SteamOS, you follow the same straightforward flow. home2play takes care of the differences behind the scenes.

home2play is a desktop app, made to be used full screen on the Linux desktop (on SteamOS, in Desktop Mode). Gaming Mode (Gamescope), Big Picture and similar are not supported; the games you install still play from Gaming Mode through Steam.

home2play is built for games you already have an installer for. It isn't another storefront or a replacement for Proton — it's the tool that installs, organizes, and launches your Windows games on Linux.

[![Latest release](https://img.shields.io/github/v/release/murilogiatti/home2play?label=latest%20release)](https://github.com/murilogiatti/home2play/releases/latest)

## How it works

1. **Choose your installer** — Pick an extracted game folder or a Windows installer (`.exe` or `.msi`) from your downloads, scan folders, or external drives.
2. **Install with Proton** — home2play sets up an isolated Wine prefix, finds the main `.exe`, and configures Steam mode or Standalone mode.
3. **Launch your game** — Play directly from the Library, your application menu, or Steam, then check **Saves** for available backups.

## Features

### Two ways to play, one library

- **Steam mode:** home2play installs the game, links its Wine prefix, and adds a non-Steam shortcut with cover artwork. Steam runs the game with its own Proton and overlay.
- **Standalone mode:** home2play runs the game itself with `umu-run` and UMU-Proton, without needing Steam. You launch from the Library, the application menu, or the desktop.

SteamOS offers Steam mode only. On desktop Linux with Steam installed, use **Configure** to switch eligible games between modes.

### A real library

Browse your games in a sortable List view or a Steam-style Covers view, mark favorites (`★`), track playtime, and filter by `All`, `Steam`, `Standalone`, `External`, or `★ Favorites` (`Ctrl+F` to search).

### Supported installers

Supports extracted game folders (extract `.zip`, `.rar` and `.7z` archives with your file manager first), GOG offline installers (via `innoextract`), FitGirl and DODI repacks, Inno Setup, NSIS, MSI, and InstallShield — automatically detecting the main `.exe`.

### Adopt what you already have

Bring existing games and prefixes from Heroic, Lutris, Bottles, Faugus, Hydra, UMU, Steam shortcuts, or loose folders into home2play without reinstalling. Try launching from **External** first. Adoption can move files and break the original launcher entry.

### Your saves, safe and in sync

Keep home2play open for an optional snapshot after a successful monitored Standalone session. Open **Saves** to check for missed sessions. Before uninstalling, keep the backup option selected and check for saves in the game folder or elsewhere outside the prefix. Copy those separately. [Coverage and limits](docs/SAVE_SYNC.md). Keep saves in sync across devices via a local folder (Syncthing, rclone, rsync, SFTP), a shared microSD card, or directly over LAN / Tailscale with a 6-digit pairing code and TLS 1.3. Review conflicts before syncing. *Skip* is the default.

### Maintenance, handled

Manages UMU-Proton, `umu-launcher` (`umu-run`), MangoHud, and OptiScaler, with cryptographically signed in-app updates. Run `home2play --doctor` (or `--doctor --share` to mask personal data) to check your OS, NTSync, FUSE, GPU, `bwrap` user namespaces, and Steam setup.

### Safe by design

Review the selected files before cleanup or removal. Check the last 100 receipts under **Settings > Cleanup Candidates > History**. After an interruption, verify the installation and any recovery notices before retrying. Third-party patches can affect compatibility.

## Screenshots

| Library (List view) | Library (Covers view) |
|---|---|
| ![home2play Library list view](docs/screenshots/library_list.png) | ![home2play Library covers view](docs/screenshots/library_grid.png) |

| Install game | LAN / Tailscale Save Sync |
|---|---|
| ![home2play Install game tab](docs/screenshots/install_game.png) | ![home2play Save Sync review after a LAN exchange](docs/screenshots/lan_step5_pc_review.png) |

| Saves | Settings (Updates and Components) |
|---|---|
| ![home2play Saves tab](docs/screenshots/saves.png) | ![home2play Settings tab](docs/screenshots/settings.png) |

| Configure a game | Adopt games from other launchers |
|---|---|
| ![home2play Configure Game dialog](docs/screenshots/configure_game.png) | ![home2play Adopt games wizard](docs/screenshots/adopt_games.png) |

Step-by-step pairing and save sync between a PC and a SteamOS device, with screenshots: [Save sync and backups](docs/SAVE_SYNC.md#option-a-direct-lan-or-tailscale-sync-step-by-step).

## Install and download (AppImage)

1. Download `home2play-<version>-x86_64.AppImage` from [GitHub Releases](https://github.com/murilogiatti/home2play/releases).
2. Open a terminal in the download folder and run:

```bash
APP=$(ls home2play-*-x86_64.AppImage | sort -V | tail -n 1)
chmod +x "$APP"
"./$APP" --version
QT_QPA_PLATFORM=offscreen "./$APP" --smoke-test
"./$APP"
```

The first line picks the newest home2play AppImage in the folder and the second makes it executable. The next two are optional checks: `--version` prints the version and `--smoke-test` starts the app without a window to confirm it loads. The last command opens home2play.

If FUSE is unavailable, run `"./$APP" --appimage-extract-and-run`. Prepare Proton and UMU online before offline use. Updates, artwork and some games may need a connection.

New to home2play? Read [Getting started](docs/GETTING_STARTED.md) next.

### Verify the download

Releases include `SHA256SUMS`, its Ed25519 signature `SHA256SUMS.sig`, `release.json`, `release.json.sig`, and Sigstore build provenance. The signed manifest records the version, filename, architecture, and SHA-256 of each AppImage.

```bash
echo "release ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAICzxaLnAqYnH2TJe2bgkF3G5f4dcXa/Vv1W4XvGGmIrF" > allowed_signers
ssh-keygen -Y verify -f allowed_signers -I release -n deckinstall-release -s SHA256SUMS.sig < SHA256SUMS
sha256sum -c SHA256SUMS
gh attestation verify "$APP" --repo murilogiatti/home2play  # APP from the step above
```

Verify `release.json` with the same public key and namespace:

```bash
ssh-keygen -Y verify -f allowed_signers -I release -n deckinstall-release -s release.json.sig < release.json
```

Compare the manifest's version with the release tag (without `v`), and check that the entry for your AppImage matches its architecture and the output of `sha256sum`.

The built-in updater downloads from this repository's GitHub Releases over HTTPS, verifies the manifest signature itself with its bundled OpenSSL (`ssh-keygen` is not needed), and checks the version, architecture, and SHA-256 before replacing the AppImage.

## Coming from DeckInstall?

- **Updating:** Version `0.51.1` updates automatically to `home2play` through the built-in updater. If you are on `0.51.0`, download the latest version manually once from [GitHub Releases](https://github.com/murilogiatti/home2play/releases).
- **Config and data folders:** On first launch, `DeckInstall` folders under `~/.config`, `~/.local/share`, `~/.local/state`, and `~/.cache` are renamed to `home2play`, and the old `DeckInstall` name stays as a symlink so existing shortcuts continue to work.
- **Game libraries:** On first launch, the internal library `~/DeckInstall` is renamed to `~/home2play` (same disk only, nothing is copied, never while a game runs), and `~/DeckInstall` stays as a symlink so Steam shortcuts and prefixes keep working. Libraries on other disks (`<disk>/DeckInstall`) stay where they are. New libraries use `home2play`.
- **Save copies:** The default folder is now `~/home2play/saves`. On startup, home2play moves the former default folder when the new one is missing or empty and leaves a symbolic link at the old path. Saves inside games and prefixes stay where they are.
- **Command and environment variables:** The CLI command is `home2play` (the `deckinstall` symlink remains). Environment variables use the `HOME2PLAY_*` names; the old `DECKINSTALL_*` names are no longer read.
- **App menu shortcut:** Desktop `.desktop` shortcuts created by AppImage integrators (such as AppManager or Gear Lever) for `DeckInstall` are automatically renamed to `home2play` with the updated icon when the AppImage launches.
- **LAN / network sync:** Existing LAN/Tailscale sync pairings need to be paired again, and both devices must run the same version.

## Guides

| Guide | What it covers |
|---|---|
| [Getting started](docs/GETTING_STARTED.md) | Download the AppImage, pick Steam or Standalone mode, install your first game and find your way around the four tabs. |
| [Library and bulk actions](docs/LIBRARY.md) | List and Covers views, columns, search and filters, favorites, Play/Stop, artwork, moving and uninstalling, and Proton or OptiScaler changes for many games at once. |
| [Installing and adopting games](docs/INSTALL_AND_ADOPT.md) | The 3-step Install game flow, Scan Folders, supported Windows installers (GOG, repacks, Inno/NSIS/MSI), which options a new install inherits, and the Adopt games wizard. |
| [Configure Game and prefix tools](docs/CONFIGURE_GAME.md) | The Mode and Executable header, Proton and rollback, launch options, OptiScaler, switching modes, Winetricks and Wine tools. |
| [Save sync and backups](docs/SAVE_SYNC.md) | Automatic save snapshots, direct LAN or Tailscale sync with saved pairings, folder sync (Syncthing, rclone, rsync, SFTP), conflicts, shared microSD cards and Ludusavi. |
| [Settings, components and cleanup](docs/SETTINGS_AND_CLEANUP.md) | Updates, components (Proton, `umu-run`, MangoHud, OptiScaler, system tools), preferences, cleanup and how to remove home2play. |
| [Troubleshooting](docs/TROUBLESHOOTING.md) | `--doctor --share`, FUSE, Flatpak Steam access, `bwrap` user namespaces, run logs, interrupted moves or adoptions, and turning off update checks. |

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

---

## Em português

**home2play — Seus jogos de Windows, em casa no Linux.**

O home2play é um app de desktop, feito para usar em tela cheia no desktop do Linux (no SteamOS, no Modo Desktop). O Modo Jogo (Gamescope), o Big Picture e similares não são suportados; os jogos instalados continuam rodando no Modo Jogo pela Steam.

O home2play instala, organiza e inicia seus jogos de Windows no Linux e no SteamOS usando Proton. Você escolhe uma pasta de jogo (extraia arquivos `.zip`, `.rar` e `.7z` antes pelo gerenciador de arquivos) ou um instalador Windows (GOG via `innoextract`, repacks FitGirl/DODI, Inno Setup, NSIS, MSI, InstallShield) e roda tudo no modo Steam (atalho não-Steam com o Proton, capa e overlay da Steam) ou no modo Autônomo (com `umu-run` e UMU-Proton, sem precisar da Steam), além de poder adotar jogos já instalados no Heroic, Lutris, Bottles, Faugus, Hydra, UMU, atalhos da Steam ou pastas avulsas.

Comece pela biblioteca de jogos externos para testar o jogo no launcher de origem. A adoção pode mover arquivos e invalidar o atalho original. Para jogar sem conexão, prepare o Proton e o UMU antes. Capas, atualizações e alguns jogos exigem rede.

No SteamOS, use o modo Steam. No Linux com modo Autônomo, mantenha o app aberto para a cópia opcional após uma sessão monitorada concluída com sucesso. Abra **Saves** para conferir sessões pendentes. Antes de desinstalar, mantenha a opção de backup marcada e copie separadamente os saves na pasta do jogo ou fora do prefixo. Confira os [limites](docs/SAVE_SYNC.md) e revise os conflitos antes de sincronizar por pasta, microSD ou rede local/Tailscale. Após uma interrupção, confira os avisos de recuperação e o histórico de operações. Use `home2play --doctor --share` para gerar um diagnóstico.

Vindo do DeckInstall? Na primeira abertura, as pastas XDG e a biblioteca interna `~/DeckInstall` são movidas para `~/home2play` com link simbólico (bibliotecas em discos externos permanecem onde estão), os saves padrão passam para `~/home2play/saves` (com link em `~/Games/saves`) e as variáveis de ambiente passam a ser só `HOME2PLAY_*` (as antigas `DECKINSTALL_*` não são mais lidas).
