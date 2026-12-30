# SSG Workspace

Standalone, zero-dependency, per-monitor DPI-aware workspace capture and launcher for Windows 10/11. Captures and restores your browser windows (profiles, tabs, exact coordinates) and File Explorer windows/tabs with DWM invisible-border compensation across multi-monitor and mixed-DPI setups.

![SSG Workspace dual-monitor setup with Manage Layouts dialog and Jump List](assets/ssg_workspace.png)

## Quick Start
1. Ensure **Python 3.10+** is installed and on `PATH`.
2. Run `setup.bat` to compile `SSGWorkspace.exe`, create the Desktop and Start Menu shortcuts, and register the Jump List.
3. **Pin the shortcut to your taskbar** (see callout below).

> [!IMPORTANT]
> **Pin to Taskbar — Required for the Jump List**
>
> **Right-click the `SSG Workspace` shortcut → "Pin to taskbar"** (Windows 10/11 blocks scripts from pinning icons automatically).
>
> Pinning unlocks the **right-click Jump List menu** directly on the taskbar, giving you instant access to:
> - **Dynamic Jump List order** (when no default layout exists yet, only `Capture Default Layout` is shown; once captured: `Capture Default Layout`, `Launch Default Layout`, `Manage Layouts`, up to **5** saved named layouts `Launch <Name>`, and `Close All Workspace Windows`)
> - **Active layout reload** (left-clicking the pinned taskbar icon reloads whichever layout is currently open; cold launch opens `default`)
> - **Quick cleanup** (`Close All Workspace Windows`)

## What It Does
- **Exact Window Placement:** Compensates for Windows 10/11 invisible DWM frame borders across mixed-DPI and negative-coordinate multi-monitor setups.
- **Display Safety Clamp:** On `--launch`, checks active monitor work areas (`rcWork`). Exact 1:1 coordinates are preserved when monitors match; if a monitor is unplugged, resolution drops, or DPI shifts, off-screen windows are clamped cleanly onto the nearest active monitor.
- **Multi-Layout Support (Default + up to 5 Named):** Save, delete, and switch between a default layout (`workspace_layout.json`) and up to 5 additional named layouts (`layouts/<name>.json`). Use `Manage Layouts` (`--manage-layouts`, or alias `--capture-new`) directly from the Jump List to add new named layouts (inline cap enforcement, overwriting existing names allowed) or delete existing named layouts.
- **Active Layout Reload:** Tracks `active_layout` in `ssg_workspace_prefs.json`. A second left-click on the taskbar icon while workspace windows are open wipes and reloads whichever layout is currently active (cold launch always opens `default`; `--close` clears `active_layout`).
- **Native Launcher & Dynamic Jump List:** `setup.bat` compiles a lightweight native `SSGWorkspace.exe` launcher (using Windows' built-in .NET `csc.exe`), stamps an `AppUserModelID`, registers the dynamic Jump List, and creates Desktop + Start Menu shortcuts.
- **Selective Close:** Gracefully closes only managed browser and File Explorer windows via `WM_CLOSE` (regardless of which layout launched them) so browser session state stays intact without touching unrelated apps.
- **Zero External Dependencies:** Pure Python 3 stdlib + Win32 `ctypes` (optional `pywin32` / `Pillow` for enhanced COM and icon cropping).

## Supported Browsers & Apps
| Family | Supported | Profile & Session Discovery |
| --- | --- | --- |
| **Chromium** | Google Chrome, Microsoft Edge, Brave, Vivaldi, Opera, Arc | `Local State` profile cache, `--profile-directory`, `Chrome_WidgetWin_*`, SNSS session parser, UIA tab/URL inspection |
| **Firefox** | Mozilla Firefox, LibreWolf, Waterfox | `profiles.ini` discovery, `-P <profile>`, best-effort `sessionstore` (including pure-Python `mozLz4`) + UIA active URL |
| **Generic** | Floorp, Zen, Tor, Yandex, Whale, Slimjet, Maxthon, DuckDuckGo | Window bounds capture/restore + best-effort UIA active URL |
| **System** | Windows File Explorer (`CabinetWClass`) | Open folder tabs via `Shell.Application` |

## Setup & Jump List
1. Ensure **Python 3.10+** is installed and on `PATH`.
2. Run `setup.bat` to compile `SSGWorkspace.exe`, create the Desktop and Start Menu shortcuts, and register the dynamic Jump List:
   - Before a default layout exists: `Capture Default Layout` only.
   - Once `workspace_layout.json` exists: `Capture Default Layout`, `Launch Default Layout`, `Manage Layouts`, up to 5 saved named layouts (`Launch <Name>`), and `Close All Workspace Windows`.
3. **Right-click the SSG Workspace shortcut and select 'Pin to taskbar'** (Windows 10/11 blocks silent programmatic taskbar pinning).

Optional custom icon: place `new_icon.png` or `ssg_workspace.png` next to the scripts before running `setup.bat` to embed a custom multi-resolution icon; otherwise a clean geometric fallback icon is generated automatically.

## Usage
```bat
:: List saved layouts
python ssg_workspace.py --list

:: Capture or launch the default layout (workspace_layout.json)
python ssg_workspace.py --capture
python ssg_workspace.py --launch

:: Manage named layouts — add (max 5 cap) or delete (alias: --capture-new)
python ssg_workspace.py --manage-layouts

:: Capture immediately without the staging dialog
python ssg_workspace.py --capture --now

:: Named secondary layouts (saved under layouts\<name>.json, up to 5)
python ssg_workspace.py --capture --layout coding
python ssg_workspace.py --launch --layout coding

:: Gracefully close managed workspace windows (and clear active_layout)
python ssg_workspace.py --close

:: Skip the one-time "Pin to taskbar" reminder popup (e.g., scripted launches)
python ssg_workspace.py --launch --no-pin-tip
```
Generic batch wrappers (`ssg_workspace_capture.bat` and `ssg_workspace_launch.bat`) are included and forward extra arguments (e.g., `--layout coding`, `--no-pin-tip`).

## DPI & Display Changes
If you permanently change your monitor arrangement, resolution, or Windows scaling (DPI), **re-run `--capture`** (for default and each named layout) so saved pixel coordinates match your new setup. During `--launch`, the built-in monitor safety clamp prevents windows from spawning lost off-screen even before you re-capture.

## Privacy & Security
- **No logins, passwords, cookies, or tokens are ever stored.** Saved layout JSON files record only browser profile **folder names** (e.g., `Default`, `Profile 1`), Firefox profile names, window bounds, folder paths, and validated tab URLs.
- All launch URLs are validated against an allowlist (`http`, `https`, `file`, `about`, `chrome`, `edge`, `brave`, `vivaldi`, `opera`).
- Layout names are strictly restricted to alphanumeric characters, `-`, and `_` to prevent path traversal.
- Zero `shell=True` subprocess calls.

## License
MIT — see [LICENSE](LICENSE).
