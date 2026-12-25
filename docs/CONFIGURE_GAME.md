# Configure a game and its Wine prefix

Select a game in **Games** and click **Configure**, double-click the game, or press `Enter`. This opens the **Configure Game** dialog.

![The Configure Game dialog for a Standalone game](screenshots/configure_game.png)

Click **Apply** to save Proton and launch option changes. The executable picker, mode switch and shortcut controls save through their own actions.

## Switch mode or change the executable

The dialog opens with the game's cover, name and folder, then a **How it runs** card with **Runs with**, **Executable**, Proton and the shortcuts. Compatibility fixes, Advanced options, the final launch line, and the Wine prefix and tools follow in their own sections, all open. In **How it runs**, the first row shows the game's mode. For a game managed by home2play, it also shows the mode switch when available. The second row shows which file starts the game.

- **Run with Steam…** removes the Standalone menu and desktop launchers, links `compatdata/<appid>` to the existing prefix and adds the Steam shortcut.
- **Run in Standalone mode…** removes the Steam shortcut and creates the menu or desktop launchers you choose. home2play keeps the `compatdata` link if another Steam account still uses it.

Your game files, prefix and saves stay in place when you switch modes. In Standalone mode, use **Shortcuts** in **How it runs** to show or hide the menu and desktop launchers.

For a managed game, pick another detected `.exe` from **Executable**. home2play saves the choice immediately and automatically queues a shortcut repair when you change the executable from the game's managed Steam shortcut. Close Steam to let home2play apply the queued change. To inspect the game folder, use **Open folder** in **Game files**.

## Proton

Choose **Default** or pin an installed Proton build. In Steam mode, Default uses Steam's Proton. In Standalone mode, Default follows the newest UMU-Proton. If an update causes trouble, click **Use previous version** under the prefix details when a previous build is available.

There is no GPU setting. On a laptop with integrated and dedicated graphics, DirectX games run on the dedicated card on their own: DXVK and VKD3D-Proton pick it.

## OptiScaler and launch options

The game-specific settings follow the header, one section after another. Scroll to reach them.

### OptiScaler (DLSS, FSR, XeSS)

OptiScaler works with 64-bit Windows games that ship an upscaler (DLSS, FSR 2 or newer, XeSS or Streamline) and use DirectX 11, DirectX 12, Vulkan or a graphics API home2play couldn't detect. `x86` and `ARM64` executables are not supported. For incompatible games, the OptiScaler options and action buttons are hidden and only the status reason is shown.

Choose **Auto** to let home2play pick an upscaler for your GPU, or select FSR 2.1, FSR 2.2, FSR 3.1, XeSS or DLSS. The bulk OptiScaler dialog in **Games → All games ▾** uses those same upscaler names when it lists compatibility results.

For frame generation, choose **Auto**, **Upscale only**, **OptiFG** or **Nukems** (DLSSG-to-FSR3). You can also set DXGI GPU spoofing and enable the in-game menu, which opens with `Insert`.

home2play picks a safe proxy DLL (`dxgi.dll` or another) so it doesn't clash with ReShade or OnlineFix. Every install is logged in a journal. DLLs that would be overwritten are backed up as `.deckinstall.bak`, and if something fails the install rolls back. When OptiScaler is already installed, home2play also checks those backed-up files so native upscalers remain detected. You can remove OptiScaler cleanly at any time.

### Launch options

These controls set options for Proton, DXVK, VKD3D-Proton or launch helpers. Options for hardware you don't have may be hidden or disabled.

