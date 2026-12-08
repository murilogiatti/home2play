# Changelog

## 0.53.8

- Save sync keeps recognising this device's previous syncs after its settings folder is lost (for example after "Remove everything"), instead of showing a false conflict. Another computer sharing the same microSD still never inherits them.
- Folder sync says when the LAN copies hold a newer version than the folder it compares with, and the conflict window shows when this device's saves last changed and their size.
- LAN sync no longer brings back old save versions that a device's cleanup removed.

## 0.53.7

- Reviewing received saves keeps LAN/Tailscale sharing available. Closing the share promptly releases active connections; a refused connection shows how to reconnect.
- Show transferred backups even when the game is not installed on this device. Settings cleanup can flag old save revisions without deleting them automatically.

## 0.53.6

- Folder-based save sync shows when a copy is ready in the folder, without claiming another device received it.

## 0.53.5

- The Library no longer scans or shows installed game versions and build IDs. Proton versions and local patch diagnostics are unchanged.
- Cleanup lists more verified regenerable graphics caches and older rotated game logs. The scan does not copy saves, and Safe Clean respects unchecked items.
- Linux packages exclude unused Qt PDF and printing components.
- Running a local update in a prefix now explains verified file/runtime failures and can display a short local diagnostic. Windows Installer packages and .msp patches are dispatched to msiexec; missing innoextract is described as optional.

## 0.53.4

- The selected Library game's details and tooltip show its local version or build and the source when it can be identified. The app never substitutes a runner version for the game's version.
- A local GOG patch warns when the selected game's GOG registration is missing or points elsewhere, and offers to run the original offline setup in the same prefix after confirmation.

## 0.53.3

- After adding a game, Home2Play returns to the Library and clears the next installation form. Failed or cancelled operations preserve the draft; pending Steam shortcuts still show the restart notice.
- In Steam mode, **Run an executable in the prefix** uses the game's existing Steam prefix, Proton and Steam Linux Runtime to open local .exe/.msi patches, without fetching UMU. Standalone mode keeps its UMU runner.
