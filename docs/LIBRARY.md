# Games and bulk actions

home2play opens on the **Games** tab. It lists three kinds of games:

- games home2play manages, in Steam mode or Standalone mode
- your existing non-Steam shortcuts in Steam
- games it found in other launchers (Heroic, Lutris, Bottles, Hydra or UMU), shown as `External`

The basic flow is simple: select a game, then use the game panel on the right.

## 1. List view and Covers view

The **List** and **Covers** buttons at the top right switch between the two views. home2play remembers your choice. In Covers view, use the **−** / **+** slider next to the buttons to make the covers smaller or larger (70% to 150%). Drag the edge between the list and the game panel to make the panel wider or narrower; home2play remembers both.

![home2play Games list view](screenshots/library_list.png)

List view is a clean 4-column sortable table (Name, Source, Proton / Runner and Size) designed to fit on a small `1280x800` screen, such as a SteamOS handheld, without sideways scrolling. Selecting a game shows its details (playtime, graphics API, engine and executable path) in the game panel on the right (all of which are still searchable with `Ctrl+F`):

| Column | Shows |
|---|---|
| Name | The game name. Favorites have a `★`. |
| Source | `Steam`, `Standalone` or the name of the external launcher. |
| Proton / Runner | The Proton build or runner the game uses. |
| Size | Space used on disk. |

Click a column header to sort by it.

Covers view shows portrait covers from artwork already on disk. Games without a cover get a tile with their initials. Click a cover to select the game for the panel on the right. Press `Delete` to start **Uninstall**, the same as in List view.

Covers and initials share an in-memory cache. When you hide the grid or a game starts, home2play keeps the 28 most recent tiles. Sustained memory pressure also lowers the cache limit from 112 to 28 tiles until memory recovers. Browsing reloads evicted covers from disk. The original artwork and game shader caches stay on disk.

![home2play Games covers view](screenshots/library_grid.png)

In either view, double-click a game or press `Enter` to open **Configure**.

## 2. Search, filters and shortcuts

- `Ctrl+F` searches **Games** as you type. It matches name, source, runner, graphics, engine and path. **Clear filters** resets the search and the filter buttons.
- The filter buttons are `All`, `Steam`, `Standalone`, `External` and `★ Favorites`.
- `Ctrl+Tab` and `Ctrl+Shift+Tab` move between **Games**, **Add**, **Saves** and **Settings**.
- When a microSD card or USB disk with a library is removed or reconnected, the list updates on its own and shows a notice. If some games live on a disk that isn't mounted, a banner above the list lists them.
- There is no Refresh button: the list reloads automatically when you return to the window, and when you press `F5`.

Can't find a game you just copied to a new folder? Add that folder in **Add → Scan Folders…**. The list rescans once when you close the dialog.

## 3. Actions for the selected game

The primary actions for the selected game are in the game panel on the right: **Play** / **Stop**, **Configure**, **Saves**, and **More ▾** for the remaining actions. There are no hidden right-click menus.

| Action | What it does |
|---|---|
| Play / Stop | Starts the game like Steam does. It shows *Loading…* while starting and *Stop* while running. A line above the buttons says what the wait is for: preparing Proton, downloading the Steam Runtime, or building the graphics shaders (the first launch of a game can take a few minutes, with a black game window meanwhile). You can run several games at once, and closing home2play never closes a game. If available physical RAM is below half of installed RAM (warning threshold capped at 8 GiB, excluding swap and zram), it warns you first (*Cancel* is the default). In Standalone mode, if UMU-Proton or `umu-launcher` is missing and internet cannot be confirmed, home2play warns you and lets you **Continue anyway** (*Cancel* is the default). Local Proton (GE or Steam) does not need internet. |
| Configure | Opens [Configure Game](CONFIGURE_GAME.md). The header at the top shows the game's **Runs with** and **Executable**. Below it you set Proton, launch options, OptiScaler, files, prefix tools and logs. |
| Saves | Opens the **Saves** page for this game so you can check its backup state, back up, restore or sync. |
| More ▾ → ★ Favorite | Adds the game to the `★ Favorites` filter, or removes it. |
| More ▾ → Artwork | Downloads covers, hero images and logos from SteamGridDB. Needs a free SteamGridDB API key; home2play asks for it if it isn't set in **Settings → Backup and diagnostics**. |
| More ▾ → Move to another disk… | Moves the game to another home2play library on a microSD card or USB disk. The prefix and cache move too if the target filesystem supports Linux permissions. home2play takes a save snapshot first, uses `syncfs` so the data is really written, and keeps a recovery journal in case of a crash. The move shows progress and can be canceled; canceling before completion leaves the source intact, and after the point of no return it finishes and reports completion. Closing home2play while a write operation is running asks first. |
| More ▾ → Uninstall (button: **Remove game**) | For games home2play manages, it reads the `.deckinstall.json` manifest and lists everything it will remove: game files, prefix, an optional save backup before removal, Steam link, icons created by home2play, OptiScaler, cache and logs. Each item shows how much space it frees. A prefix shared with another game is never deleted. For plain Steam shortcuts, it removes the shortcut. The dialog shows live **Will be removed** and **Will be kept** lists as you tick options. **Cancel** is the default button, so `Enter` and `Esc` never delete anything. |

After an uninstall, home2play may offer to review related leftovers. That takes you to **Settings → Free up space**, where **Open folder** and **Back up saves (.zip)** let you check an item and keep its saves before removing it.

External games get two extra items in **More ▾**:

- **Add to Steam** creates a Steam shortcut for the game. It warns you if Steam already has a shortcut pointing to it.
- **Import Saves to…** copies saves from the external game's Wine prefix into the prefix of a Steam or Standalone game.

To bring an external game fully under home2play, use **Add → Games from other launchers** instead. See [Installing and adopting games](INSTALL_AND_ADOPT.md#2-adopting-games-you-already-have).

## 4. Changing many games at once

The **All games ▾** menu next to the filter buttons has three tools:

- **Change Proton for multiple games…** shows the Proton version of every home2play game and Steam shortcut, and lets you change them all in one go or set them back to **Default**.
- **OptiScaler in several games…** installs, updates or removes OptiScaler in home2play games, Steam shortcuts and Steam library games. It checks compatibility for each game. Whenever Steam is running (in Desktop Mode or Gaming Mode), the Steam changes wait in a queue until Steam closes.
- **Fetch missing artwork** downloads covers, banners and logos from SteamGridDB for games that don't have them yet.

## 5. Streaming a game to another screen

Start the stream from Steam (Steam mode) or from Moonlight (Standalone), not from home2play. See [Game streaming](SETTINGS_AND_CLEANUP.md#game-streaming).
