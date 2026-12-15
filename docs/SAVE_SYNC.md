# Save sync and backups

Use the **Saves** tab to keep a local copy before making changes, recover an earlier save, or carry your progress to another Linux device. To carry saves elsewhere, use sync (below) or export them in Ludusavi format.

The default location for save copies is `~/home2play/saves`. When upgrading, home2play moves the old `~/Games/saves` folder if the new folder is missing or empty, then leaves a symbolic link for older backups and settings that reference the old path. If both folders already contain data, home2play keeps both and uses the new one. If the move fails, home2play keeps using the old folder for that session. The folder-sync default is `~/home2play/saves/sync`. Custom sync folders stay as configured.

## Automatic snapshots

![home2play Saves tab](screenshots/saves.png)

home2play can take a save snapshot before operations such as uninstalling, adopting or moving a game. With after-play snapshots enabled, keep home2play open while playing a managed Standalone game. When the session ends, the app checks for a successful final log entry and processes still using the prefix. If the window was closed or the prefix was busy, open **Saves** to check the latest recorded session again. Steam and external launchers do not trigger this session event. This makes a local copy only. Use **Sync Now** to transfer saves. Unchanged saves reuse the previous snapshot only after its contents are verified. A requested uninstall backup that fails verification stops removal. If no supported files are detected, there is no copy and removal can proceed. Check the locations below first.

Managed installations use the manifest ID for new save copies. External histories use the title and prefix path, so moving an external prefix can start a new history. Older copies remain in place. When several installations could own a legacy copy, review it separately in Saves. A failed verification can leave a suspect ZIP on disk for manual recovery, excluded from rotation and restore choices. To make a copy yourself, select a game and click **Keep a copy now**. Use **Restore a copy…** to return to an earlier save. home2play backs up existing saves before restoring a snapshot.

Under **Automatic copies**, **Snapshots kept per game** defaults to 3 and accepts 1 to 50. home2play counts the newest regular snapshots in `~/home2play/saves/snapshots` for each game. Lowering the limit can remove older regular copies immediately. Ludusavi imports and safety copies made before a restore, import or sync pull are kept outside this limit.

Save backups have limits of 512 MiB per file, 2 GiB per save (uncompressed) and 20,000 files. A save over the limit is rejected immediately before compression, with its size and the limit shown.

Saves outside the Wine prefix under `$HOME` are no longer backed up or restored; older backups that only contain `$HOME` files are not restored and show a message. Saves stored inside a game's install folder are not backed up or synced. A received backup that contains such files (`game/` entries) is rejected as a whole and nothing is restored; Wine registry exports from older versions are ignored. When restoring Steam Cloud saves while Steam is running, home2play offers to close Steam and reopen it afterward.

## Sync saves between devices

Use direct sync when two devices can reach each other on a local network or through Tailscale. A shared folder works well when devices are online at different times and a file sync tool can deliver changes later. Close the game before syncing so its save files are ready to copy. If a game is open on this device or the other device, home2play warns you first (*No* is the default).

### Option A. Direct LAN or Tailscale sync (step by step)

Both devices must run the same version of home2play and be able to reach each other over the local network or Tailscale. Close your games first. The example below syncs a **SteamOS** device with a PC (**Living-room PC**); it works the same between two PCs. You can click **Sync** on either device: each side copies its current saves first, so the newest save comes over no matter where you played last.

**Step 1. Open Sync on LAN on both devices.** Go to the **Saves** tab and click **Sync on LAN…**. Do this on the SteamOS device *and* on the PC, and leave both windows open until the end.

**Step 2. Open pairing mode on the SteamOS device.** Pairing mode opens automatically when there are no saved devices; if you already have paired devices, click **Enable pairing mode**. Pairing mode stays open for up to two minutes. Automatic UDP discovery (port `28842`) only responds while pairing mode is open, on the same local network and for online peers on Tailscale when both devices have the `tailscale` command installed.

**Step 3. On the PC, select the SteamOS device under Devices in pairing mode and click Pair device.** The list refreshes automatically while idle. If the SteamOS device does not appear, enter one of the addresses it shows or its hostname. If you omit the port, home2play uses TCP port `28842`.

If you use a firewall, allow incoming UDP port `28842` for discovery and TCP port `28842` for pairing and sync.

**Step 4. Compare the six digits on both screens.** The SteamOS device also shows the source IP of the request. If the digits match, click **The codes match** on both devices. If they differ, click **Cancel** on both. After both confirmations, each device appears in the other’s **Saved devices** list. Pairings from older releases need to be made again.

**Step 5. Select the SteamOS device under Saved devices and click Sync.** When the exchange ends, the review opens. Your installed games’ saves have not changed yet. Each game shows what will happen:

- **↓ Receive from other device**: the other device has newer saves; they will be copied here.
- **↑ Send from this device**: this device has the newer saves.
- **⚠ Conflict**: both devices played since the last sync; you choose which to keep.
- **✓ Up to date**: nothing to do.

![Review window after the exchange](screenshots/lan_step5_pc_review.png)

Click **Sync Now** to apply it. **Preview (Dry-Run)** shows the same plan without changing anything.

**Step 6. Choose which save to keep in a conflict.** For each conflict, home2play asks which version to keep and shows the device, date and size of each. Pick one, or **Skip** to decide later. Before overwriting anything, home2play keeps a safety copy of the save that was here, so you can still go back with **Restore a copy…**.

![Choosing which save to keep](screenshots/lan_step6_pc_conflict.png)

