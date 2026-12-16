# Troubleshooting

## Where to start

- **The AppImage won’t open.** Right-click it, open **Properties → Permissions** and make sure it can run as a program. If the message mentions FUSE, [try these steps](#the-appimage-fails-with-a-fuse-error).
- **A game won’t open.** [Check the game’s launch log](#a-game-fails-to-start-or-closes-right-away).
- **The other device doesn’t appear.** [Check the pairing window and network](#direct-save-sync-cannot-connect).

To get a system report, open **Settings → Backup and diagnostics → Copy diagnostics**. Paste it into a text editor and read it before you share it.

<a id="run---doctor-first"></a>

<details>
<summary>Get the report from a terminal if home2play won’t open</summary>

Open a terminal in the folder containing the AppImage. Keep only one home2play version in that folder when using these commands.

This command checks your OS, NTSync, FUSE, GPU, `bwrap` user namespaces, Steam installs, runtimes, libraries and helper tools.

```bash
./home2play-*-x86_64.AppImage --doctor
```

Add `--share` before you post the report in a GitHub issue. It masks your home folder, username, hostname, drive labels and Steam account names.

```bash
./home2play-*-x86_64.AppImage --doctor --share
```

The command returns `0` when the checks pass, `1` for warnings and `2` for failures.

Under `system / ntsync`, `active` means you can read and write `/dev/ntsync`. If you see `available` or `no_access`, check **Settings → Backup and diagnostics** for **Enable NTSync**.

</details>

## The AppImage fails with a FUSE error

If the error mentions `fuse` or `fusermount`, install FUSE 3 with the command for your distribution.

- Ubuntu or Debian uses `sudo apt install fuse3`.
- Fedora uses `sudo dnf install fuse3`.
- Arch or Manjaro uses `sudo pacman -S fuse3`.

You can also run the AppImage without FUSE.

```bash
./home2play-*-x86_64.AppImage --appimage-extract-and-run
```

## Flatpak Steam cannot see your games

Flatpak Steam runs in a sandbox, so it may not be allowed to read `~/home2play` or an external disk.

home2play notices this and offers to give Steam access with `flatpak override --user`. Each override is saved in `system-changes.json` and undone if you remove home2play.

Snap Steam is not supported. `--doctor` flags it.

## home2play is using the wrong Steam installation

If you have both native and Flatpak Steam, home2play uses the one that's running. If neither is running, it uses the first one with a logged-in user. To select the Flatpak installation explicitly, launch home2play with its Steam root.

```bash
HOME2PLAY_STEAM_ROOT=~/.var/app/com.valvesoftware.Steam/.local/share/Steam ./home2play-*-x86_64.AppImage
```

## `umu-run` fails with a user namespace or `bwrap` error

On Ubuntu 24.04 and newer, and on some hardened distros, AppArmor blocks the unprivileged user namespaces that `bwrap` needs. Both `umu-run` and the Steam Linux Runtime use `bwrap`.

Run `--doctor` and look at the `sandbox / userns` check. If home2play detects this block during a launch, follow the fix in the dialog. It adds a dedicated `/etc/apparmor.d/bwrap` profile and records the undo command in `system-changes.json`.

## A game fails to start or closes right away

1. Select the game in **Games**, click **Configure**, then click **View Last Execution Log…**. Managed games keep up to five runs under `~/.local/share/home2play/logs/<game id>/`. `run.log` is the most recent and includes the start time and exit code. A Steam shortcut can also show the older `<game name>.log` file when available.
2. If the problem began after a Proton update, try **Use previous version** in **Configure Game**.
3. On a laptop with two GPUs, open MangoHud (in **Configure Game**) to see which GPU the game runs on. DirectX games use the dedicated GPU on their own.

<a id="lan-or-tailscale-save-sync-cannot-connect"></a>

## Direct save sync cannot connect

1. Keep the **Sync saves on the local network** window (**Saves → Pair a device…**) open on both devices and check that both are running the same home2play version.
2. For a first connection, pairing mode opens automatically on the receiving device when there are no saved devices (otherwise click **Enable pairing mode**), then select it under **Devices in pairing mode** on the other. If it does not appear, enter one of its displayed addresses. For a VPN, enter the receiving device’s VPN IP and check that the VPN allows connections between devices. Pairing mode closes after two minutes. If the six digits differ, cancel on both screens and try again.
3. For automatic discovery, allow incoming UDP port `28842` on the device in pairing mode. For pairing and sync, allow the displayed TCP port (default `28842`). Guest Wi-Fi may block broadcasts or connections between devices.
4. If the receiving device’s IP changed, select it under **Saved devices** and click **Edit address**. If its certificate changed after a reinstall, use **Forget device** on both devices and pair again.

If you connect successfully but see no saves, check that the device with the saves published them to its LAN replica and that the review window points to the replica. Its default location is `~/home2play/saves/lan_sync_replica`. See [Direct sync over a local network or VPN](SAVE_SYNC.md#option-a-direct-sync-over-a-local-network-or-vpn).

## Moonlight connects but the Wayland stream is blank

1. On the Linux host, open Sunshine's **Troubleshooting** tab and check the log for a display capture or KMS permission error.
2. For KMS capture on Wayland, install the native Sunshine package for your distribution. The Sunshine AppImage lacks KMS support. See [Sunshine's Linux package instructions](https://docs.lizardbyte.dev/projects/sunshine/latest/md_docs_2getting__started.html#appimage).
3. If your native Sunshine build reports that KMS needs `cap_sys_admin`, follow the KMS setup for that build. For releases that require manual setup, Sunshine documents `sudo setcap cap_sys_admin+p "$(readlink -f "$(command -v sunshine)")"` on the installed native binary. Restart Sunshine in your Wayland session and try the Desktop stream in Moonlight again. See [Sunshine's KMS setup instructions for builds that require `setcap`](https://docs.lizardbyte.dev/projects/sunshine/v2025.922.195653/md_docs_2getting__started.html#kms-capture).

## A move or adoption was interrupted

After an interrupted move or adoption, a warning bar shows the destination folder, the source folder for a move, and the journal under `~/.local/state/home2play/relocations/` or `adoptions/`. home2play keeps both copies when it cannot tell which one is complete.

Check both folders. If the target disk was unplugged, mount it and restart home2play first. Once your files look right, delete the journal file named in the warning.

## Turn off automatic update checks

Untick **Check once a day when home2play opens** in **Settings → Updates**, or set `HOME2PLAY_NO_UPDATE_CHECK=1`. You can still use **Check now** to check manually.

## Remove home2play

Scroll to **Remove home2play data** at the bottom of **Settings**, click **Remove home2play from this PC…** and choose what to remove. The dialog lists what will be removed and what will be kept. For recorded changes that need root to undo, it shows the commands saved in `system-changes.json`. Your games and saves stay on disk. See [Remove home2play from this PC](SETTINGS_AND_CLEANUP.md#remove-home2play-from-this-pc).
