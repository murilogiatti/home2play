<picture>
  <source media="(prefers-color-scheme: light)" srcset="assets/brand/banner-light.svg">
  <img alt="home2play — Your Windows games, at home on Linux." src="assets/brand/banner-dark.svg">
</picture>

# home2play

**Your Windows games, at home on Linux.**

Use home2play to install and run Windows games on Linux and SteamOS with Proton. Start with a Windows installer, an extracted game folder or a game you already play through another launcher.

Open home2play full screen on your Linux desktop. On SteamOS, use Desktop Mode to manage your games. You can launch them from Steam in Gaming Mode, but the home2play window doesn’t support Gamescope, Big Picture or similar interfaces.

[![Latest release](https://img.shields.io/github/v/release/murilogiatti/home2play?label=latest%20release)](https://github.com/murilogiatti/home2play/releases/latest)

[Open the AppImage](#install-and-download-appimage) · [Em português](#em-português)

## How it works

1. Choose an extracted game folder or a Windows installer (`.exe` or `.msi`) from your downloads, scan folders or external drives.
2. Check the main `.exe` that home2play suggests. It sets up a separate Wine prefix for the game and configures Steam or Standalone mode.
3. Launch the game from the Library, your application menu or Steam. You’ll find available backups in **Saves**.

## Features

### Two ways to play, one library

- **Steam mode:** home2play installs the game, links its Wine prefix, and adds a non-Steam shortcut with cover artwork. Steam runs the game with its own Proton and overlay.
- **Standalone mode:** home2play runs the game itself with `umu-run` and UMU-Proton, without needing Steam. You launch from the Library, the application menu, or the desktop.

SteamOS offers Steam mode only. On desktop Linux with Steam installed, use **Configure** to switch eligible games between modes.

### Find a game

Browse your games in a sortable List view or a Steam-style Covers view, mark favorites (`★`), track playtime, and filter by `All`, `Steam`, `Standalone`, `External`, or `★ Favorites` (`Ctrl+F` to search).

### Supported installers

If your game came in an archive, unpack the `.zip`, `.rar` or `.7z` archive in your file manager first. home2play also supports GOG offline installers (via `innoextract`), FitGirl and DODI repacks, Inno Setup, NSIS, MSI and InstallShield. It looks for the main `.exe` automatically.

### Adopt what you already have

Already playing through Heroic, Lutris, Bottles, Faugus or Hydra? Try **Library → External → Play** to launch the game through its original app. You can also adopt the game and its prefix without reinstalling. The wizard supports UMU, Steam shortcuts and loose folders too. Check which files will move before you confirm. Moving them can break the original shortcut.

### Back up and sync your saves

If you enable after-play backups, leave home2play open while you play in Standalone mode. After a successful session, home2play can save a local copy. Open **Saves** to check the latest recorded session if you closed the window.

**Before uninstalling**, leave the backup option selected. Copy any saves in the game folder or elsewhere outside the Wine prefix separately. See [Coverage and limits](docs/SAVE_SYNC.md).

To sync between devices, use a shared folder (Syncthing, rclone, rsync or SFTP), a shared microSD card, or a direct connection over your local network or a VPN. Direct sync uses a 6-digit pairing code and TLS 1.3. Away from home, you can use Tailscale, ZeroTier, WireGuard, Cloudflare Mesh or another VPN that lets your devices connect to each other. Review conflicts before syncing. If you’re unsure which save to keep, leave *Skip* selected.

### Updates and diagnostics

home2play manages UMU-Proton, `umu-launcher` (`umu-run`), MangoHud and OptiScaler. The built-in updater checks digital signatures.

Run `home2play --doctor` (or `--doctor --share` to mask personal data) to check your OS, NTSync, FUSE, GPU, `bwrap` user namespaces, and Steam setup.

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

## Install and download (AppImage)

On Steam Deck, switch to **Desktop Mode** first.

1. Open the [latest release](https://github.com/murilogiatti/home2play/releases/latest) and download the file ending in `.AppImage` under **Assets**.
2. Open **Downloads** in your file manager. Right-click the file and choose **Properties → Permissions**. Turn on **Allow executing file as program** or **Is executable**. The wording depends on your desktop.
3. Close Properties and double-click the file. If asked, choose **Run** or **Execute**.

Want a shortcut in your applications menu? Open the file with **Gear Lever** or another AppImage manager and choose the option to add it to the menu.

If you see a [FUSE error](docs/TROUBLESHOOTING.md#the-appimage-fails-with-a-fuse-error), follow the troubleshooting guide.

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

| Guide | What it covers |
|---|---|
| [Getting started](docs/GETTING_STARTED.md) | Download the AppImage, pick Steam or Standalone mode, install your first game and find your way around the four tabs. |
| [Library and bulk actions](docs/LIBRARY.md) | List and Covers views, columns, search and filters, favorites, Play/Stop, artwork, moving and uninstalling, and Proton or OptiScaler changes for many games at once. |
| [Installing and adopting games](docs/INSTALL_AND_ADOPT.md) | The 3-step Install game flow, Scan Folders, supported Windows installers (GOG, repacks, Inno/NSIS/MSI), which options a new install inherits, and the Adopt games wizard. |
| [Configure Game and prefix tools](docs/CONFIGURE_GAME.md) | The Mode and Executable header, Proton and rollback, launch options, OptiScaler, switching modes, Winetricks and Wine tools. |
| [Save sync and backups](docs/SAVE_SYNC.md) | Automatic save snapshots, direct sync over a local network or VPN with saved pairings, folder sync (Syncthing, rclone, rsync, SFTP), conflicts, shared microSD cards and Ludusavi. |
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

Com o home2play, você instala e roda jogos de Windows no Linux usando o Proton. Abra o aplicativo em tela cheia na área de trabalho. No SteamOS, gerencie os jogos no Modo Desktop e inicie as partidas pela Steam no Modo Jogo. A janela do home2play não oferece suporte ao Gamescope, ao Big Picture ou a interfaces semelhantes.

### Como abrir o home2play

1. Abra a [versão mais recente](https://github.com/murilogiatti/home2play/releases/latest) e, na seção **Assets**, baixe o arquivo que termina em `.AppImage`.
2. Na pasta **Downloads**, clique com o botão direito no arquivo e abra **Propriedades → Permissões**. Marque **Permitir executar como programa** ou **É executável**, dependendo do sistema.
3. Feche a janela de propriedades e dê dois cliques no arquivo. Se aparecer uma confirmação, escolha **Executar**.

Quer abrir pelo menu de aplicativos? Abra o arquivo com o **Gear Lever** ou outro gerenciador de AppImages e escolha a opção de adicioná-lo ao menu.

### Primeiro jogo

Se você já tem a pasta do jogo, selecione-a em **Instalar jogo**. Extraia arquivos `.zip`, `.rar` e `.7z` pelo gerenciador de arquivos antes de começar. Também dá para usar instaladores offline da GOG com `innoextract`, repacks FitGirl e DODI e instaladores Inno Setup, NSIS, MSI e InstallShield.

No modo Steam, o home2play cria um atalho de jogo externo com capa. A Steam fornece o Proton e o overlay. Esse é o único modo disponível no SteamOS. No Linux com modo Autônomo, você pode jogar sem a Steam usando `umu-run` e UMU-Proton.

Já joga pelo Heroic, Lutris, Bottles, Faugus ou Hydra? Procure o jogo na biblioteca de jogos externos e tente abri-lo pelo launcher de origem. Se preferir que o home2play gerencie a instalação, use a opção de adoção. Ela também aceita prefixos do UMU, atalhos da Steam e pastas avulsas. Confira quais arquivos vão mudar de lugar. O atalho original pode parar de funcionar.

Para jogar offline, prepare o Proton e o UMU enquanto tiver conexão. Capas, atualizações e alguns jogos exigem acesso à internet.

### Saves e sincronização

Se os dois aparelhos estão no mesmo Wi-Fi ou na mesma rede cabeada, você pode sincronizar os saves diretamente. Fora de casa, use uma VPN que permita a conexão entre os aparelhos, como Tailscale, ZeroTier, WireGuard ou Cloudflare Mesh. Se o outro aparelho não aparecer na lista, digite o IP que a VPN atribuiu a ele.

Se você ativou a cópia automática após jogar, deixe o home2play aberto durante a partida no modo Autônomo. Quando o jogo termina sem erros, o aplicativo pode guardar uma cópia local. Se você fechou a janela, abra **Saves** para conferir a última sessão registrada.

**Antes de desinstalar**, mantenha a opção de backup marcada. Copie à parte os saves que ficam na pasta do jogo ou fora do prefixo. Confira os [limites](docs/SAVE_SYNC.md) e revise os conflitos antes de sincronizar por pasta, microSD, rede local ou VPN.

Se uma operação for interrompida, consulte os avisos de recuperação e o histórico. Para gerar um diagnóstico, use `home2play --doctor --share`.

**Se você usava o DeckInstall**, na primeira abertura o aplicativo renomeia as pastas XDG e deixa links simbólicos nos caminhos antigos. A biblioteca interna passa de `~/DeckInstall` para `~/home2play` no mesmo disco. As bibliotecas em discos externos ficam onde estão.

O novo local padrão das cópias de saves é `~/home2play/saves`. Se essa pasta estiver vazia ou ainda não existir, o aplicativo move as cópias e deixa um link em `~/Games/saves`. Se você usa variáveis de ambiente, passe a usar `HOME2PLAY_*`. O aplicativo deixou de ler `DECKINSTALL_*`.