**Step 7. Done.** Every game shows **✓ Up to date**. Close the windows on both devices; the temporary connection closes with them. If the SteamOS device also received saves, its own review window opens when you close Sync on LAN there: check it and click **Sync Now**.

![Every game up to date](screenshots/lan_step7_pc_done.png)

Reviewing received saves does not stop sharing. Close the LAN sync window when finished. If a paired device refuses the connection, open Save Sync there and check its saved address (use the Tailscale address when not on the same Wi-Fi).

To sync a third device, repeat with one pair at a time. LAN sync supports the same 2 GiB save limit as shared folder sync using streaming transfers; if one game fails, the remaining games continue and the failure is shown per game. Use **Edit address** if an IP changes, or **Forget device** to remove a pairing. For connection problems, see [LAN or Tailscale Save Sync cannot connect](TROUBLESHOOTING.md#lan-or-tailscale-save-sync-cannot-connect).

<details>
<summary>How it stays safe</summary>

- The connection uses TLS 1.3. A device accepts connections while its Sync on LAN window is open.
- The six digits are derived from both certificate fingerprints and fresh random values for each attempt. The connecting device commits to its random value before the receiving device sends its own. After both confirmations, each device stores the other’s ID, name, certificate and address in `~/.config/home2play/lan_trusted_peers.json` with permissions `0600`. Every subsequent sync verifies both pinned certificates.
- Incoming saves go first to `~/home2play/saves/lan_sync_replica`; your real saves only change when you click **Sync Now**. Saves of games that are not installed here stay stored there as backups.
- Saves are only written inside the game's own save folders; a backup with anything outside them is rejected whole.

</details>

### Option B. Sync with a shared folder

home2play reads and writes a folder it can access on each device. Syncthing can keep a copy on each device automatically. You can also use `rclone bisync` with a supported remote, such as SFTP, Google Drive or Nextcloud, run `rsync` over SSH in the direction needed to deliver each device's changes, or mount SFTP as a local folder.

1. Create the shared folder, for example `~/Syncthing/home2play-Saves`. If you mount a remote folder or use removable storage, make sure it is mounted before starting.
2. On the first device, open **Saves > Sync with a folder…** and choose the folder. Check the plan and click **Sync Now**. A **PUSH** sends local saves to the folder. home2play creates a hidden `.deckinstall-sync.json` marker when it initializes the folder.
3. Wait for your sync tool to deliver the entire folder, including the hidden marker and the revision ZIPs. On the next device, select its local copy of the folder in **Saves > Sync with a folder…**. Review the plan and click **Sync Now**. A **PULL** restores the shared version on this device.
4. After playing, close the game and sync to the folder again. Let the file sync tool finish before you review or apply changes on the next device.

**Copy ready in folder** means the local saves match the copy in the folder. The source column identifies who wrote the copy, not who received or applied it. If you only saved locally, the other device may still need to receive the folder and apply the copy.

Use **Saves → View network backups…** to open the local copy of the LAN/Tailscale save folder without connecting. **Backup stored** means the folder has a save for a game that does not have a matching local installation. It remains a backup and is not applied until the game can be matched locally.

If a folder you used before is unavailable or loses its marker, check the mount or wait for the marker to arrive. home2play leaves the missing sync folder alone.

### Review conflicts and changes safely

Each new shared revision is stored in its own ZIP at `<game>/revs/<rev_id>.zip`. home2play can keep both versions when you play offline on two devices. The review may also show a conflict on the first sync if both devices already have different saves.

Select a game in the review and click **Preview (Dry-Run)** to inspect the files before applying changes.

- Compare the device, date, size and file count for the shared versions. Use **Keep Local (Push)** to publish the saves on this device, or **Use Remote (Pull)** or the named device option to restore a verified shared version. Resolving several shared versions can publish a new revision that supersedes them in the sync history. A pull makes a safety copy of existing local saves before restoring.
- Choose **Skip**, the default, if you are unsure. Incomplete or damaged ZIPs can appear as waiting and cannot be restored. Give the transfer time to finish, then click **Reload**.
- If the newest shared revisions (the remote heads) change while you are reviewing, click **Reload** and review the new plan before confirming, especially before choosing a conflict winner. A push can stop if it encounters an unexpected shared version, and a pull of a specific version can stop if that version is no longer current.

### Free space in the sync folder

**Settings → Cleanup → Scan Now** also shows when old save versions can be removed from the local network backup or the configured sync folder. Use **Review old saves…** to see the same confirmation. No saves are removed by a scan.

Old shared revisions stay until you choose **Clean up old versions…** and confirm. Cleanup keeps each current revision, two generations of its ancestors, and small history markers for the older ZIPs it removes. A tool that mirrors deletions can remove those ZIPs from the other devices too.

## Share a microSD card between devices

On an ext4 card, the game files and prefixes can travel together. home2play uses portable IDs in the manifests and keeps a separate record of the last sync on each device. On an exFAT or NTFS card, game files can travel with the card and Wine prefixes stay on each device's internal disk. Use Save Sync to carry progress between those prefixes.

If an older version opens a card with a newer manifest format, it can show the game and opens the manifest read-only.

## Import or export with Ludusavi

In **Saves**, select a game to export its saves in Ludusavi format, or choose the import action and select a Ludusavi backup folder. home2play checks SHA-1 hashes and validates paths on import. It keeps backups for games you have yet to install as snapshots and offers them during installation.
