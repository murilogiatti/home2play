# Installing and adopting games

The **Install game** tab opens on one question, **What do you have?**, with three cards:

| Card | Use it when | What happens |
|---|---|---|
| **I have an installer** | You have a `setup.exe` or `.msi` (GOG, Inno Setup, NSIS, repacks). | The installer runs in a Proton prefix, then you add the installed game to the library. |
| **I have the game folder ready** | The game is already extracted and its `.exe` is inside. | The folder is added to the library without an installer: copied, moved or used where it is. |
| **It is already installed in another app** | Heroic, Lutris, Faugus, Bottles or an existing Wine prefix has it. | The adopt wizard opens (see [Adopting games](#2-adopting-games-you-already-have)). |

You can also drop an installer or a folder on the page, and home2play opens the matching card. `.zip`, `.rar` and `.7z` files are not opened: extract them with your file manager first. Each card opens a step with **← Back** to return to the cards. If the path you pick fits the other card (a folder in the installer step, or an installer in the folder step), home2play shows a warning with a button to switch. It never decides on its own.

If you just want the short version, see step 3 of [Getting started](GETTING_STARTED.md). This guide explains every option.

## 1. The install steps

![home2play Install game tab](screenshots/install_game.png)

### Installer step and folder step

The installer step needs a source, a name and a library; click **Install** to run it. The folder step adds the game list, the executable and the options below; click **Add to library** to finish. After an installer finishes, home2play opens the folder step with the installed game ready.

### Folder step: pick the game folder

home2play scans for games on its own after the Library finishes loading, but only in the folders listed in **Scan Folders…**. By default that's your Downloads folder (the one your desktop sets, whatever its name in your language) and `~/Games`, if they exist. Each folder can hold game folders, or be a game folder itself. Scanning skips hidden folders, prefixes and caches, and has time limits; if a scan hits a limit, results are marked as partial.

- Only Windows games show up. A store marker (GOG, Epic, Steam, itch) makes a folder a game right away; otherwise home2play looks for graphics API imports or a known engine. The **Why** column shows the reason. Tick **Also show other programs found** to see other Windows programs and installers too.
- If home2play gets one wrong, select it and click **Not a game** (or **It’s a game** among the other programs), or **Ignore this folder** to hide it. home2play remembers the choice, even if the disk mounts somewhere else, and you can undo it under **Decisions** in **Scan Folders…**.
- MicroSD cards and USB disks are not searched on their own. **Scan Folders…** lists them under **Connected drives**; click **Add** to search one. When a new disk is connected, home2play tells you once.
- Click **Scan Folders…** to add your own folders (**Add Folder…**), remove one (**Remove**) or bring the defaults back (**Restore Defaults**). Changes are saved as you make them, and home2play rescans the list once when you close the dialog.

![The Scan Folders dialog](screenshots/scan_folders.png)

You can also click **Choose folder…** to pick a game folder, **Pick an executable…** for a single `.exe`, or drag a game folder or Windows installer (`.exe` or `.msi`) onto the page.

- home2play does not open `.zip`, `.rar` and `.7z` files. Extract them with your file manager first.
- Only Windows games work. Native Linux binaries and `.sh` installers are refused, and home2play tells you why.
- In the installer step, click **Install**. It unpacks or runs the installer into the library you chose there, and then you finish adding the game.

### Supported Windows installers

| Installer | What home2play does |
|---|---|
| Extracted game folder | Ranks the 32-bit and 64-bit `.exe` files (skipping helpers and redistributables), copies the folder or uses it in place, and creates the manifest and prefix. |
| GOG offline installer | Unpacks it directly with `innoextract` if you have it installed. If `innoextract` is missing or fails, it runs the installer through Proton instead. When it finds GOG product data, it sets `STORE=gog` and uses the matching `umu` `GAMEID`, or `umu-default` if there isn't one. |
| FitGirl or DODI repack | Runs it with `WINE_LARGE_ADDRESS_AWARE=0` in a throwaway installer prefix. That prefix only sees three Wine drives: `C:`, the installer folder (`I:`) and the library (`D:`). If `unarc.dll` fails, you get a clear message. |
| Inno Setup, NSIS, MSI, InstallShield | Runs it through Proton. Inno Setup gets `/DIR=` pointing at the library, and MSI files run through `msiexec`. |

The drive letters keep an installer from wandering into the rest of your disk by mistake, but they don't stop a hostile one: Windows programs can still reach Linux files directly. When home2play runs an installer through `umu-run` (no Steam Proton on the computer), it adds a container. The installer can't see your home folder, and it gets throwaway copies of Proton and the Steam Runtime, so nothing it changes there survives the install. With Steam's Proton, the installer runs without that container. Either way, only run installers you trust.

You can install `innoextract` from the **Components** card in **Settings** if it's missing. It's listed there as the tool for GOG installers.

### Game and warnings

- Check the **Game name** and **Executable**. If home2play picked the wrong `.exe`, use **Pick an executable…**. You can change it later too, from the header at the top of **Configure**.
- If the title or a `steam_appid.txt` file matches a Steam Store game, you see a preview of its artwork.
- If your library already has a game with the same folder, Steam AppID or name, home2play warns you and shows where the existing copy is. *Cancel* is the default, but you can still install a second copy.
- If the game ships files from a known kernel or Windows anti-cheat, home2play warns you before installing. These games often won't run on Linux.
- If home2play already has a save snapshot or an imported Ludusavi backup for the game, it offers to restore it after the install. *No* is the default.

### Where and how it runs

![Step 3 of the Install game tab](screenshots/install_step3.png)

- **Library.** Pick internal storage (`~/home2play`) or a mounted microSD card or USB disk (`<disk>/home2play`). An existing `~/DeckInstall` library moves to `~/home2play` on first launch; `<disk>/DeckInstall` libraries stay in place and keep working. On `exFAT` or `NTFS`, game files go on the external disk and the Wine prefix stays on internal storage.
- **Keep in current folder.** Leaves an extracted folder where it is instead of moving or copying it into `Games/`. The button then reads **Add to library (keep files where they are)**.
- **Runs with.** Steam mode uses Steam's own Proton by default. Standalone mode uses UMU-Proton by default. SteamOS only offers Steam mode, and systems without Steam only offer Standalone mode. In Standalone mode, if UMU-Proton or `umu-launcher` is missing and internet cannot be confirmed, home2play warns you and lets you **Continue anyway** (*Cancel* is the default). Local Proton (GE or Steam) and GOG installers unpacked with `innoextract` do not need internet.
- **Progress and cancellation.** Standalone file copies show progress and can be canceled. Canceling before completion leaves the source intact; after the point of no return the operation finishes and reports completion. Closing home2play while a write operation is running asks first.
- **Launch.** Shows the launch options the game starts with: the general preferences from your last install (see below). Change them later in **Library > Configure**.
- **Shortcuts on completion.** Steam mode adds a Steam shortcut and offers **Reopen Steam after adding (Steam only)**. Standalone mode can add an application menu shortcut, a desktop shortcut or both.

home2play also detects OnlineFix, Goldberg and CODEX and sets the DLL overrides that game needs.

### Recovery after an interruption

When home2play starts again, it removes the temporary workspaces it created for an interrupted Windows installer. For a game that was being registered, home2play checks for the new manifest in the destination. If the manifest was never written successfully, it restores moved files to their original location and removes the integration files it created. If the manifest is valid, it finishes the library registration and creates the requested application menu and desktop shortcuts. A pending recovery is retried the next time you open home2play with the affected disks connected.

Completed installations and adoptions appear under **Settings > Cleanup Candidates > History**.

### What a new install inherits

To save you clicks, a new install starts with the general preferences you used last time:

- MangoHud (FPS and hardware overlay)
- shader cache

Per-game compatibility workarounds, such as NVAPI, fsync or OpenGL switches, and DLL overrides are never carried over. They fix one specific game and could break the next one. The summary under **Launch** shows which options will be applied, and you can change any of them later in **Configure**.

## 2. Adopting games you already have

Choose **It is already installed in another app** on the **Install game** tab to bring in games installed somewhere else.

Try **Library → External → Play** first when the original launcher is available. Adoption can move the game and prefix, which can break the original entry. Review the destination and save locations before confirming. On exFAT or NTFS the managed prefix stays on Linux storage.

![The Adopt games wizard listing two Heroic games](screenshots/adopt_games.png)

It finds games from:

- Hydra, including games inside `drive_c`
- Heroic
- Lutris
- Bottles
- Faugus Launcher (native or Flatpak)
- UMU prefixes
- Old Steam shortcuts
- Loose folders (add one with **Add loose folder…**)

For each game you decide:

- whether to move the game folder or leave it in place (when that's possible)
- whether to move its prefix or only copy the saves. Shared or protected prefixes always stay put and only their saves are copied.
- which Proton version to use
- whether to keep or remove an existing Steam shortcut

Then click **Next** to review your choices and **Adopt *N* game(s)** to start.

Before it starts, home2play takes a save snapshot if the game has a valid prefix. It writes a crash journal to `~/.local/state/home2play/adoptions/` and tries to undo everything if something goes wrong. If the power goes out halfway or the undo doesn't finish, home2play warns you the next time it starts. It never deletes copies when it can't tell which one is right.

## 3. Moving old `~/Games` installs

Older versions of home2play put games in `~/Games`. If home2play finds games there, it offers to move them into your current library when it starts. It takes a save snapshot first and keeps a migration journal so it can roll back if the move fails.
