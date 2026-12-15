# Getting started

Allow about five minutes to set up home2play, plus the time it takes to copy or install your game.

## On Steam Deck, switch to **Desktop Mode** first.

1. Open the [latest release](https://github.com/murilogiatti/home2play/releases/latest) and download the file ending in `.AppImage` under **Assets**.
2. Open **Downloads** in your file manager. Right-click the file and choose **Properties → Permissions**. Turn on **Allow executing file as program** or **Is executable**. The wording depends on your desktop.
3. Close Properties and double-click the file. If asked, choose **Run** or **Execute**.

Want a shortcut in your applications menu? Open the file with **Gear Lever** or another AppImage manager and choose the option to add it to the menu.

For future updates, open **Settings → Updates** in home2play.

> home2play is a desktop app: open it on the Linux desktop (on SteamOS, in Desktop Mode) and use it full screen. Gaming Mode (Gamescope), Big Picture and similar are not supported. The games you install still play from Gaming Mode through Steam.
>
> On SteamOS, put the AppImage in `~/Applications/`. Steam shortcut changes made while Steam is running wait in a queue until you close Steam.
>
> If the AppImage complains about `fuse` or `fusermount`, see [Troubleshooting](TROUBLESHOOTING.md#the-appimage-fails-with-a-fuse-error).

## 2. Steam mode or Standalone mode

On SteamOS, use Steam mode. On a Linux PC without Steam, use Standalone mode. If you have Steam installed on a Linux desktop, you can choose either mode.

| Mode | Use it for | How the game runs |
|---|---|---|
| Steam mode | SteamOS (where it's the only option), and desktop users who start games from Steam | home2play installs the game, links its Wine prefix (`compatdata`) and adds a Steam shortcut. Steam runs it with its own Proton and overlay. |
| Standalone mode | Desktop Linux without Steam, or games you want to keep outside Steam | home2play runs the game itself with `umu-run` and UMU-Proton. You start it from the Library, the application menu or the desktop. |

Choose Steam mode if you want the Steam overlay or usually play from the couch with a controller. To change modes for a supported game, go to **Library > Configure** and look for **Runs with** at the top.

## 3. Install your first game

Open the **Install game** tab. It starts with one question, **What do you have?**, and three cards:

- **I have an installer**: a `setup.exe` or `.msi` (GOG, Inno Setup, NSIS, repacks). It runs in a Proton prefix.
- **I have the game folder ready**: an already extracted game with its `.exe` inside. It is added to the library without an installer.
- **It is already installed in another app**: Heroic, Lutris, Faugus, Bottles or an existing Wine prefix. This opens the adopt wizard (see step 4).

You can also drop an installer or a folder on the page; home2play opens the matching card. `.zip`, `.rar` and `.7z` files are not opened: extract them with your file manager first. Each card opens a short step with **← Back** to return to the cards. If the file you choose fits the other card, home2play says so and offers a button to switch; it never switches by itself.

![The Install game tab, folder step, with a game selected](screenshots/install_game.png)

1. **Installer:** click **Browse…** (or drop the file), check the name, choose the library and click **Install**. When the installer finishes, home2play moves on to adding the installed game to the library.
2. **Game folder:** click **Choose folder…**, pick a game from the list, or use **Pick an executable…**. The list shows games found in your Downloads folder, `~/Games` and the folders you add in **Scan Folders…**, where you can also add a microSD card or USB disk. It refreshes once when you close that dialog. Make sure the name and executable are right.
3. Choose where and how it runs. Pick the mode and the disk: your internal library (`~/home2play`) or a mounted microSD card or USB disk (`<disk>/home2play`). An existing `~/DeckInstall` library moves to `~/home2play` on first launch. Then click **Add to library**.
   - On `exFAT` or `NTFS` disks, game files go on the external disk and the Wine prefix stays on internal Linux storage.
   - From your second install on, home2play reuses your general preferences from last time (MangoHud and shader cache). It never copies one game's compatibility fixes or DLL overrides to another.
   - If home2play can match a save snapshot or Ludusavi backup to your game, it may offer to restore it. *No* is the default.

![Step 3: where and how the game runs](screenshots/install_step3.png)

When the install finishes, the game appears in the **Library**. Select it and click **Play**.

For more detail on each step and on supported installers, see [Installing and adopting games](INSTALL_AND_ADOPT.md).

## 4. Adopt games you already have

You can bring in games from Heroic, Lutris, Bottles, Faugus, Hydra or UMU. The wizard also accepts old Steam shortcuts and loose game folders.

If you still have the original launcher, try **Library → External → Play** first. You can play that way without moving anything.

![The Adopt games wizard](screenshots/adopt_games.png)

1. Go to **Install game** and choose **It is already installed in another app**.
2. Select a game and a destination library. Review where the game, its prefix and its saves will go. Moving files can break the original launcher entry. On exFAT or NTFS, the managed prefix stays on Linux storage.
3. Click **Next** to review your choices, then **Adopt *N* game(s)**. With a valid prefix, home2play checks for saves to back up before moving files. It records the operation in a recovery journal. Shared or protected prefixes stay in place. For those prefixes, home2play copies only the saves.

## 5. A quick tour of the four tabs

### Library

![The Library tab](screenshots/library_list.png)

- Press `Ctrl+F` to search by name. The filter buttons (`All`, `Steam`, `Standalone`, `External`, `★ Favorites`) narrow the list.
- The **List** and **Covers** buttons at the top right switch between the sortable list and Steam-style covers.
- **Play** and **Stop** work like Steam. Closing home2play never stops a running game.
- **Configure** opens with the game’s **Runs with** and **Executable** at the top. Below them you can change Proton, shader cache, OptiScaler, Winetricks and helper `.exe` tools. **View Last Execution Log…** is there too.
- **Move to another disk…** moves a game to a microSD or USB library. The prefix and cache can move with it if the destination supports Linux permissions.

More in [Library and bulk actions](LIBRARY.md).

### Install game

Installs new games and adopts existing ones, as described above.

### Saves

To keep a local backup, select your game in **Saves** and click **Keep a copy now**. For automatic backups after a successful Standalone session, enable after-play copies and leave home2play open while you play.

To sync with another PC or a SteamOS device, close the game on both devices and use **Sync on LAN…**.

1. Open **Saves > Sync on LAN…** on both devices. Both must run the same version of home2play.
2. On the receiving device, pairing mode opens automatically when you have no saved devices; otherwise click **Enable pairing mode**. Note the address shown under **This device**.
3. On the other device, enter that address (or the receiving device’s VPN IP if you’re on different networks) and click **Pair device**.
4. Compare the six digits on both screens. Click **The codes match** on both if they match, or **Cancel** if they differ.
5. Select the device under **Saved devices** and click **Sync**. Review the plan and click **Sync Now**. In a conflict, pick which device's save to keep.

There's an illustrated [step-by-step guide](SAVE_SYNC.md#option-a-direct-sync-over-a-local-network-or-vpn).

The connection is encrypted with TLS 1.3 and needs no extra software. If you'd rather sync through Syncthing, rclone, rsync or SFTP, use **Sync with a folder…**. More in [Save sync and backups](SAVE_SYNC.md).

### Settings

In Cleanup, the **Open folder** and **Back up saves (.zip)** buttons let you inspect an item and keep its saves before you remove anything. More in [Settings, components and cleanup](SETTINGS_AND_CLEANUP.md).

## 6. If something goes wrong

Run the built-in checkup and read what it reports:

```bash
./home2play-*-x86_64.AppImage --doctor
```

Add `--share` to mask personal data before you paste the output into an issue. Then see [Troubleshooting](TROUBLESHOOTING.md).
