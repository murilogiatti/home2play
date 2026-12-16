# Save sync and backups

In **Saves**, a status banner at the top shows whether your games are protected. Under **Your games** (showing **Game**, **Last copy**, and **State**, with **Show details** for extra columns), select a game and click **Keep a copy now** to back up your progress. To go back to an earlier save, choose **Restore a copy…**. home2play backs up your current saves before restoring a snapshot. To take your saves to another Linux device, sync them or export them in Ludusavi format.

Want to continue a game on another device? If both devices are on the same Wi-Fi, jump to [pairing the devices](#option-a-direct-sync-over-a-local-network-or-vpn). A local backup stays on this device until you transfer it.

<details>
<summary>Where to find your backups, including older save folders</summary>

The default location for save copies is `~/home2play/saves`. When upgrading, home2play moves the old `~/Games/saves` folder if the new folder is missing or empty, then leaves a symbolic link for older backups and settings that reference the old path. If both folders already contain data, home2play keeps both and uses the new one. If the move fails, home2play keeps using the old folder for that session. The folder-sync default is `~/home2play/saves/sync`. Custom sync folders stay as configured.

</details>

## Automatic snapshots

![home2play Saves tab](screenshots/saves.png)

**Before uninstalling**, check where the game stores your saves. Make a separate copy of any saves in the game folder or elsewhere outside the Wine prefix. If you request a backup and verification fails, home2play stops the uninstall. **If it finds no supported save files, the uninstall can continue without a backup.**

home2play can also take a snapshot before adopting or moving a game. If your saves haven’t changed, it verifies the previous snapshot before reusing it. If a ZIP fails verification, home2play can leave it on disk for manual recovery. It excludes those copies from normal snapshot rotation and the restore list.

**After playing in Standalone mode**, home2play can take a local snapshot if you’ve enabled after-play copies and left the window open. It checks that the game exited successfully and that no process is still using the prefix. If you closed the window or the prefix was busy, open **Saves** to check the latest recorded session. For games you start through Steam, home2play copies the saves when it sees the game close, as long as the window is open. If you played while home2play was closed, it makes that copy the first time you open **Saves** after starting the app. Unchanged saves are not copied again. Games started by an external launcher don’t trigger this check. Use **Sync Now** to transfer saves to another device.

**Games with the same name** can have separate backup histories. For managed games, home2play uses the installation ID in the manifest when the prefix matches. For external games, it uses the title and prefix path. Moving an external prefix can start a new history. Older copies stay where they are. If several installations could match an older backup, look for it separately in **Saves**.

Expand **Automatic copies** at the bottom of **Saves** to configure automatic backups. **Snapshots kept per game** defaults to 3 and accepts 1 to 50. home2play counts the newest regular snapshots in `~/home2play/saves/snapshots` for each game. Lowering the limit can remove older regular copies immediately. Ludusavi imports and safety copies made before a restore, import or sync pull are kept outside this limit.

Each file can be up to 512 MiB. A backup can contain up to 20,000 files totaling at most 2 GiB before compression. If a save exceeds a limit, home2play shows the size and the limit before it starts compressing.

home2play skips files in `$HOME` outside the Wine prefix when backing up or restoring saves. If an older backup contains only `$HOME` files, you’ll see a message and nothing will be restored.

Saves in the game’s installation folder are excluded from backups and sync. If a received backup contains files from that folder (`game/` entries), home2play rejects the entire backup. It ignores Wine registry exports in older backups.

If Steam is running when you restore Steam Cloud saves, home2play offers to close Steam and reopen it afterward.

## Sync saves between devices

Use direct sync when two devices can reach each other on a local network or through a VPN. A shared folder works well when devices are online at different times and a file sync tool can deliver changes later. Close the game before syncing so its save files are ready to copy. If a game is open on this device or the other device, home2play warns you first (*No* is the default).

<a id="option-a-direct-lan-or-tailscale-sync-step-by-step"></a>

### Option A. Direct sync over a local network or VPN

At home, connect both devices to the same network by Wi-Fi or Ethernet. You can skip the VPN.

If the devices are on different networks, use a VPN that lets them reach each other by IP. Examples include Tailscale, ZeroTier, WireGuard and [Cloudflare Mesh](https://developers.cloudflare.com/mesh/). A VPN that only routes internet traffic won’t connect your devices. If the other device doesn’t appear in step 3, enter its VPN IP from your VPN app.

Both devices need the same version of home2play. Close your games first. In this example, a **SteamOS** device syncs with a PC named **Living-room PC**. The same steps work for two PCs. The screenshots use fictional devices on one computer. Use the addresses, ports and pairing code shown on your own screens. You can start **Sync** on either device. Each device shares a copy of its current saves so you can review the changes before applying them.

**Step 1. Open Pair a device on both devices.** Go to the **Saves** tab and click **Pair a device…** under **Other devices**. Do this on the SteamOS device *and* on the PC, and leave both windows open until the end.

![Open Pair a device in the Saves tab](screenshots/lan_step1_open.png)

**Step 2. Check the SteamOS device.** If you see **Disable pairing mode**, the device is ready. Otherwise click **Enable pairing mode**. You have two minutes to start pairing.

![The SteamOS device showing one local address under This device](screenshots/lan_step2_deck_code.png)

**Step 3. On the PC, select the SteamOS device under Devices in pairing mode and click Pair device.**

If the list is empty, copy the full address from **This device** on the SteamOS screen into **Other device’s IP or hostname** on the PC. Include the colon and the number after it. Use the address on your own screen. If you see more than one, choose the one for the network both devices share.

![The PC with the SteamOS device selected](screenshots/lan_step3_pc_connect.png)

<details>
<summary>Network details if pairing fails</summary>

Local discovery uses UDP port `28842`. home2play also checks online Tailscale peers when both devices have the `tailscale` command installed. Pairing and sync use the TCP port shown on the receiving device. If you leave out the port, home2play uses `28842`.

</details>

**Step 4. Compare the six digits on both screens.** The SteamOS device also shows the source IP of the request. If the digits match, click **The codes match** on both devices. If they differ, click **Cancel** on both. After both confirmations, each device appears in the other’s **Saved devices** list. Pairings from older releases need to be made again.

| Receiving device | Connecting PC |
|---|---|
| ![Pairing code on the receiving device](screenshots/lan_step4_deck_confirm.png) | ![Matching code on the PC](screenshots/lan_step4_pc_confirm.png) |

**Step 5. Select the SteamOS device under Saved devices and click Sync.** When the exchange ends, the review opens. Your installed games’ saves have not changed yet. Each game shows what will happen:

- **↓ Apply copy on this device** restores the copy from the sync folder to this device.
- **↑ Copy to folder** saves this device’s progress in the sync folder.
- **⚠ Conflict** means the versions differ. You can choose one or skip the game.
- **✓ Copy ready in folder** means the local saves match the folder copy. Check the other device separately.

![Review window after the exchange](screenshots/lan_step5_pc_review.png)

Use **Preview (Dry-Run)** to inspect the plan without changing any files. Click **Sync Now** to apply it.

**Step 6. Choose which save to keep in a conflict.** For each conflict, home2play asks which version to keep and shows the device, date and size of each. Pick one, or **Skip** to decide later. Before overwriting anything, home2play keeps a safety copy of the save that was here, so you can still go back with **Restore a copy…**.

![Choosing which save to keep](screenshots/lan_step6_pc_conflict.png)

**Step 7. Check the results.** Check the counts below the list. In this example, five games match their folder copies and no conflicts remain. Review any errors or skipped conflicts before closing the LAN sync windows. Closing them ends the temporary connection. If the SteamOS device also received saves, its review window opens when you close the LAN sync window there. Review the changes and click **Sync Now**.

![Five copies ready in the local folder after the review](screenshots/lan_step7_pc_done.png)

Reviewing received saves does not stop sharing. Close the LAN sync window when finished. If a paired device refuses the connection, open Save Sync there and check its saved address (use its VPN IP when connecting over a VPN).

To sync a third device, repeat with one pair at a time. LAN sync supports the same 2 GiB save limit as shared folder sync using streaming transfers; if one game fails, the remaining games continue and the failure is shown per game. Use **Edit address** if an IP changes, or **Forget device** to remove a pairing. For connection problems, see [Direct save sync cannot connect](TROUBLESHOOTING.md#direct-save-sync-cannot-connect).

<details>
<summary>How it stays safe</summary>

- The connection uses TLS 1.3. A device accepts connections while its LAN sync window is open.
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

Use **Saves → More ▾ → View network backups…** (under **Other devices**) to open the local copy of the network save folder without connecting. **Backup stored** means the folder has a save for a game that does not have a matching local installation. It remains a backup and is not applied until the game can be matched locally.

If a folder you used before is unavailable or loses its marker, check the mount or wait for the marker to arrive. home2play leaves the missing sync folder alone.

### Review conflicts and changes safely

Each new shared revision is stored in its own ZIP at `<game>/revs/<rev_id>.zip`. home2play can keep both versions when you play offline on two devices. The review may also show a conflict on the first sync if both devices already have different saves.

Select a game in the review and click **Preview (Dry-Run)** to inspect the files before applying changes.

- Compare the device, date, size and file count for the shared versions. Use **Keep Local (Push)** to publish the saves on this device, or **Use Remote (Pull)** or the named device option to restore a verified shared version. Resolving several shared versions can publish a new revision that supersedes them in the sync history. A pull makes a safety copy of existing local saves before restoring.
- Choose **Skip**, the default, if you are unsure. Incomplete or damaged ZIPs can appear as waiting and cannot be restored. Give the transfer time to finish, then click **Reload**.
- If the newest shared revisions (the remote heads) change while you are reviewing, click **Reload** and review the new plan before confirming, especially before choosing a conflict winner. A push can stop if it encounters an unexpected shared version, and a pull of a specific version can stop if that version is no longer current.

### Free space in the sync folder

**Settings → Free up space → Check now** also shows when old save versions can be removed from the local network backup or the configured sync folder. Use **Review old saves…** to see the same confirmation. No saves are removed by a scan.

Old shared revisions stay until you choose **Clean up old versions…** and confirm. Cleanup keeps each current revision, two generations of its ancestors, and small history markers for the older ZIPs it removes. A tool that mirrors deletions can remove those ZIPs from the other devices too.

## Share a microSD card between devices

On an ext4 card, the game files and prefixes can travel together. home2play uses portable IDs in the manifests and keeps a separate record of the last sync on each device. On an exFAT or NTFS card, game files can travel with the card and Wine prefixes stay on each device's internal disk. Use Save Sync to carry progress between those prefixes.

If an older version of home2play finds a newer manifest format on the card, it can still show the game. It opens the manifest in read-only mode.

## Import or export with Ludusavi

In **Saves**, select a game and choose **More ▾ → Export to Ludusavi…** to export its saves in Ludusavi format, or choose **More ▾ → Import from Ludusavi…** under **Other devices** and select a Ludusavi backup folder. home2play checks SHA-1 hashes and validates paths on import. It keeps backups for games you have yet to install as snapshots and offers them during installation.