| Option in the app | Variable or config | When to use it |
|---|---|---|
| Show FPS and hardware use *(Standalone only)* | `MANGOHUD=1` | Shows the MangoHud overlay. You can pick the detail level (`Default (MangoHud.conf)` or `1` to `4`) and one of 6 screen positions. Steam mode uses Steam's own overlay instead. |
| Shader cache for this game *(on by default)* | `PROTON_LOCAL_SHADER_CACHE=1` | Keeps this game's shaders separate in its prefix to cut down on stutter. Applies to games opened by home2play (Standalone); through Steam, Steam uses its own cache. Turning it off writes `=0`. |
| Use OpenGL instead of Vulkan | `PROTON_USE_WINED3D=1` | For older DirectX games or GPUs without Vulkan. |
| Turn off fast sync (fsync) | `PROTON_NO_FSYNC=1` | Try this if a game hangs or crashes because of futex sync. |
| Turn off NTSync | `PROTON_NO_NTSYNC=1` | Try this on kernels with NTSYNC if a game misbehaves. |
| Turn off NVIDIA features (NVAPI) *(NVIDIA)* | `PROTON_DISABLE_NVAPI=1` | Fixes crashes or broken features tied to NVAPI. |
| Show the NVIDIA card as AMD *(NVIDIA)* | `PROTON_HIDE_NVIDIA_GPU=1` | Reports the GPU as AMD when a game has NVIDIA-specific bugs. |
| Show the Intel card as AMD *(Intel)* | `DXVK_CONFIG=dxgi.customVendorId=1002` | For games that misdetect Intel Arc or Xe GPUs. |
| Faster DirectX 12 on NVIDIA (experimental) *(NVIDIA 595+)* | `VKD3D_CONFIG=descriptor_heap` | Turns on the VKD3D-Proton descriptor heap path on NVIDIA driver 595 and newer. |
| Use the game's own `dxgi.dll` | `WINEDLLOVERRIDES=dxgi=n,b` | Loads a `dxgi.dll` from the game folder, such as ReShade, a wrapper or a mod. |
| DLL overrides | `WINEDLLOVERRIDES` | Your own native/builtin DLL override rules. |
| Write a detailed log | `UMU_LOG=1` `PROTON_LOG=1` | Writes verbose UMU and Proton logs for troubleshooting. |
| Final launch line | Raw launch options | Lets you edit the final launch line by hand. |

When home2play rewrites a launcher (`launch.sh`), it keeps the file private (user-only permissions) and hands execution to `home2play run <uid>`. When it updates an outdated launcher, it keeps the old one as a `.prev` copy.

### Preferences for the next install

When home2play saves launch preferences, it remembers only the general settings for the next install: MangoHud and its display settings and the local shader cache. Compatibility workarounds, custom launch text and DLL overrides are excluded from the saved preferences.

## Wine prefix and tools

- **Install Dependencies (winetricks)…** runs the `winetricks` that comes with UMU-Proton through `umu-run winetricks`, inside the same Steam Runtime container as the game. It skips anything already installed in the prefix. If the selected Proton doesn't include Winetricks, **Install Selected** inside the dialog is grayed out and tells you to choose **Default** in **Configure > Proton** first.
- **Run `.exe` in Prefix…** starts an `.exe` or `.msi` inside the game's Wine prefix while the game is closed. Use it for patches, mod managers, config tools or redistributables. For in-game trainers or live memory editing while a game is running, use a dedicated tool instead (such as PINCE on desktop Linux, or Decky Loader plugins like CheatDeck or Memory Deck in Steam Deck Gaming Mode).
- In the Winetricks dialog, the Wine tools open `winecfg`, `regedit` or `taskmgr`, or change the Windows version the prefix reports (`win10`, `win11`, `win7` and others).
- **Move Compatdata to microSD…** and **Restore Compatdata to Internal Storage…** move the `compatdata` folder of a Steam shortcut home2play doesn't manage to or from a mounted local Linux volume (such as an `ext4` or `btrfs` microSD card; `exFAT`, `NTFS` and network mounts are rejected).
- **View Last Execution Log…** opens the game's run log. Managed games keep their last 5 `run.log` files with user-only permissions, and launch option values are masked in the log. Steam shortcuts show the older `<name>.log` if there is one.
