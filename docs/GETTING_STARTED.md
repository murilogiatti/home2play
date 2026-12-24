# Getting started

## 1. Download and run the AppImage

The AppImage is the file you open to run home2play. On Steam Deck, switch to **Desktop Mode** first.

1. Open the [latest release](https://github.com/murilogiatti/home2play/releases/latest) and download the file ending in `.AppImage` under **Assets**.
2. Open **Downloads** in your file manager. Right-click the file and choose **Properties → Permissions**. Turn on **Allow executing file as program** or **Is executable**. The wording depends on your desktop.
3. Close Properties and double-click the file. If asked, choose **Run** or **Execute**.

Want a shortcut in your applications menu? Open the file with **Gear Lever** or another AppImage manager and choose the option to add it to the menu.

For future updates, open **Settings → Updates** in home2play.

On SteamOS, keep the file in the **Applications** folder inside your **Home** folder. Use home2play in Desktop Mode. You can start your games from Steam in Gaming Mode.

If you see an error about `fuse` or `fusermount`, see [Troubleshooting](TROUBLESHOOTING.md#the-appimage-fails-with-a-fuse-error).

## 2. Steam mode or Standalone mode

- **SteamOS** only offers **Steam mode**. If a new shortcut is missing, exit Steam completely and reopen it so home2play can finish adding the shortcut.
- **Linux PC with Steam** gives you a choice. Pick **Steam mode** to play from Steam with its overlay, or **Standalone mode** to launch directly from home2play.
- **Linux PC without Steam** uses **Standalone mode**. Start games from **Games**, your applications menu or the desktop.

Proton runs Windows games on Linux. Steam provides its own copy. Standalone mode uses UMU-Proton. To switch modes for a supported game, open **Games → Configure → Runs with**.

## 3. Install your first game

Open **Add** and choose the option that matches your game.

| What you have | What to do |
|---|---|
| A Windows installer like `setup.exe` or an `.msi` file | Choose **I have an installer**. Click **Browse…**, select the file, check the game name and library, then click **Install**. Follow the installer until it finishes. |
| A folder containing the game’s `.exe` | Choose **I have the game folder** and click **Choose folder…**. If you downloaded a `.zip`, `.rar` or `.7z` file, extract it in your file manager first. |
| A game you play in another app | Try **Games → External → Play** to keep the files where they are. To have home2play manage the game, see [step 4](#4-adopt-games-you-already-have). |

You can also drag an installer, a folder or an archive onto **Add**. Use **← Back** to change your choice.

![The Add tab with a game folder selected](screenshots/install_game.png)

Check the game name and the suggested `.exe`. If home2play picked the installer, click **Pick an executable…** and choose the file that starts the game.

Choose how to run the game (**Change** switches between Steam and Standalone) and where to store it. The internal library is the **home2play** folder inside **Home** (`~/home2play`). You can also choose a connected microSD card or USB drive. Under **More options** you can adjust artwork matching, shortcuts or Steam reopening. Click **Add to library**.

If home2play finds a matching backup, it may offer to restore it. Leave **No** selected if you’re unsure.

<details>
<summary>Where home2play looks for games and stores their settings</summary>

The folder list includes games found in Downloads, `~/Games` and locations you add in **Scan Folders…**. It refreshes when you close that dialog.

A Wine prefix is the folder that holds a game’s Windows settings and often its saves. On exFAT or NTFS drives, home2play stores the game on the drive and keeps its prefix on internal Linux storage.

For later installs, home2play remembers general preferences such as MangoHud and shader cache settings. Compatibility fixes and DLL overrides stay with the individual game.

</details>

![Confirming how the game will be added](screenshots/install_step3.png)

When the install finishes, the game appears in **Games**. Select it and click **Play**.

For more detail on each step and on supported installers, see [Installing and adopting games](INSTALL_AND_ADOPT.md).

## 4. Adopt games you already have

You can bring in games from Heroic, Lutris, Bottles, Faugus, Hydra or UMU. The wizard also accepts existing Steam shortcuts and loose game folders.

If you still have the original launcher, try **Games → External → Play** first. You can play that way without moving anything.

![The Adopt games wizard](screenshots/adopt_games.png)

1. Go to **Add** and choose **Games from other launchers**.
2. Select a game and a destination library. Review where the game, its prefix and its saves will go. Moving files can break the original launcher entry. On exFAT or NTFS, the managed prefix stays on Linux storage.
3. Click **Next** to review your choices, then **Adopt *N* game(s)**. With a valid prefix, home2play checks for saves to back up before moving files. It records the operation in a recovery journal. Shared or protected prefixes stay in place. For those prefixes, home2play copies only the saves.

## 5. A quick tour of the tabs

### Games

![The Games tab](screenshots/library_list.png)

- Press `Ctrl+F` to search by name. The filter buttons (`All`, `Steam`, `Standalone`, `External`, `★ Favorites`) narrow the list.
- The **List** and **Covers** buttons at the top right switch between the sortable list and Steam-style covers.
- Selecting a game opens its panel on the right with **Play** / **Stop**, **Configure**, **Saves**, and **More ▾** (favorite, artwork, move to another disk, add to Steam, import saves, uninstall). Closing home2play never stops a running game.
- **Configure** opens with the game’s **Runs with** and **Executable** at the top. Below them you can change Proton, shader cache, OptiScaler, Winetricks and helper `.exe` tools. **View Last Execution Log…** is there too.
- **More ▾ → Move to another disk…** moves a game to a microSD or USB library. The prefix and cache can move with it if the destination supports Linux permissions.

More in [Games and bulk actions](LIBRARY.md).

### Add

Installs new games and adopts existing ones, as described above.

### Saves

To keep a local backup, select your game in **Saves** and click **Keep a copy now**. For automatic backups after a successful Standalone session, find **Automatic copies** at the bottom of **Saves**, enable after-play copies, and leave home2play open while you play.

### Sync

To sync saves or transfer games with another PC or a SteamOS device, close the game on both devices and open the **Sync** tab on both machines (running the same version of home2play).

1. On the receiving device, pairing mode opens automatically when you have no saved devices; otherwise click **Enable pairing mode**. Note the address shown under **This device**.
2. On the other device, select the device from the list and click **Pair device**. If it doesn’t appear, enter its address manually. Use the VPN address if you’re connecting over a VPN.
3. Compare the six digits on both screens. Click **The codes match** on both if they match, or **Cancel** if they differ.
4. Select the device under **Saved devices** and click **Sync with device…** (to sync games and saves) or **Send game…**. Review any save conflicts before applying; if unsure, choose **Skip**.

See the illustrated [step-by-step guide](SAVE_SYNC.md#option-a-direct-sync-over-a-local-network-or-vpn).

The connection is encrypted with TLS 1.3 and needs no extra software. If you'd rather sync through Syncthing, rclone, rsync or SFTP, use **Sync → More ▾ → Sync with a folder…**. More in [Save sync and backups](SAVE_SYNC.md).

### Cleanup

Inspect orphan prefixes, caches, incomplete LAN transfers and leftover folders. The **Open folder** and **Back up saves (.zip)** buttons let you inspect an item and keep its saves before you remove anything.

### Settings

Use **Settings** for appearance, language, updates, backups and diagnostics. More in [Settings, components and cleanup](SETTINGS_AND_CLEANUP.md).

## 6. If something goes wrong

Open [Troubleshooting](TROUBLESHOOTING.md) and choose the problem you see. If you need to report it, use **Settings → Backup and diagnostics → Copy diagnostics**. Read the report before you post it.
