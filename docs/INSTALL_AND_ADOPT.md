# Installing and adopting games

The **Add** tab opens with three cards and a drop zone (**Or drop an installer, a folder or an archive here**):

| Card | Use it when | What happens |
|---|---|---|
| **I have an installer** | You have an `.exe`, `.msi`, GOG installer or a `.zip`/`.7z` archive. | Unpacks the archive or runs the installer in a Proton prefix, then lets you add the game to the library. |
| **I have the game folder** | The game is already installed or extracted in a folder on your disk. | The folder is added to the library without an installer: copied, moved or used where it is. |
| **Games from other launchers** | Heroic, Lutris, Bottles or Steam already has it. | The adopt wizard opens (see [Adopting games](#2-adopting-games-you-already-have)). |

Drop an installer, a folder or an archive on the page to open the matching card; nothing runs until you confirm on the next screen. If you pick a folder on the installer screen or an installer on the folder screen, home2play asks whether you want to switch. Use **← Back** to return to the cards.

Step 3 of [Getting started](GETTING_STARTED.md) has a shorter walkthrough.

## 1. The install steps

![home2play Add tab](screenshots/install_game.png)

The add flow has two steps, shown at the top: **Choose** and **Confirm**.

### Installer step and folder step

If you have an installer, choose the file, check the game name, select a library and click **Install**. When the installer finishes, home2play opens the folder step with the game selected.

If you already have the game folder, start at that step. Check the executable and the options below, then click **Add to library**.

### Folder step: pick the game folder

After the library loads, home2play scans for games on its own, but only in the folders listed in **Scan Folders…**. By default that's your Downloads folder (the one your desktop sets, whatever its name in your language) and `~/Games`, if they exist. Each folder can hold game folders, or be a game folder itself. Scanning skips hidden folders, prefixes and caches, and has time limits; if a scan hits a limit, results are marked as partial.

- Only Windows games show up. A store marker (GOG, Epic, Steam, itch) makes a folder a game right away; otherwise home2play looks for graphics API imports or a known engine. The **Why** column shows the reason. Tick **Also show other programs found** to see other Windows programs and installers too.
- If home2play gets one wrong, select it and click **Not a game** (or **It’s a game** among the other programs), or **Ignore this folder** to hide it. home2play remembers the choice, even if the disk mounts somewhere else, and you can undo it under **Decisions** in **Scan Folders…**.
- MicroSD cards and USB disks are not searched on their own. **Scan Folders…** lists them under **Connected drives**; click **Add** to search one. When a new disk is connected, home2play tells you once.
- Click **Scan Folders…** to add your own folders (**Add Folder…**), remove one (**Remove**) or bring the defaults back (**Restore Defaults**). Changes are saved as you make them, and home2play rescans the list once when you close the dialog.

![The Scan Folders dialog](screenshots/scan_folders.png)

You can also click **Choose folder…** to pick a game folder, **Pick an executable…** for a single `.exe`, or drag a game folder or Windows installer (`.exe` or `.msi`) onto the page.

- home2play unpacks `.zip` and `.7z` archives directly. For `.rar` archives, extract them with your file manager first.
- Only Windows games work. Native Linux binaries and `.sh` installers are refused, and home2play tells you why.
- In the installer step, click **Install**. It unpacks or runs the installer into the library you chose there, and then you finish adding the game.

### Supported Windows installers

| Installer | What home2play does |
|---|---|
| Extracted game folder | Ranks the 32-bit and 64-bit `.exe` files (skipping helpers and redistributables), copies the folder or uses it in place, and creates the manifest and prefix. |
| GOG offline installer | Unpacks it directly with `innoextract` if you have it installed. If `innoextract` is missing or fails, it runs the installer through Proton instead. When it finds GOG product data, it sets `STORE=gog` and uses the matching `umu` `GAMEID`, or `umu-default` if there isn't one. |
| FitGirl or DODI repack | Runs it with `WINE_LARGE_ADDRESS_AWARE=0` in a throwaway installer prefix. That prefix only sees three Wine drives: `C:`, the installer folder (`I:`) and the library (`D:`). If `unarc.dll` fails, you get a clear message. |
| Inno Setup, NSIS, MSI, InstallShield | Runs it through Proton. Inno Setup gets `/DIR=` pointing at the library, and MSI files run through `msiexec`. |

For a failed installation, turn on **Installer diagnostics for this session** in **Settings** and retry. The installer panel shows the log path under `$XDG_DATA_HOME/home2play/logs/installers` (normally `~/.local/share/home2play/logs/installers`). Each Wine run gets a separate owner-only file capped at 16 MiB. Logs remain on disk after you close the app. Review paths and command arguments before sharing. The option resets when you restart home2play.

The drive letters keep an installer from wandering into the rest of your disk by mistake. They don't stop a hostile one, because Windows programs can still reach Linux files directly. When home2play runs an installer through `umu-run` (no Steam Proton on the computer), it adds a container. The installer can't see your home folder, and it gets throwaway copies of Proton and the Steam Runtime, so nothing it changes there survives the install. With Steam's Proton, the installer runs without that container. Either way, only run installers you trust.

If `innoextract` is missing on your system, install it with your distro's package manager (or let home2play fall back to running the GOG installer through Proton).

### Game name, duplicates and warnings

- Under **What was found**, check the **Game name** and **Executable**. If home2play picked the wrong `.exe`, use **Pick an executable…**. You can change it later too, from the header at the top of **Configure**.
- If the title or a `steam_appid.txt` file matches a Steam Store game, you see a preview of its artwork.
- If your library already has a game with the same folder, Steam AppID or name, home2play warns you and shows where the existing copy is. *Cancel* is the default, but you can still install a second copy.
- If the game ships files from a known kernel or Windows anti-cheat, home2play warns you before installing. These games often won't run on Linux.
- After installation, home2play may offer to restore a matching save snapshot or an imported Ludusavi backup. If several backup histories match, it won’t pick one for you. *No* is the default when you’re offered a restore.

<a id="where-and-how-it-runs"></a>

### How it will be added

![Confirm step of the Add tab](screenshots/install_step3.png)

- **Mode (Steam or Standalone).** Shows the recommended mode (**Runs with Steam** or **Runs standalone**); click **Change** to switch between them. Steam mode uses Steam's own Proton by default. Standalone mode uses UMU-Proton by default. SteamOS only offers Steam mode, and systems without Steam only offer Standalone mode. In Standalone mode, if UMU-Proton or `umu-launcher` is missing and internet cannot be confirmed, home2play warns you and lets you **Continue anyway** (*Cancel* is the default). Local Proton (GE or Steam) and GOG installers unpacked with `innoextract` do not need internet.
- **Library.** Pick internal storage (`~/home2play`) or a mounted local microSD card or USB disk (`<disk>/home2play`). On `exFAT` or `NTFS`, game files go on the external disk and the Wine prefix stays on internal storage. Network mounts (SMB/CIFS, NFS, SSHFS, rclone, GVFS, 9p) and unmounted `autofs` points are ignored so disk checks do not stall on offline shares; to copy a game from another computer, use **Send (LAN)** or **Install from device…** instead.
- **Keep in current folder.** Leaves an extracted folder where it is instead of moving or copying it into `Games/`. The button then reads **Add to library (keep files where they are)**.
- **Progress and cancellation.** Standalone file copies show progress and can be canceled. Canceling before completion leaves the source intact; after the point of no return the operation finishes and reports completion. Closing home2play while a write operation is running asks first.
- **More options.** **More options** lets you adjust the Steam match for artwork, choose Standalone shortcuts (application menu, desktop, or both), toggle **Reopen Steam after adding (Steam only)**, or review the launch presets applied to the new game. You can change launch options later in **Games → Configure**.

home2play also detects OnlineFix, Goldberg and CODEX and sets the DLL overrides that game needs.

### Recovery after an interruption

When home2play starts again, it removes the temporary workspaces it created for an interrupted Windows installer. For a game that was being registered, home2play checks for the new manifest in the destination. If the manifest was never written successfully, it restores moved files to their original location and removes the integration files it created. If the manifest is valid, it finishes the library registration and creates the requested application menu and desktop shortcuts. A pending recovery is retried the next time you open home2play with the affected disks connected.

Completed installations and adoptions appear under **Cleanup → History**.

### What a new install inherits

A new install starts with the general preferences you used last time:

- MangoHud (FPS and hardware overlay)
- shader cache

Per-game compatibility workarounds, such as NVAPI, fsync or OpenGL switches, and DLL overrides are never carried over. They fix one specific game and could break the next one. The summary under **More options** shows which options will be applied, and you can change any of them later in **Configure**.

## 2. Adopting games you already have

If you still have the original launcher, try **Games → External → Play**. You can play without moving the game or its prefix.

To let home2play manage the game, open **Add** and choose **Games from other launchers**.

![The Adopt games wizard listing two Heroic games](screenshots/adopt_games.png)

It finds games from:

- Hydra, including games inside `drive_c`
- Heroic
- Lutris
- Bottles
- Faugus Launcher (native or Flatpak)
- UMU prefixes
- Existing non-Steam shortcuts in Steam
- Loose folders (add one with **Add loose folder…**)

For each game you decide:

- whether to move the game folder or leave it in place (when that's possible)
- whether to move its prefix or only copy the saves. Shared or protected prefixes always stay put and only their saves are copied.
- which Proton version to use
- whether to keep or remove an existing Steam shortcut

Click **Next** and check where the files and saves will go. Moving the game or its prefix can break the original launcher entry. If you choose an exFAT or NTFS drive, the managed prefix stays on Linux storage. Click **Adopt *N* game(s)** when you’re ready.

If the game has a valid prefix, home2play checks for saves to back up before moving files. It records the adoption in `~/.local/state/home2play/adoptions/` so it can try to undo a failed operation. If a power outage interrupts the move or recovery can’t finish, you’ll see a warning the next time you open home2play. When it can’t tell which copy to keep, it leaves both in place.
