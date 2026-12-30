r"""
Standalone Per-Monitor DPI-Aware SSG Workspace Capture & Launcher

Captures and restores managed workspace windows across Chromium browsers
(Chrome, Edge, Brave, Vivaldi, Opera, Arc), Firefox-family browsers
(Firefox, LibreWolf, Waterfox), generic browsers, and Windows File Explorer
with exact DWM invisible-border compensation and off-screen DPI/monitor safety
clamping across mixed-DPI and negative-coordinate multi-monitor setups.

Zero external dependencies (Python stdlib + Win32 ctypes + optional win32com).
"""

from __future__ import annotations

import configparser
import ctypes
from ctypes import wintypes
import glob
import json
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

try:
    import winsound
except ImportError:  # pragma: no cover - non-Windows fallback
    winsound = None  # type: ignore

# ---------------------------------------------------------------------------
# Constants & Paths
# ---------------------------------------------------------------------------

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_LAYOUT_PATH = os.path.join(SCRIPT_DIR, "workspace_layout.json")
PREFS_PATH = os.path.join(SCRIPT_DIR, "ssg_workspace_prefs.json")
LAYOUTS_DIR = os.path.join(SCRIPT_DIR, "layouts")
DEFAULT_LAYOUT_NAME = "default"
LAYOUT_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
MAX_ADDITIONAL_LAYOUTS = 5
SCHEMA_VERSION = 2

ALLOWED_URL_SCHEMES: frozenset[str] = frozenset(
    {
        "http",
        "https",
        "file",
        "about",
        "chrome",
        "edge",
        "brave",
        "vivaldi",
        "opera",
    }
)
SAFE_URL_PREFIXES: Tuple[str, ...] = tuple(
    f"{s}:" for s in ("about", "chrome", "edge", "brave", "vivaldi", "opera", "file")
)
BLANK_URL_PREFIXES: Tuple[str, ...] = (
    "chrome://newtab",
    "edge://newtab",
    "brave://newtab",
    "vivaldi://newtab",
    "opera://startpage",
    "about:newtab",
    "about:home",
    "about:blank",
)

DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
PROCESS_PER_MONITOR_DPI_AWARE = 2

DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14

GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
GW_OWNER = 4

SW_SHOWNORMAL = 1
SW_MAXIMIZE = 3
SW_RESTORE = 9

SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010

WM_CLOSE = 0x0010
WM_SYSCOMMAND = 0x0112
SC_CLOSE = 0xF060
SMTO_ABORTIFHUNG = 0x0002

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
GENERIC_READ = 0x80000000
FILE_SHARE_ALL = 0x00000001 | 0x00000002 | 0x00000004
OPEN_EXISTING = 3
INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value

MB_ICONEXCLAMATION = 0x00000030
MB_ICONASTERISK = 0x00000040

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)

MISSION_CONTROL_URL = "http://127.0.0.1:8099/desktop"
MISSION_CONTROL_PATTERNS = (
    "127.0.0.1:8099/desktop",
    "localhost:8099/desktop",
)
MISSION_CONTROL_TITLE_TOKEN = "ssg mission control"

# Ordered longest/most-specific first so "ComfyUI LoRA Manager" resolves to /loras before "ComfyUI"
BUILTIN_SSG_TITLE_URLS: Tuple[Tuple[str, str], ...] = (
    ("comfyui lora manager", "http://127.0.0.1:8188/loras"),
    ("lora manager", "http://127.0.0.1:8188/loras"),
    ("ssg mission control", MISSION_CONTROL_URL),
    ("comfyui", "http://127.0.0.1:8188/"),
)

SPI_GETWORKAREA = 0x0030
MONITOR_DEFAULTTONEAREST = 2


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", RECT),
        ("rcWork", RECT),
        ("dwFlags", wintypes.DWORD),
    ]


# ---------------------------------------------------------------------------
# Multi-Browser Registry
# ---------------------------------------------------------------------------

CHROMIUM_BROWSERS: Dict[str, Dict[str, Any]] = {
    "chrome": {
        "display_name": "Google Chrome",
        "process_name": "chrome.exe",
        "class_prefix": "Chrome_WidgetWin_",
        "title_suffix_re": r"\s*[-–—]\s*Google Chrome(?:\s*[-–—]\s*.*)?$",
        "newtab_url": "chrome://newtab/",
        "user_data_parts": ("LOCALAPPDATA", "Google", "Chrome", "User Data"),
        "exe_candidates": (
            ("ProgramFiles", "Google", "Chrome", "Application", "chrome.exe"),
            ("ProgramFiles(x86)", "Google", "Chrome", "Application", "chrome.exe"),
            ("LOCALAPPDATA", "Google", "Chrome", "Application", "chrome.exe"),
        ),
        "which_names": ("chrome.exe", "chrome"),
        "supports_profile_flag": True,
    },
    "edge": {
        "display_name": "Microsoft Edge",
        "process_name": "msedge.exe",
        "class_prefix": "Chrome_WidgetWin_",
        "title_suffix_re": r"\s*(?:and \d+ more pages?\s*)?[-–—]\s*(?:Personal|Work|Profile \d+|.*?)\s*[-–—]\s*Microsoft.? Edge$",
        "newtab_url": "edge://newtab/",
        "user_data_parts": ("LOCALAPPDATA", "Microsoft", "Edge", "User Data"),
        "exe_candidates": (
            ("ProgramFiles(x86)", "Microsoft", "Edge", "Application", "msedge.exe"),
            ("ProgramFiles", "Microsoft", "Edge", "Application", "msedge.exe"),
            ("LOCALAPPDATA", "Microsoft", "Edge", "Application", "msedge.exe"),
        ),
        "which_names": ("msedge.exe", "msedge"),
        "supports_profile_flag": True,
    },
    "brave": {
        "display_name": "Brave",
        "process_name": "brave.exe",
        "class_prefix": "Chrome_WidgetWin_",
        "title_suffix_re": r"\s*[-–—]\s*Brave(?:\s*[-–—]\s*.*)?$",
        "newtab_url": "brave://newtab/",
        "user_data_parts": ("LOCALAPPDATA", "BraveSoftware", "Brave-Browser", "User Data"),
        "exe_candidates": (
            ("ProgramFiles", "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
            ("ProgramFiles(x86)", "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
            ("LOCALAPPDATA", "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
        ),
        "which_names": ("brave.exe", "brave"),
        "supports_profile_flag": True,
    },
    "vivaldi": {
        "display_name": "Vivaldi",
        "process_name": "vivaldi.exe",
        "class_prefix": "Chrome_WidgetWin_",
        "title_suffix_re": r"\s*[-–—]\s*Vivaldi(?:\s*[-–—]\s*.*)?$",
        "newtab_url": "vivaldi://newtab/",
        "user_data_parts": ("LOCALAPPDATA", "Vivaldi", "User Data"),
        "exe_candidates": (
            ("LOCALAPPDATA", "Vivaldi", "Application", "vivaldi.exe"),
            ("ProgramFiles", "Vivaldi", "Application", "vivaldi.exe"),
            ("ProgramFiles(x86)", "Vivaldi", "Application", "vivaldi.exe"),
        ),
        "which_names": ("vivaldi.exe", "vivaldi"),
        "supports_profile_flag": True,
    },
    "opera": {
        "display_name": "Opera",
        "process_name": "opera.exe",
        "class_prefix": "Chrome_WidgetWin_",
        "title_suffix_re": r"\s*[-–—]\s*Opera(?:\s*GX)?(?:\s*[-–—]\s*.*)?$",
        "newtab_url": "opera://startpage/",
        "user_data_parts": ("APPDATA", "Opera Software", "Opera Stable"),
        "alt_user_data_parts": (
            ("APPDATA", "Opera Software", "Opera GX Stable"),
        ),
        "exe_candidates": (
            ("LOCALAPPDATA", "Programs", "Opera", "opera.exe"),
            ("LOCALAPPDATA", "Programs", "Opera GX", "opera.exe"),
            ("ProgramFiles", "Opera", "opera.exe"),
            ("ProgramFiles(x86)", "Opera", "opera.exe"),
        ),
        "which_names": ("opera.exe", "opera"),
        "supports_profile_flag": True,
    },
    "arc": {
        "display_name": "Arc",
        "process_name": "arc.exe",
        "class_prefix": "Chrome_WidgetWin_",
        "title_suffix_re": r"\s*[-–—]\s*Arc(?:\s*[-–—]\s*.*)?$",
        "newtab_url": "chrome://newtab/",
        "user_data_parts": ("LOCALAPPDATA", "Arc", "User Data"),
        "user_data_glob_parts": ("LOCALAPPDATA", "Packages", "TheBrowserCompany.Arc_*", "LocalCache", "Local", "Arc", "User Data"),
        "exe_candidates": (
            ("LOCALAPPDATA", "Microsoft", "WindowsApps", "Arc.exe"),
            ("LOCALAPPDATA", "Arc", "Arc.exe"),
            ("ProgramFiles", "Arc", "Arc.exe"),
        ),
        "which_names": ("arc.exe", "arc"),
        "supports_profile_flag": True,
    },
}
FIREFOX_BROWSERS: Dict[str, Dict[str, Any]] = {
    "firefox": {
        "display_name": "Mozilla Firefox",
        "process_name": "firefox.exe",
        "class_name": "MozillaWindowClass",
        "title_suffix_re": r"\s*[-–—]\s*(?:Mozilla Firefox|Firefox)(?:\s*[-–—]\s*.*)?$",
        "newtab_url": "about:newtab",
        "profiles_root_parts": ("APPDATA", "Mozilla", "Firefox"),
        "exe_candidates": (
            ("ProgramFiles", "Mozilla Firefox", "firefox.exe"),
            ("ProgramFiles(x86)", "Mozilla Firefox", "firefox.exe"),
            ("LOCALAPPDATA", "Mozilla Firefox", "firefox.exe"),
        ),
        "which_names": ("firefox.exe", "firefox"),
    },
    "librewolf": {
        "display_name": "LibreWolf",
        "process_name": "librewolf.exe",
        "class_name": "MozillaWindowClass",
        "title_suffix_re": r"\s*[-–—]\s*LibreWolf(?:\s*[-–—]\s*.*)?$",
        "newtab_url": "about:newtab",
        "profiles_root_parts": ("APPDATA", "LibreWolf"),
        "exe_candidates": (
            ("ProgramFiles", "LibreWolf", "librewolf.exe"),
            ("ProgramFiles(x86)", "LibreWolf", "librewolf.exe"),
            ("LOCALAPPDATA", "LibreWolf", "librewolf.exe"),
        ),
        "which_names": ("librewolf.exe", "librewolf"),
    },
    "waterfox": {
        "display_name": "Waterfox",
        "process_name": "waterfox.exe",
        "class_name": "MozillaWindowClass",
        "title_suffix_re": r"\s*[-–—]\s*Waterfox(?:\s*[-–—]\s*.*)?$",
        "newtab_url": "about:newtab",
        "profiles_root_parts": ("APPDATA", "Waterfox"),
        "exe_candidates": (
            ("ProgramFiles", "Waterfox", "waterfox.exe"),
            ("ProgramFiles(x86)", "Waterfox", "waterfox.exe"),
            ("LOCALAPPDATA", "Waterfox", "waterfox.exe"),
        ),
        "which_names": ("waterfox.exe", "waterfox"),
    },
}

GENERIC_BROWSER_PROCESSES: frozenset[str] = frozenset(
    {
        "floorp.exe",
        "zen.exe",
        "tor.exe",
        "yandex.exe",
        "browser.exe",
        "whale.exe",
        "slimjet.exe",
        "maxthon.exe",
        "duckduckgo.exe",
    }
)

_CHROMIUM_BY_PROC: Dict[str, str] = {
    spec["process_name"].lower(): key for key, spec in CHROMIUM_BROWSERS.items()
}
_FIREFOX_BY_PROC: Dict[str, str] = {
    spec["process_name"].lower(): key for key, spec in FIREFOX_BROWSERS.items()
}


def is_chromium_browser(browser_id: Optional[str]) -> bool:
    return bool(browser_id) and str(browser_id).lower() in CHROMIUM_BROWSERS


def is_firefox_browser(browser_id: Optional[str]) -> bool:
    return bool(browser_id) and str(browser_id).lower() in FIREFOX_BROWSERS


def get_browser_spec(browser_id: str) -> Optional[Dict[str, Any]]:
    key = (browser_id or "").strip().lower()
    if key in CHROMIUM_BROWSERS:
        return CHROMIUM_BROWSERS[key]
    if key in FIREFOX_BROWSERS:
        return FIREFOX_BROWSERS[key]
    return None


def _entry_browser_key(entry: Dict[str, Any]) -> str:
    """Resolve canonical browser key ('chrome', 'edge', 'firefox', etc.) from a layout entry."""
    browser = str(entry.get("browser") or "").strip().lower()
    if browser:
        return browser
    wtype = str(entry.get("type") or "").strip().lower()
    if wtype in CHROMIUM_BROWSERS or wtype in FIREFOX_BROWSERS:
        return wtype
    return ""


def _resolve_env_path(parts: Sequence[str]) -> str:
    if not parts:
        return ""
    base = os.environ.get(parts[0], "")
    if not base:
        return ""
    return os.path.join(base, *parts[1:])


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("union", _INPUT_UNION),
    ]


_DPI_INITIALIZED = False
_WIN32_BOUND = False
_user32 = None
_dwmapi = None
_kernel32 = None


def init_dpi_awareness() -> str:
    """
    Enable Per-Monitor V2 DPI awareness before any user32/dwmapi geometry calls.
    Returns a string describing the awareness tier activated.
    """
    global _DPI_INITIALIZED
    if _DPI_INITIALIZED:
        return "already_initialized"

    if sys.platform != "win32":
        _DPI_INITIALIZED = True
        return "non_windows"

    mode = "none"
    try:
        user32 = ctypes.windll.user32
        fn = getattr(user32, "SetProcessDpiAwarenessContext", None)
        if fn is not None:
            fn.argtypes = [ctypes.c_void_p]
            fn.restype = wintypes.BOOL
            if fn(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2):
                mode = "per_monitor_v2"
    except Exception:
        pass

    if mode == "none":
        try:
            shcore = ctypes.windll.shcore
            fn = getattr(shcore, "SetProcessDpiAwareness", None)
            if fn is not None:
                fn.argtypes = [ctypes.c_int]
                fn.restype = ctypes.c_long
                hr = fn(PROCESS_PER_MONITOR_DPI_AWARE)
                if hr in (0, -2147024891):
                    mode = "per_monitor_v1"
        except Exception:
            pass

    if mode == "none":
        try:
            if ctypes.windll.user32.SetProcessDPIAware():
                mode = "system_dpi_aware"
        except Exception:
            pass

    _DPI_INITIALIZED = True
    return mode



def _ensure_win32():
    """Bind Win32 DLL prototypes after DPI awareness has been initialized."""
    global _WIN32_BOUND, _user32, _dwmapi, _kernel32
    if not _DPI_INITIALIZED:
        init_dpi_awareness()
    if _WIN32_BOUND:
        return _user32, _dwmapi, _kernel32

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _user32.IsWindow.argtypes = [wintypes.HWND]
    _user32.IsWindow.restype = wintypes.BOOL
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.IsIconic.restype = wintypes.BOOL
    _user32.IsZoomed.argtypes = [wintypes.HWND]
    _user32.IsZoomed.restype = wintypes.BOOL
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
    _user32.GetWindowRect.restype = wintypes.BOOL
    _user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.UINT,
    ]
    _user32.SetWindowPos.restype = wintypes.BOOL
    _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.ShowWindow.restype = wintypes.BOOL
    _user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    _user32.SetForegroundWindow.restype = wintypes.BOOL
    _user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    _user32.PostMessageW.restype = wintypes.BOOL
    _user32.SendMessageTimeoutW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    _user32.SendMessageTimeoutW.restype = ctypes.c_size_t
    _user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.GetWindowLongW.restype = ctypes.c_long
    _user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    _user32.GetWindow.restype = wintypes.HWND
    _user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    _user32.GetWindowTextLengthW.restype = ctypes.c_int
    _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetWindowTextW.restype = ctypes.c_int
    _user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetClassNameW.restype = ctypes.c_int
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.MessageBeep.argtypes = [wintypes.UINT]
    _user32.MessageBeep.restype = wintypes.BOOL
    _user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    _user32.SendInput.restype = wintypes.UINT
    _user32.SystemParametersInfoW.argtypes = [
        wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT,
    ]
    _user32.SystemParametersInfoW.restype = wintypes.BOOL
    _user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MONITORINFO)]
    _user32.GetMonitorInfoW.restype = wintypes.BOOL
    _user32.EnumDisplayMonitors.argtypes = [
        wintypes.HDC, ctypes.POINTER(RECT), ctypes.c_void_p, wintypes.LPARAM,
    ]
    _user32.EnumDisplayMonitors.restype = wintypes.BOOL

    _dwmapi.DwmGetWindowAttribute.argtypes = [
        wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
    ]
    _dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long

    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    ]
    _kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    _kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.ReadFile.argtypes = [
        wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
    ]
    _kernel32.ReadFile.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    _WIN32_BOUND = True
    return _user32, _dwmapi, _kernel32


def compute_border_insets(
    outer_rect: Tuple[int, int, int, int],
    visible_rect: Tuple[int, int, int, int],
) -> Dict[str, int]:
    """
    Compute visible bounds and invisible DWM frame border insets from
    (left, top, right, bottom) outer and extended-frame rectangles.
    Works accurately for negative-coordinate left/overhead monitors.
    """
    ol, ot, or_, ob = outer_rect
    vl, vt, vr, vb = visible_rect
    return {
        "x": int(vl),
        "y": int(vt),
        "w": int(vr - vl),
        "h": int(vb - vt),
        "pad_left": int(max(0, vl - ol)),
        "pad_top": int(max(0, vt - ot)),
        "pad_right": int(max(0, or_ - vr)),
        "pad_bottom": int(max(0, ob - vb)),
    }


def compute_compensated_rect(
    bounds: Dict[str, Any],
    live_insets: Optional[Tuple[int, int, int, int]] = None,
) -> Tuple[int, int, int, int]:
    """
    Compute exact SetWindowPos (x, y, w, h) compensated for Windows 11
    invisible DWM frame borders so visible edges match saved (x, y, w, h).
    """
    vis_x = int(bounds.get("x", 0))
    vis_y = int(bounds.get("y", 0))
    vis_w = max(100, int(bounds.get("w", 800)))
    vis_h = max(80, int(bounds.get("h", 600)))

    if live_insets is not None:
        pad_left, pad_top, pad_right, pad_bottom = (int(v) for v in live_insets)
    else:
        pad_left = int(bounds.get("pad_left", 0))
        pad_top = int(bounds.get("pad_top", 0))
        pad_right = int(bounds.get("pad_right", 0))
        pad_bottom = int(bounds.get("pad_bottom", 0))

    return (
        vis_x - pad_left,
        vis_y - pad_top,
        vis_w + pad_left + pad_right,
        vis_h + pad_top + pad_bottom,
    )



def get_window_bounds(hwnd: int) -> Tuple[Dict[str, int], bool]:
    """Read outer rect, DWM visible extended frame, border insets, and maximized state."""
    user32, dwmapi, _ = _ensure_win32()
    outer = RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(outer))

    vis = RECT()
    hr = dwmapi.DwmGetWindowAttribute(
        hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(vis), ctypes.sizeof(vis)
    )
    if hr != 0:
        vis = outer

    bounds = compute_border_insets(
        (outer.left, outer.top, outer.right, outer.bottom),
        (vis.left, vis.top, vis.right, vis.bottom),
    )
    return bounds, bool(user32.IsZoomed(hwnd))


def measure_live_insets(hwnd: int) -> Optional[Tuple[int, int, int, int]]:
    """Measure live DWM invisible border insets on a non-maximized window."""
    user32, dwmapi, _ = _ensure_win32()
    if not user32.IsWindow(hwnd) or user32.IsZoomed(hwnd) or user32.IsIconic(hwnd):
        return None
    outer = RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(outer)):
        return None
    vis = RECT()
    hr = dwmapi.DwmGetWindowAttribute(
        hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(vis), ctypes.sizeof(vis)
    )
    if hr != 0:
        return None
    b = compute_border_insets(
        (outer.left, outer.top, outer.right, outer.bottom),
        (vis.left, vis.top, vis.right, vis.bottom),
    )
    return (b["pad_left"], b["pad_top"], b["pad_right"], b["pad_bottom"])


def get_active_monitor_work_areas() -> List[Tuple[int, int, int, int]]:
    """
    Query active monitors' work areas (rcWork) as (left, top, right, bottom) tuples
    in physical pixels (excluding taskbar). Primary monitor is placed first when known.
    """
    areas: List[Tuple[int, int, int, int]] = []
    primary_areas: List[Tuple[int, int, int, int]] = []

    if sys.platform == "win32":
        try:
            user32, _, _ = _ensure_win32()
            MONITORENUMPROC = ctypes.WINFUNCTYPE(
                wintypes.BOOL,
                wintypes.HANDLE,
                wintypes.HDC,
                ctypes.POINTER(RECT),
                wintypes.LPARAM,
            )

            def _cb(hmon: int, _hdc: int, _lprect: Any, _lparam: int) -> bool:
                mi = MONITORINFO()
                mi.cbSize = ctypes.sizeof(MONITORINFO)
                if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                    rc = mi.rcWork
                    rect = (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))
                    if rect[2] > rect[0] and rect[3] > rect[1]:
                        if mi.dwFlags & 1:  # MONITORINFOF_PRIMARY
                            primary_areas.append(rect)
                        else:
                            areas.append(rect)
                return True

            user32.EnumDisplayMonitors(None, None, MONITORENUMPROC(_cb), 0)
        except Exception:
            pass

    ordered = primary_areas + areas
    if ordered:
        return ordered
    return [_get_primary_work_area()]


def _rect_intersection_area(
    a: Tuple[int, int, int, int],
    b: Tuple[int, int, int, int],
) -> Tuple[int, int, int]:
    ix = max(0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[3], b[3]) - max(a[1], b[1]))
    return ix, iy, ix * iy


def _distance_to_rect(cx: float, cy: float, r: Tuple[int, int, int, int]) -> float:
    dx = 0.0
    if cx < r[0]:
        dx = r[0] - cx
    elif cx > r[2]:
        dx = cx - r[2]
    dy = 0.0
    if cy < r[1]:
        dy = r[1] - cy
    elif cy > r[3]:
        dy = cy - r[3]
    return (dx * dx + dy * dy) ** 0.5


def clamp_bounds_to_monitors(
    bounds: Dict[str, Any],
    work_areas: Optional[Sequence[Tuple[int, int, int, int]]] = None,
    is_maximized: bool = False,
) -> Dict[str, Any]:
    """
    Safety-clamp saved window bounds against active monitor work areas (rcWork).

    - When the window is already substantially visible on an active monitor
      (exact monitor configuration matches), returns the original bounds dict
      unchanged (1:1 exact pixel coordinates).
    - When saved bounds fall completely or substantially off-screen (monitor
      unplugged, resolution lowered, or DPI changed), clamps position and size
      cleanly onto the nearest active monitor's work area (or primary fallback).
    """
    monitors = [
        (int(m[0]), int(m[1]), int(m[2]), int(m[3]))
        for m in (work_areas if work_areas is not None else get_active_monitor_work_areas())
        if len(m) == 4 and int(m[2]) > int(m[0]) and int(m[3]) > int(m[1])
    ]
    if not monitors:
        monitors = [_get_primary_work_area()]

    x = int(bounds.get("x", 0))
    y = int(bounds.get("y", 0))
    w = max(120, int(bounds.get("w", 800)))
    h = max(80, int(bounds.get("h", 600)))
    win_rect = (x, y, x + w, y + h)
    win_area = max(1, w * h)
    cx = x + w / 2.0
    cy = y + h / 2.0

    # Check if already on an active monitor (preserve 1:1 pixel bounds when matching)
    if is_maximized:
        for ml, mt, mr, mb in monitors:
            if ml - 16 <= cx <= mr + 16 and mt - 16 <= cy <= mb + 16:
                return dict(bounds)
    else:
        for mon in monitors:
            ml, mt, mr, mb = mon
            ix, iy, area = _rect_intersection_area(win_rect, mon)
            min_vis_w = min(w, mr - ml, 120)
            min_vis_h = min(h, mb - mt, 80)
            top_reachable = (mt - 40) <= y <= (mb - 40)
            if ix >= min_vis_w and iy >= min_vis_h and area >= 0.5 * win_area and top_reachable:
                return dict(bounds)

    # Pick nearest active monitor: prefer largest intersection, then closest center
    best_mon = monitors[0]
    best_overlap = -1
    best_dist = float("inf")
    for mon in monitors:
        _, _, ov = _rect_intersection_area(win_rect, mon)
        dist = _distance_to_rect(cx, cy, mon)
        if ov > best_overlap or (ov == best_overlap and dist < best_dist):
            best_overlap = ov
            best_dist = dist
            best_mon = mon

    ml, mt, mr, mb = best_mon
    mon_w = max(120, mr - ml)
    mon_h = max(80, mb - mt)

    new_w = min(w, mon_w)
    new_h = min(h, mon_h)
    new_x = max(ml, min(x, mr - new_w))
    new_y = max(mt, min(y, mb - new_h))

    clamped = dict(bounds)
    clamped["x"] = int(new_x)
    clamped["y"] = int(new_y)
    clamped["w"] = int(new_w)
    clamped["h"] = int(new_h)
    return clamped


def classify_workspace_window(process_name: str, class_name: str) -> Optional[str]:
    """
    Classify managed workspace windows:
    - Chromium browsers (chrome, edge, brave, vivaldi, opera, arc)
    - Firefox-family browsers (firefox, librewolf, waterfox)
    - Known generic browsers
    - File Explorer CabinetWClass windows
    """
    proc = (process_name or "").strip().lower()
    cls = (class_name or "").strip()
    if proc == "explorer.exe" and cls == "CabinetWClass":
        return "explorer"
    if proc in _CHROMIUM_BY_PROC and cls.startswith("Chrome_WidgetWin_"):
        return _CHROMIUM_BY_PROC[proc]
    if proc in _FIREFOX_BY_PROC and cls == "MozillaWindowClass":
        return _FIREFOX_BY_PROC[proc]
    if proc in GENERIC_BROWSER_PROCESSES:
        return "generic"
    return None


def _is_window_cloaked(hwnd: int) -> bool:
    _, dwmapi, _ = _ensure_win32()
    cloaked = wintypes.DWORD(0)
    hr = dwmapi.DwmGetWindowAttribute(
        hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked)
    )
    return hr == 0 and cloaked.value != 0


def _get_window_title(hwnd: int) -> str:
    user32, _, _ = _ensure_win32()
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def _get_window_class(hwnd: int) -> str:
    user32, _, _ = _ensure_win32()
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def _get_process_info(hwnd: int) -> Tuple[int, str]:
    user32, _, kernel32 = _ensure_win32()
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return 0, ""
    hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not hproc:
        return int(pid.value), ""
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size)):
            return int(pid.value), os.path.basename(buf.value)
        return int(pid.value), ""
    finally:
        kernel32.CloseHandle(hproc)


def enumerate_managed_windows(include_minimized: bool = False) -> List[Dict[str, Any]]:
    """Enumerate visible top-level managed Chrome and File Explorer windows."""
    user32, _, _ = _ensure_win32()
    results: List[Dict[str, Any]] = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _callback(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd) or _is_window_cloaked(hwnd):
            return True
        if user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOOLWINDOW:
            return True
        if user32.GetWindow(hwnd, GW_OWNER):
            return True

        is_min = bool(user32.IsIconic(hwnd))
        if is_min and not include_minimized:
            return True

        cls_name = _get_window_class(hwnd)
        pid, proc_name = _get_process_info(hwnd)
        app_type = classify_workspace_window(proc_name, cls_name)
        if app_type is None:
            return True

        bounds, is_max = get_window_bounds(hwnd)
        if not is_min and (bounds["w"] < 120 or bounds["h"] < 80):
            return True

        results.append(
            {
                "hwnd": int(hwnd),
                "pid": pid,
                "process_name": proc_name,
                "class_name": cls_name,
                "type": app_type,
                "title": _get_window_title(hwnd),
                "bounds": bounds,
                "is_maximized": is_max,
                "is_minimized": is_min,
            }
        )
        return True

    user32.EnumWindows(WNDENUMPROC(_callback), 0)
    return results


def _read_file_shared(path: str) -> bytes:
    """Read a potentially Chrome-locked file via Win32 shared-access handle."""
    _, _, kernel32 = _ensure_win32()
    handle = kernel32.CreateFileW(
        path, GENERIC_READ, FILE_SHARE_ALL, None, OPEN_EXISTING, 0, None
    )
    if handle == INVALID_HANDLE_VALUE:
        return b""
    try:
        chunks: List[bytes] = []
        buf = ctypes.create_string_buffer(65536)
        rd = wintypes.DWORD(0)
        while kernel32.ReadFile(handle, buf, 65536, ctypes.byref(rd), None):
            if rd.value == 0:
                break
            chunks.append(buf.raw[: rd.value])
        return b"".join(chunks)
    finally:
        kernel32.CloseHandle(handle)



# ---------------------------------------------------------------------------
# Chromium Profile Discovery, SNSS Session Parser & UIA Inspector
# ---------------------------------------------------------------------------

def get_chromium_user_data_dir(browser_id: str = "chrome") -> str:
    spec = CHROMIUM_BROWSERS.get((browser_id or "chrome").lower(), CHROMIUM_BROWSERS["chrome"])
    primary = _resolve_env_path(spec["user_data_parts"])
    if primary and os.path.isdir(primary):
        return primary
    for alt_parts in spec.get("alt_user_data_parts") or ():
        alt = _resolve_env_path(alt_parts)
        if alt and os.path.isdir(alt):
            return alt
    glob_parts = spec.get("user_data_glob_parts")
    if glob_parts:
        pattern = _resolve_env_path(glob_parts)
        if pattern:
            matches = sorted(glob.glob(pattern))
            for m in matches:
                if os.path.isdir(m):
                    return m
    return primary


def get_chrome_user_data_dir() -> str:
    return get_chromium_user_data_dir("chrome")


def _safe_profile_subpath(user_data_dir: str, profile_dir: str, *leaf: str) -> Optional[str]:
    """Clamp profile subpath strictly within user_data_dir to prevent traversal."""
    if not user_data_dir or not profile_dir:
        return None
    if profile_dir in (".", "..") or "/" in profile_dir or "\\" in profile_dir:
        return None
    root = os.path.realpath(user_data_dir)
    target = os.path.realpath(os.path.join(root, profile_dir, *leaf))
    try:
        if os.path.commonpath([root, target]) != root:
            return None
    except ValueError:
        return None
    return target


def load_chromium_profiles(
    browser_id: str = "chrome",
    user_data_dir: Optional[str] = None,
) -> Dict[str, Dict[str, Any]]:
    """Load Chromium profile metadata from Local State (profile.info_cache)."""
    user_data = user_data_dir or get_chromium_user_data_dir(browser_id)
    local_state_path = os.path.join(user_data, "Local State")
    profiles: Dict[str, Dict[str, Any]] = {}
    if not os.path.isfile(local_state_path):
        return {"Default": {"names": ["Default"], "last_active": True}}

    try:
        raw = _read_file_shared(local_state_path)
        data = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
    except Exception:
        return {"Default": {"names": ["Default"], "last_active": True}}

    prof_block = data.get("profile", {})
    info_cache = prof_block.get("info_cache", {})
    last_active = set(prof_block.get("last_active_profiles") or [])

    for pdir, meta in info_cache.items():
        if not isinstance(meta, dict):
            continue
        names = []
        for key in ("name", "shortcut_name", "gaia_name", "user_name"):
            val = str(meta.get(key) or "").strip()
            if val and val not in names:
                names.append(val)
        if pdir not in names:
            names.append(pdir)
        profiles[pdir] = {"names": names, "last_active": pdir in last_active}

    if not profiles:
        profiles["Default"] = {"names": ["Default"], "last_active": True}
    return profiles


def load_chrome_profiles() -> Dict[str, Dict[str, Any]]:
    return load_chromium_profiles("chrome")


def query_browser_cmdline_profiles(
    process_names: Optional[Sequence[str]] = None,
) -> Dict[int, str]:
    """
    Inspect running browser command lines for Chromium --profile-directory
    and Firefox-family -P / --profile flags.
    """
    if process_names is None:
        names = ["chrome.exe"]
    else:
        names = [
            p.strip().lower()
            for p in process_names
            if re.fullmatch(r"[A-Za-z0-9._-]+\.exe", (p or "").strip())
        ]
    if not names:
        return {}

    filter_expr = " OR ".join(f"Name='{n}'" for n in sorted(set(names)))
    ps_script = (
        f"Get-CimInstance Win32_Process -Filter \"{filter_expr}\" | "
        "Select-Object ProcessId, CommandLine | ConvertTo-Json -Compress"
    )
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
            capture_output=True,
            text=True,
            creationflags=CREATE_NO_WINDOW,
            timeout=6,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return {}
        parsed = json.loads(proc.stdout)
        rows = parsed if isinstance(parsed, list) else [parsed]
    except Exception:
        return {}

    pid_map: Dict[int, str] = {}
    chrom_pat = re.compile(r'--profile-directory=(?:"([^"]+)"|([^\s]+))', re.IGNORECASE)
    ff_p_pat = re.compile(r'(?:^|\s)-P\s+(?:"([^"]+)"|([^\s]+))', re.IGNORECASE)
    ff_dir_pat = re.compile(r'(?:^|\s)(?:-profile|--profile)\s+(?:"([^"]+)"|([^\s]+))', re.IGNORECASE)
    for row in rows:
        if not isinstance(row, dict) or not row.get("ProcessId"):
            continue
        cmd = str(row.get("CommandLine") or "")
        for pat in (chrom_pat, ff_p_pat, ff_dir_pat):
            m = pat.search(cmd)
            if m:
                prof = (m.group(1) or m.group(2) or "").strip()
                if prof:
                    pid_map[int(row["ProcessId"])] = prof
                    break
    return pid_map


def query_chrome_cmdline_profiles() -> Dict[int, str]:
    return query_browser_cmdline_profiles(["chrome.exe"])


def normalize_url(url: str) -> str:
    """Normalize a captured URL string into a valid launchable URL."""
    u = (url or "").strip()
    if not u or any(ch in u for ch in ("\r", "\n", "\x00")):
        return ""
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", u) or u.lower().startswith(SAFE_URL_PREFIXES):
        return u
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", u) and not re.match(
        r"^(127\.0\.0\.1|localhost|\d{1,3}(?:\.\d{1,3}){3}):\d+(/|$)", u, re.IGNORECASE
    ):
        # Preserve explicit schemes (e.g. javascript:, data:) so validator rejects them
        return u
    if re.match(r"^(127\.0\.0\.1|localhost|\d{1,3}(?:\.\d{1,3}){3})(:\d+)?(/|$)", u, re.IGNORECASE):
        return "http://" + u
    if "." in u.split("/")[0]:
        return "https://" + u
    return u


def is_safe_launch_url(url: str) -> bool:
    """Validate URL scheme against ALLOWED_URL_SCHEMES before launching."""
    u = normalize_url(url)
    if not u or any(ch in u for ch in ("\r", "\n", "\x00")):
        return False
    parsed = urllib.parse.urlsplit(u)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ALLOWED_URL_SCHEMES:
        return False
    if scheme in ("http", "https") and not parsed.netloc:
        return False
    return True


def is_mission_control_url(url: str) -> bool:
    low = (url or "").strip().lower()
    return any(pat in low for pat in MISSION_CONTROL_PATTERNS)


def is_mission_control_window(title: str, urls: Sequence[str] = ()) -> bool:
    """Detect SSG Mission Control by window title or resolved URL."""
    if MISSION_CONTROL_TITLE_TOKEN in (title or "").strip().lower():
        return True
    return any(is_mission_control_url(u) for u in urls)


def _canonical_url_key(url: str) -> str:
    """
    Canonicalize a URL for equality/deduplication comparison without losing
    local ports or distinct paths (e.g., https://github.com == https://github.com/,
    while http://127.0.0.1:8188/loras != http://127.0.0.1:8188/).
    """
    norm = normalize_url(url)
    if not norm:
        return ""
    parsed = urllib.parse.urlsplit(norm)
    if not parsed.scheme or not parsed.netloc:
        return norm.lower().rstrip("/")
    path = parsed.path or ""
    if path == "/":
        path = ""
    return urllib.parse.urlunsplit(
        (parsed.scheme.lower(), parsed.netloc.lower(), path, parsed.query, parsed.fragment)
    )


def _strip_browser_window_suffix(title: str, browser_id: str = "chrome") -> str:
    """Strip trailing browser brand/profile suffix from a window title."""
    t = (title or "").strip()
    spec = get_browser_spec(browser_id)
    if spec and spec.get("title_suffix_re"):
        t = re.sub(spec["title_suffix_re"], "", t, flags=re.IGNORECASE)
    return t.strip()


def _strip_chrome_window_suffix(title: str) -> str:
    """Strip trailing ' - Google Chrome' (and optional profile suffix) from a window title."""
    return _strip_browser_window_suffix(title, "chrome")


_TAB_STATUS_SUFFIX_RE = re.compile(
    r"\s*[-–—]\s*(?:"
    r"Audio playing|Audio muted|Playing audio|Muted|"
    r"Memory Saver|Inactive tab|High memory usage|"
    r"Sharing this tab|Using camera|Using microphone|"
    r"Pinned|Google Chrome(?:\s*[-–—]\s*.*)?|"
    r"Microsoft.? Edge(?:\s*[-–—]\s*.*)?|"
    r"Brave(?:\s*[-–—]\s*.*)?|"
    r"Vivaldi(?:\s*[-–—]\s*.*)?|"
    r"Opera(?:\s*GX)?(?:\s*[-–—]\s*.*)?|"
    r"Mozilla Firefox(?:\s*[-–—]\s*.*)?|Firefox|LibreWolf|Waterfox"
    r")$",
    re.IGNORECASE,
)


def _clean_tab_title(title: str) -> str:
    """Normalize a browser UIA tab title by removing transient status suffixes."""
    t = (title or "").strip()
    while t:
        cleaned = _TAB_STATUS_SUFFIX_RE.sub("", t).strip()
        if cleaned == t:
            break
        t = cleaned
    return re.sub(r"\s+", " ", t).strip()


def match_builtin_ssg_url(title: str) -> Optional[str]:
    """Resolve known local SSG web app tab/window titles to their local URLs."""
    low = _clean_tab_title(title).lower()
    if not low:
        return None
    for token, url in BUILTIN_SSG_TITLE_URLS:
        if low == token or low.startswith(token) or token in low:
            return url
    return None


def filter_browser_urls(
    urls: Sequence[str],
    default_newtab: str = "chrome://newtab/",
) -> List[str]:
    """
    Validate URL schemes, drop blank/new-tab URLs only when other valid URLs
    exist, always preserving at least one valid URL per window and never
    filtering http://127.0.0.1:* or http://localhost:* URLs.
    """
    cleaned = [
        norm for norm in (normalize_url(raw) for raw in urls)
        if norm and is_safe_launch_url(norm)
    ]
    if not cleaned:
        return [default_newtab] if is_safe_launch_url(default_newtab) else ["about:blank"]
    non_blank = [
        u for u in cleaned
        if not u.lower().startswith(BLANK_URL_PREFIXES)
    ]
    return non_blank if non_blank else [cleaned[0]]


def filter_chrome_urls(urls: Sequence[str]) -> List[str]:
    return filter_browser_urls(urls, default_newtab="chrome://newtab/")



def _parse_pickle_navigation(payload: bytes) -> Optional[Tuple[int, int, str, str]]:
    """Decode Chromium SNSS UpdateTabNavigation Pickle payload."""
    if len(payload) < 16:
        return None
    _plen, tab_id, nav_idx, url_len = struct.unpack_from("<IIII", payload, 0)
    off = 16
    if off + url_len > len(payload):
        return None
    url = payload[off : off + url_len].decode("utf-8", errors="replace")
    off += (url_len + 3) & ~3
    title = ""
    if off + 4 <= len(payload):
        tlen = struct.unpack_from("<I", payload, off)[0]
        off += 4
        if off + tlen * 2 <= len(payload):
            title = payload[off : off + tlen * 2].decode("utf-16-le", errors="replace")
    return int(tab_id), int(nav_idx), url, title


def parse_snss_session_bytes(data: bytes) -> List[Dict[str, Any]]:
    """
    Parse Chromium SNSS binary session bytes into open windows and ordered tabs,
    strictly grouped by Chrome's internal window_id.
    """
    if len(data) < 8 or data[:4] != b"SNSS":
        return []
    pos = 8
    tab_win: Dict[int, int] = {}
    tab_idx: Dict[int, int] = {}
    tab_navs: Dict[int, Dict[int, Tuple[str, str]]] = {}
    tab_sel_nav: Dict[int, int] = {}
    win_sel_tab: Dict[int, int] = {}
    win_type: Dict[int, int] = {}
    win_bounds: Dict[int, Tuple[int, int, int, int, int]] = {}
    closed_tabs: Set[int] = set()
    closed_wins: Set[int] = set()

    while pos + 2 <= len(data):
        sz = struct.unpack_from("<H", data, pos)[0]
        pos += 2
        if sz == 0 or pos + sz > len(data):
            break
        cid = data[pos]
        pl = data[pos + 1 : pos + sz]
        pos += sz

        if cid == 0 and len(pl) >= 8:
            wid, tid = struct.unpack_from("<II", pl, 0)
            tab_win[tid] = wid
            closed_tabs.discard(tid)
            closed_wins.discard(wid)
        elif cid == 2 and len(pl) >= 8:
            tid, idx = struct.unpack_from("<II", pl, 0)
            tab_idx[tid] = idx
        elif cid == 6:
            res = _parse_pickle_navigation(pl)
            if res:
                tid, nidx, url, title = res
                tab_navs.setdefault(tid, {})[nidx] = (url, title)
        elif cid == 7 and len(pl) >= 8:
            tid, nidx = struct.unpack_from("<II", pl, 0)
            tab_sel_nav[tid] = nidx
        elif cid == 8 and len(pl) >= 8:
            wid, sidx = struct.unpack_from("<II", pl, 0)
            win_sel_tab[wid] = sidx
        elif cid == 9 and len(pl) >= 8:
            wid, wtype = struct.unpack_from("<II", pl, 0)
            win_type[wid] = wtype
        elif cid == 14 and len(pl) >= 24:
            wid, x, y, w, h, st = struct.unpack_from("<IiiiiI", pl, 0)
            win_bounds[wid] = (x, y, w, h, st)
        elif cid == 16 and len(pl) >= 4:
            closed_tabs.add(struct.unpack_from("<I", pl, 0)[0])
        elif cid == 17 and len(pl) >= 4:
            closed_wins.add(struct.unpack_from("<I", pl, 0)[0])

    grouped: Dict[int, List[Tuple[int, int, str, str]]] = {}
    for tid, wid in tab_win.items():
        if tid in closed_tabs or wid in closed_wins:
            continue
        navs = tab_navs.get(tid)
        if not navs:
            continue
        nidx = tab_sel_nav.get(tid)
        if nidx not in navs:
            nidx = max(navs.keys())
        url, title = navs[nidx]
        grouped.setdefault(wid, []).append((tab_idx.get(tid, 9999), tid, normalize_url(url), title))

    windows: List[Dict[str, Any]] = []
    for wid, tabs in grouped.items():
        tabs.sort(key=lambda t: (t[0], t[1]))
        windows.append(
            {
                "window_id": wid,
                "tabs": [{"url": u, "title": t} for _, _, u, t in tabs if u],
                "selected_tab": win_sel_tab.get(wid, 0),
                "window_type": win_type.get(wid, 0),
                "bounds": win_bounds.get(wid),
            }
        )
    return windows


def load_all_profile_snss_windows(
    profiles: Dict[str, Dict[str, Any]],
    user_data_dir: Optional[str] = None,
    browser_id: str = "chrome",
) -> List[Dict[str, Any]]:
    """
    Read latest non-empty Sessions/Session_*, Sessions/Apps_*, and legacy
    Current Session / Current Tabs SNSS files per Chromium profile, strictly
    grouped by internal window_id.
    """
    user_data = user_data_dir or get_chromium_user_data_dir(browser_id)
    all_snss: List[Dict[str, Any]] = []
    for pdir in profiles:
        p_root = _safe_profile_subpath(user_data, pdir)
        if not p_root:
            continue
        sdir = os.path.join(p_root, "Sessions")
        found_session_wins = False

        if os.path.isdir(sdir):
            for prefix in ("Session_*", "Apps_*"):
                candidates = sorted(
                    glob.glob(os.path.join(sdir, prefix)),
                    key=lambda p: os.path.getmtime(p),
                    reverse=True,
                )
                for path in candidates:
                    data = _read_file_shared(path)
                    if len(data) < 16 or data[:4] != b"SNSS":
                        continue
                    wins = parse_snss_session_bytes(data)
                    for w in wins:
                        w["profile_dir"] = pdir
                        w["source_file"] = os.path.basename(path)
                        all_snss.append(w)
                    if wins:
                        if prefix == "Session_*":
                            found_session_wins = True
                        break

        if not found_session_wins:
            for legacy_name in ("Current Session", "Current Tabs"):
                legacy_path = os.path.join(p_root, legacy_name)
                if not os.path.isfile(legacy_path):
                    continue
                data = _read_file_shared(legacy_path)
                if len(data) < 16 or data[:4] != b"SNSS":
                    continue
                wins = parse_snss_session_bytes(data)
                for w in wins:
                    w["profile_dir"] = pdir
                    w["source_file"] = legacy_name
                    all_snss.append(w)
                if wins:
                    break
    return all_snss


def load_profile_history_index(
    profile_dir: str,
    user_data_dir: Optional[str] = None,
    limit: int = 4000,
    browser_id: str = "chrome",
) -> List[Dict[str, Any]]:
    """
    Copy a Chromium profile's SQLite History DB to a temp file (avoiding lock errors)
    and return recent {url, title} records ordered by last_visit_time DESC.
    """
    user_data = user_data_dir or get_chromium_user_data_dir(browser_id)
    hist_path = _safe_profile_subpath(user_data, profile_dir, "History")
    if not hist_path or not os.path.isfile(hist_path):
        return []

    tmp_path = ""
    try:
        raw = _read_file_shared(hist_path)
        fd, tmp_path = tempfile.mkstemp(prefix="ssg_chrome_hist_", suffix=".sqlite")
        os.close(fd)
        if raw:
            with open(tmp_path, "wb") as f:
                f.write(raw)
        else:
            shutil.copy2(hist_path, tmp_path)

        conn = sqlite3.connect(tmp_path)
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT url, title, last_visit_time, visit_count "
                "FROM urls "
                "WHERE url IS NOT NULL AND url != '' AND title IS NOT NULL AND title != '' "
                "ORDER BY last_visit_time DESC "
                "LIMIT ?",
                (int(limit),),
            )
            rows = cur.fetchall()
        finally:
            conn.close()

        entries: List[Dict[str, Any]] = []
        for url, title, last_visit, visit_count in rows:
            norm = normalize_url(str(url or ""))
            t = str(title or "").strip()
            if norm and t:
                entries.append(
                    {
                        "url": norm,
                        "title": t,
                        "last_visit_time": int(last_visit or 0),
                        "visit_count": int(visit_count or 0),
                    }
                )
        return entries
    except Exception:
        return []
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass


def load_profile_bookmarks_index(
    profile_dir: str,
    user_data_dir: Optional[str] = None,
    browser_id: str = "chrome",
) -> List[Dict[str, str]]:
    """Read a Chromium profile's Bookmarks JSON and return flat {url, title} entries."""
    user_data = user_data_dir or get_chromium_user_data_dir(browser_id)
    bm_path = _safe_profile_subpath(user_data, profile_dir, "Bookmarks")
    if not bm_path or not os.path.isfile(bm_path):
        return []

    try:
        raw = _read_file_shared(bm_path)
        if raw:
            data = json.loads(raw.decode("utf-8", errors="replace"))
        else:
            with open(bm_path, "r", encoding="utf-8", errors="replace") as f:
                data = json.load(f)
    except Exception:
        return []

    entries: List[Dict[str, str]] = []

    def _walk(node: Any) -> None:
        if not isinstance(node, dict):
            return
        if node.get("type") == "url":
            url = normalize_url(str(node.get("url") or ""))
            title = str(node.get("name") or "").strip()
            if url and title:
                entries.append({"url": url, "title": title})
        for child in node.get("children") or []:
            _walk(child)

    roots = data.get("roots") if isinstance(data, dict) else None
    if isinstance(roots, dict):
        for root_node in roots.values():
            _walk(root_node)
    return entries


def _normalize_uia_rows(rows: Sequence[Any]) -> Dict[int, Dict[str, Any]]:
    """Normalize and left-to-right sort per-HWND UIA tab/URL inspection rows."""
    result: Dict[int, Dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict) or not row.get("hwnd"):
            continue
        raw_tabs = row.get("tabs")
        if raw_tabs is None:
            raw_tabs = row.get("tab_titles") or []
        if isinstance(raw_tabs, (dict, str)):
            raw_tabs = [raw_tabs]

        norm_tabs: List[Dict[str, Any]] = []
        for idx, item in enumerate(raw_tabs):
            if isinstance(item, dict):
                title = str(item.get("title") or "").strip()
                if not title:
                    continue
                norm_tabs.append(
                    {
                        "title": title,
                        "left": float(item.get("left", 1000000 + idx)),
                        "top": float(item.get("top", idx)),
                        "selected": bool(item.get("selected", False)),
                        "seq": int(item.get("seq", idx)),
                        "has_rect": bool(item.get("has_rect", True)),
                    }
                )
            elif isinstance(item, str) and item.strip():
                norm_tabs.append(
                    {
                        "title": item.strip(),
                        "left": float(idx),
                        "top": 0.0,
                        "selected": False,
                        "seq": idx,
                        "has_rect": False,
                    }
                )

        if any(t["has_rect"] for t in norm_tabs):
            norm_tabs = [t for t in norm_tabs if t["has_rect"]]
        norm_tabs.sort(key=lambda t: (round(t["left"], 1), round(t["top"], 1), t["seq"]))

        selected_idx = next((i for i, t in enumerate(norm_tabs) if t["selected"]), None)
        phints = row.get("profile_hints") or []
        if isinstance(phints, str):
            phints = [phints]
        result[int(row["hwnd"])] = {
            "active_url": str(row.get("active_url") or "").strip(),
            "tabs": norm_tabs,
            "tab_titles": [t["title"] for t in norm_tabs],
            "selected_tab_index": selected_idx,
            "profile_hints": [str(p).strip() for p in phints if str(p).strip()],
        }
    return result



def inspect_chrome_windows_uia(hwnds: Sequence[int]) -> Dict[int, Dict[str, Any]]:
    """
    Query Windows UI Automation (single hidden PowerShell call) for open
    Chrome windows to capture per-HWND TabItems sorted left-to-right by
    BoundingRectangle.Left, active address bar / document URL, and profile hints.
    """
    if not hwnds:
        return {}
    hwnd_csv = ",".join(str(int(h)) for h in hwnds)
    ps_script = (
        "Add-Type -AssemblyName UIAutomationClient;"
        "Add-Type -AssemblyName UIAutomationTypes;"
        "$target = @(" + hwnd_csv + ");"
        "$out = @();"
        "foreach ($h in $target) {"
        "  try {"
        "    $el = [System.Windows.Automation.AutomationElement]::FromHandle([IntPtr]$h);"
        "    if ($null -eq $el) { continue }"
        "    $tabCond = New-Object System.Windows.Automation.PropertyCondition("
        "      [System.Windows.Automation.AutomationElement]::ControlTypeProperty,"
        "      [System.Windows.Automation.ControlType]::TabItem);"
        "    $tabs = @(); $seq = 0;"
        "    foreach ($t in $el.FindAll([System.Windows.Automation.TreeScope]::Descendants, $tabCond)) {"
        "      $tn = [string]$t.Current.Name; if (-not $tn) { continue }"
        "      $r = $t.Current.BoundingRectangle;"
        "      $hr = (-not $r.IsEmpty) -and ($r.Width -gt 0) -and ($r.Height -gt 0);"
        "      $left = if ($hr) { [double]$r.Left } else { [double](1000000 + $seq) };"
        "      $top = if ($hr) { [double]$r.Top } else { [double]$seq };"
        "      $sel = $false; $sp = $null;"
        "      if ($t.TryGetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern, [ref]$sp)) {"
        "        $sel = [bool]$sp.Current.IsSelected;"
        "      }"
        "      $tabs += [PSCustomObject]@{title=$tn; left=$left; top=$top; selected=$sel; seq=$seq; has_rect=$hr};"
        "      $seq++;"
        "    }"
        "    $url = '';"
        "    $editCond = New-Object System.Windows.Automation.PropertyCondition("
        "      [System.Windows.Automation.AutomationElement]::ControlTypeProperty,"
        "      [System.Windows.Automation.ControlType]::Edit);"
        "    foreach ($e in $el.FindAll([System.Windows.Automation.TreeScope]::Descendants, $editCond)) {"
        "      if ([string]$e.Current.Name -match 'Address|URL|Search') {"
        "        $vp = $null;"
        "        if ($e.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$vp)) {"
        "          $v = [string]$vp.Current.Value; if ($v) { $url = $v; break }"
        "        }"
        "      }"
        "    }"
        "    if (-not $url) {"
        "      $docCond = New-Object System.Windows.Automation.PropertyCondition("
        "        [System.Windows.Automation.AutomationElement]::ControlTypeProperty,"
        "        [System.Windows.Automation.ControlType]::Document);"
        "      foreach ($d in $el.FindAll([System.Windows.Automation.TreeScope]::Descendants, $docCond)) {"
        "        $vp = $null;"
        "        if ($d.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$vp)) {"
        "          $v = [string]$vp.Current.Value;"
        "          if ($v -match '^[a-zA-Z][a-zA-Z0-9+.-]*://') { $url = $v; break }"
        "        }"
        "      }"
        "    }"
        "    $profHints = @();"
        "    $btnCond = New-Object System.Windows.Automation.PropertyCondition("
        "      [System.Windows.Automation.AutomationElement]::ControlTypeProperty,"
        "      [System.Windows.Automation.ControlType]::Button);"
        "    foreach ($b in $el.FindAll([System.Windows.Automation.TreeScope]::Descendants, $btnCond)) {"
        "      if ([string]$b.Current.ClassName -match 'Avatar' -or [string]$b.Current.Name -match 'Profile|You') {"
        "        $profHints += [string]$b.Current.Name;"
        "      }"
        "    }"
        "    $out += [PSCustomObject]@{hwnd=$h; active_url=$url; tabs=$tabs; profile_hints=$profHints};"
        "  } catch {}"
        "}"
        "$out | ConvertTo-Json -Depth 5 -Compress"
    )
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
            capture_output=True,
            text=True,
            creationflags=CREATE_NO_WINDOW,
            timeout=12,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return {}
        parsed = json.loads(proc.stdout)
        rows = parsed if isinstance(parsed, list) else [parsed]
    except Exception:
        return {}

    return _normalize_uia_rows(rows)



def _guess_profile_from_hints(
    title: str,
    pid: int,
    cmdline_map: Dict[int, str],
    uia_hints: Sequence[str],
    profiles: Dict[str, Dict[str, Any]],
) -> Optional[str]:
    if pid in cmdline_map and cmdline_map[pid] in profiles:
        return cmdline_map[pid]

    haystacks = [h.lower() for h in uia_hints if h] + [(title or "").lower()]
    for text in haystacks:
        for pdir, meta in profiles.items():
            for name in meta.get("names", []):
                low = name.lower()
                if len(low) >= 2 and low in text:
                    return pdir
    return None


def _title_match_strength(query_title: str, candidate_title: str) -> int:
    """Return a 0..100 title match score between a Chrome UIA tab title and a candidate title."""
    q = _clean_tab_title(query_title).lower()
    c = _clean_tab_title(candidate_title).lower()
    if not q or not c:
        return 0
    if q == c:
        return 100

    short, long_ = (q, c) if len(q) <= len(c) else (c, q)
    if len(short) >= 3 and long_.startswith(short):
        if len(long_) == len(short) or not long_[len(short)].isalnum():
            return 85
        return 70

    q_segs = [s.strip() for s in re.split(r"\s*[-–—|·•:]\s*", q) if s.strip()]
    c_segs = [s.strip() for s in re.split(r"\s*[-–—|·•:]\s*", c) if s.strip()]
    if q in c_segs or c in q_segs:
        return 80

    if len(short) >= 4 and short in long_:
        return 55
    return 0


def _lookup_url_by_title(
    tab_title: str,
    history_entries: Sequence[Dict[str, Any]],
    bookmark_entries: Sequence[Dict[str, Any]],
    disallowed_keys: Set[str],
) -> Optional[str]:
    """
    Resolve a tab title against profile SQLite History, Bookmarks JSON,
    and built-in local SSG fallbacks, skipping URLs already claimed by
    a different tab title in the same window.
    """
    clean = _clean_tab_title(tab_title)
    if not clean:
        return None
    allow_newtab = clean.lower() in ("new tab", "chrome://newtab")

    best_score = 0
    best_url: Optional[str] = None

    for source_bonus, entries in ((1, history_entries), (0, bookmark_entries)):
        for entry in entries:
            url = normalize_url(str(entry.get("url") or ""))
            if not url:
                continue
            if not allow_newtab and url.lower().startswith(("chrome://newtab", "about:blank")):
                continue
            ckey = _canonical_url_key(url)
            if ckey and ckey in disallowed_keys:
                continue
            sc = _title_match_strength(clean, str(entry.get("title") or ""))
            if sc <= 0:
                continue
            weighted = sc * 10 + source_bonus
            if weighted > best_score:
                best_score = weighted
                best_url = url
                if sc == 100 and source_bonus == 1:
                    return best_url

    if best_url and best_score >= 550:
        return best_url

    builtin = match_builtin_ssg_url(clean)
    if builtin:
        bkey = _canonical_url_key(builtin)
        if not bkey or bkey not in disallowed_keys:
            return builtin
    return best_url


def _score_snss_match(
    win: Dict[str, Any],
    uia: Dict[str, Any],
    guessed_profile: Optional[str],
    snss_win: Dict[str, Any],
) -> float:
    """
    Score how strongly a window-scoped SNSS record matches a live Chrome HWND.
    Requires genuine tab/URL/title/geometry overlap so windows in the same
    profile never bleed tabs into each other.
    """
    snss_tabs = snss_win.get("tabs") or []
    snss_keys = [_canonical_url_key(t.get("url", "")) for t in snss_tabs]
    snss_titles = [str(t.get("title") or "") for t in snss_tabs]

    content_score = 0.0
    active_key = _canonical_url_key(uia.get("active_url", ""))
    active_matched = False
    if active_key:
        for sk in snss_keys:
            if sk and (sk == active_key or (len(active_key) > 10 and active_key in sk)):
                content_score += 45.0
                active_matched = True
                break

    uia_titles = list(uia.get("tab_titles") or [])
    matched_titles = 0
    if uia_titles and snss_titles:
        matched_titles = sum(
            1 for ut in uia_titles
            if any(_title_match_strength(ut, st) >= 55 for st in snss_titles)
        )
        if matched_titles == 0 and not active_matched:
            # Distinct tab strips in the same profile must never cross-match
            return 0.0
        content_score += 45.0 * (matched_titles / max(len(uia_titles), len(snss_titles)))
        if len(uia_titles) == len(snss_titles) and matched_titles == len(uia_titles):
            content_score += 12.0

    win_title = _strip_chrome_window_suffix(win.get("title", ""))
    if win_title and any(_title_match_strength(win_title, st) >= 55 for st in snss_titles):
        content_score += 20.0

    sb = snss_win.get("bounds")
    if sb:
        b = win["bounds"]
        dist = abs(sb[0] - b["x"]) + abs(sb[1] - b["y"]) + abs(sb[2] - b["w"]) + abs(sb[3] - b["h"])
        if dist < 80:
            content_score += 25.0
        elif dist < 300:
            content_score += 10.0

    if content_score <= 0.0:
        return 0.0

    score = content_score
    if guessed_profile and snss_win.get("profile_dir") == guessed_profile:
        score += 30.0
    return score


def _resolve_selected_tab_index(
    win_title: str,
    uia: Dict[str, Any],
    uia_titles: Sequence[str],
) -> Optional[int]:
    sel = uia.get("selected_tab_index")
    if isinstance(sel, int) and 0 <= sel < len(uia_titles):
        return sel
    stripped = _strip_chrome_window_suffix(win_title)
    if stripped and uia_titles:
        best_i: Optional[int] = None
        best_sc = 0
        for idx, t in enumerate(uia_titles):
            sc = _title_match_strength(stripped, t)
            if sc > best_sc:
                best_sc = sc
                best_i = idx
        if best_sc >= 55:
            return best_i
    return None


def resolve_window_tab_urls(
    win: Dict[str, Any],
    uia: Dict[str, Any],
    snss_win: Optional[Dict[str, Any]],
    history_entries: Sequence[Dict[str, Any]],
    bookmark_entries: Sequence[Dict[str, Any]],
) -> List[str]:
    """
    Resolve ordered tab URLs for a single Chrome window using:
    1. Live per-HWND UIA tab strip order + active address bar/document URL,
    2. Window-scoped SNSS tab records for THIS window_id only,
    3. Profile SQLite History & Bookmarks JSON matched by exact/prefix title,
    4. Built-in local SSG title fallbacks.
    Never duplicates a URL in the same window unless that window's live tab
    strip genuinely has two tabs with that URL.
    """
    active_url = normalize_url(uia.get("active_url", ""))
    active_key = _canonical_url_key(active_url)
    snss_tabs = list((snss_win or {}).get("tabs") or [])
    uia_titles = [str(t).strip() for t in (uia.get("tab_titles") or []) if str(t).strip()]

    if uia_titles:
        selected_idx = _resolve_selected_tab_index(win.get("title", ""), uia, uia_titles)
        used_snss_idx: Set[int] = set()
        resolved_urls: List[str] = []
        key_to_title: Dict[str, str] = {}

        for idx, raw_title in enumerate(uia_titles):
            clean_key = _clean_tab_title(raw_title).lower()
            disallowed = {k for k, tk in key_to_title.items() if tk != clean_key}
            chosen: Optional[str] = None

            if idx == selected_idx and active_url and not active_url.lower().startswith(("chrome://newtab", "about:blank")):
                if active_key and active_key not in disallowed:
                    chosen = active_url
                    for si, st in enumerate(snss_tabs):
                        if si in used_snss_idx:
                            continue
                        s_url = normalize_url(st.get("url", ""))
                        if s_url and _canonical_url_key(s_url) == active_key:
                            chosen = s_url
                            used_snss_idx.add(si)
                            break
                    else:
                        for pool in (history_entries, bookmark_entries):
                            match_fmt = next(
                                (
                                    normalize_url(str(e.get("url") or ""))
                                    for e in pool
                                    if _canonical_url_key(str(e.get("url") or "")) == active_key
                                ),
                                None,
                            )
                            if match_fmt:
                                chosen = match_fmt
                                break

            if chosen is None and snss_tabs:
                best_si: Optional[int] = None
                best_sc = 0
                for si, st in enumerate(snss_tabs):
                    if si in used_snss_idx:
                        continue
                    s_url = normalize_url(st.get("url", ""))
                    if not s_url:
                        continue
                    s_key = _canonical_url_key(s_url)
                    if s_key and s_key in disallowed:
                        continue
                    sc = _title_match_strength(raw_title, str(st.get("title") or ""))
                    if sc > best_sc:
                        best_sc = sc
                        best_si = si
                if best_si is not None and best_sc >= 55:
                    used_snss_idx.add(best_si)
                    chosen = normalize_url(snss_tabs[best_si].get("url", ""))
                elif (
                    len(snss_tabs) == len(uia_titles)
                    and idx not in used_snss_idx
                    and not _clean_tab_title(str(snss_tabs[idx].get("title") or ""))
                ):
                    s_url = normalize_url(snss_tabs[idx].get("url", ""))
                    s_key = _canonical_url_key(s_url)
                    if s_url and (not s_key or s_key not in disallowed):
                        used_snss_idx.add(idx)
                        chosen = s_url

            if chosen is None:
                chosen = _lookup_url_by_title(raw_title, history_entries, bookmark_entries, disallowed)

            if chosen:
                resolved_urls.append(chosen)
                ck = _canonical_url_key(chosen)
                if ck and ck not in key_to_title:
                    key_to_title[ck] = clean_key

        if resolved_urls:
            return filter_chrome_urls(resolved_urls)

    if snss_tabs:
        urls = [normalize_url(t.get("url", "")) for t in snss_tabs if normalize_url(t.get("url", ""))]
        if active_url and active_key and active_key not in {_canonical_url_key(u) for u in urls}:
            if not urls or len(urls) == 1:
                urls = [active_url]
        return filter_chrome_urls(urls)

    if active_url:
        return filter_chrome_urls([active_url])

    win_title = _strip_chrome_window_suffix(win.get("title", ""))
    fallback = _lookup_url_by_title(win_title, history_entries, bookmark_entries, set())
    if fallback:
        return filter_chrome_urls([fallback])
    return ["chrome://newtab/"]


def resolve_chromium_windows(
    browser_wins: List[Dict[str, Any]],
    browser_id: str = "chrome",
    *,
    profiles: Optional[Dict[str, Dict[str, Any]]] = None,
    cmdline_map: Optional[Dict[int, str]] = None,
    uia_map: Optional[Dict[int, Dict[str, Any]]] = None,
    snss_pool: Optional[List[Dict[str, Any]]] = None,
    history_by_profile: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    bookmarks_by_profile: Optional[Dict[str, List[Dict[str, Any]]]] = None,
) -> List[Dict[str, Any]]:
    """Resolve profile_dir, app_mode, and ordered tab URLs for captured Chromium windows."""
    if not browser_wins:
        return []

    spec = CHROMIUM_BROWSERS.get((browser_id or "chrome").lower(), CHROMIUM_BROWSERS["chrome"])
    proc_name = spec["process_name"]
    newtab_url = spec["newtab_url"]
    user_data_dir = get_chromium_user_data_dir(browser_id)

    profiles = profiles if profiles is not None else load_chromium_profiles(browser_id, user_data_dir)
    cmdline_map = cmdline_map if cmdline_map is not None else query_browser_cmdline_profiles([proc_name])
    uia_map = uia_map if uia_map is not None else inspect_chrome_windows_uia([w["hwnd"] for w in browser_wins])
    snss_pool = snss_pool if snss_pool is not None else load_all_profile_snss_windows(profiles, user_data_dir, browser_id)

    guessed_profiles = [
        _guess_profile_from_hints(
            w.get("title", ""),
            int(w.get("pid", 0)),
            cmdline_map,
            uia_map.get(w["hwnd"], {}).get("profile_hints", []),
            profiles,
        )
        for w in browser_wins
    ]

    pairs: List[Tuple[float, int, int]] = []
    for wi, win in enumerate(browser_wins):
        uia = uia_map.get(win["hwnd"], {})
        for si, snss_win in enumerate(snss_pool):
            sc = _score_snss_match(win, uia, guessed_profiles[wi], snss_win)
            if sc > 0.0:
                pairs.append((sc, wi, si))
    pairs.sort(key=lambda item: item[0], reverse=True)

    assigned_snss: Dict[int, Dict[str, Any]] = {}
    used_snss: Set[int] = set()
    for sc, wi, si in pairs:
        if wi in assigned_snss or si in used_snss:
            continue
        if sc >= 15.0:
            assigned_snss[wi] = snss_pool[si]
            used_snss.add(si)

    default_profile = next(
        (p for p, m in profiles.items() if m.get("last_active")),
        "Default" if "Default" in profiles else next(iter(profiles.keys())),
    )

    hist_cache: Dict[str, List[Dict[str, Any]]] = dict(history_by_profile or {})
    bm_cache: Dict[str, List[Dict[str, Any]]] = dict(bookmarks_by_profile or {})

    resolved: List[Dict[str, Any]] = []
    for wi, win in enumerate(browser_wins):
        uia = uia_map.get(win["hwnd"], {})
        snss_win = assigned_snss.get(wi)
        profile_dir = (
            guessed_profiles[wi]
            or (snss_win.get("profile_dir") if snss_win else None)
            or default_profile
        )

        if profile_dir not in hist_cache:
            hist_cache[profile_dir] = (
                [] if history_by_profile is not None else load_profile_history_index(profile_dir, user_data_dir, browser_id=browser_id)
            )
        if profile_dir not in bm_cache:
            bm_cache[profile_dir] = (
                [] if bookmarks_by_profile is not None else load_profile_bookmarks_index(profile_dir, user_data_dir, browser_id=browser_id)
            )

        raw_urls = resolve_window_tab_urls(
            win,
            uia,
            snss_win,
            hist_cache[profile_dir],
            bm_cache[profile_dir],
        )
        final_urls = filter_browser_urls(raw_urls, default_newtab=newtab_url)

        is_mc = is_mission_control_window(win.get("title", ""), final_urls)
        if is_mc:
            final_urls = [MISSION_CONTROL_URL]

        entry: Dict[str, Any] = {
            "type": "chrome" if browser_id == "chrome" else "chromium",
            "profile_dir": profile_dir,
            "urls": final_urls,
            "app_mode": bool(is_mc),
            "is_mission_control": bool(is_mc),
            "bounds": win["bounds"],
            "is_maximized": bool(win["is_maximized"]),
        }
        if browser_id != "chrome":
            entry["browser"] = browser_id
        resolved.append(entry)
    return resolved


def resolve_chrome_windows(
    chrome_wins: List[Dict[str, Any]],
    *,
    profiles: Optional[Dict[str, Dict[str, Any]]] = None,
    cmdline_map: Optional[Dict[int, str]] = None,
    uia_map: Optional[Dict[int, Dict[str, Any]]] = None,
    snss_pool: Optional[List[Dict[str, Any]]] = None,
    history_by_profile: Optional[Dict[str, List[Dict[str, Any]]]] = None,
    bookmarks_by_profile: Optional[Dict[str, List[Dict[str, Any]]]] = None,
) -> List[Dict[str, Any]]:
    return resolve_chromium_windows(
        chrome_wins,
        "chrome",
        profiles=profiles,
        cmdline_map=cmdline_map,
        uia_map=uia_map,
        snss_pool=snss_pool,
        history_by_profile=history_by_profile,
        bookmarks_by_profile=bookmarks_by_profile,
    )



# ---------------------------------------------------------------------------
# Firefox-Family Adapter (Firefox, LibreWolf, Waterfox) & Generic Fallback
# ---------------------------------------------------------------------------

def get_firefox_profiles_root(browser_id: str = "firefox") -> str:
    spec = FIREFOX_BROWSERS.get((browser_id or "firefox").lower(), FIREFOX_BROWSERS["firefox"])
    return _resolve_env_path(spec["profiles_root_parts"])


def load_firefox_profiles(
    browser_id: str = "firefox",
    profiles_root: Optional[str] = None,
) -> Dict[str, Dict[str, Any]]:
    """Parse profiles.ini for Firefox, LibreWolf, or Waterfox."""
    root = profiles_root or get_firefox_profiles_root(browser_id)
    ini_path = os.path.join(root, "profiles.ini")
    if not os.path.isfile(ini_path):
        return {}

    cp = configparser.ConfigParser(interpolation=None)
    try:
        cp.read(ini_path, encoding="utf-8")
    except Exception:
        return {}

    default_rel_paths: Set[str] = set()
    for section in cp.sections():
        if section.lower().startswith("install"):
            dval = (cp.get(section, "Default", fallback="") or "").strip()
            if dval:
                default_rel_paths.add(os.path.normcase(os.path.normpath(dval)))

    profiles: Dict[str, Dict[str, Any]] = {}
    for section in cp.sections():
        if not section.lower().startswith("profile"):
            continue
        name = (cp.get(section, "Name", fallback="") or "").strip()
        raw_path = (cp.get(section, "Path", fallback="") or "").strip()
        if not name or not raw_path:
            continue
        is_rel = cp.get(section, "IsRelative", fallback="1").strip() == "1"
        full_path = os.path.normpath(os.path.join(root, raw_path) if is_rel else raw_path)
        is_default = (
            cp.get(section, "Default", fallback="0").strip() == "1"
            or os.path.normcase(os.path.normpath(raw_path)) in default_rel_paths
        )
        profiles[name] = {
            "name": name,
            "path": full_path,
            "is_default": is_default,
        }
    return profiles


def decompress_mozlz4(data: bytes) -> Optional[bytes]:
    """
    Pure-Python decoder for Mozilla jsonlz4 (magic b'mozLz40\\x00' + uint32 LE
    uncompressed size + raw LZ4 block payload). Zero external dependencies.
    """
    if len(data) < 12 or data[:8] != b"mozLz40\x00":
        return None
    expected_size = struct.unpack_from("<I", data, 8)[0]
    if expected_size > 64 * 1024 * 1024:
        return None
    src = data[12:]
    src_len = len(src)
    pos = 0
    out = bytearray()

    while pos < src_len:
        token = src[pos]
        pos += 1
        lit_len = token >> 4
        if lit_len == 15:
            while pos < src_len:
                ext = src[pos]
                pos += 1
                lit_len += ext
                if ext != 255:
                    break
        if pos + lit_len > src_len:
            return None
        out.extend(src[pos : pos + lit_len])
        pos += lit_len

        if pos >= src_len:
            break
        if pos + 2 > src_len:
            return None
        offset = src[pos] | (src[pos + 1] << 8)
        pos += 2
        if offset == 0 or offset > len(out):
            return None

        match_len = (token & 0x0F) + 4
        if (token & 0x0F) == 15:
            while pos < src_len:
                ext = src[pos]
                pos += 1
                match_len += ext
                if ext != 255:
                    break
        for _ in range(match_len):
            out.append(out[-offset])
            if len(out) > expected_size + 1024:
                return None

    return bytes(out)


def load_firefox_session_windows(profile_path: str) -> List[Dict[str, Any]]:
    """Best-effort read of Firefox sessionstore recovery/current files."""
    if not profile_path or not os.path.isdir(profile_path):
        return []
    candidates = [
        os.path.join(profile_path, "sessionstore-backups", "recovery.jsonlz4"),
        os.path.join(profile_path, "sessionstore-backups", "recovery.baklz4"),
        os.path.join(profile_path, "sessionstore.jsonlz4"),
        os.path.join(profile_path, "sessionstore.json"),
    ]
    for path in candidates:
        if not os.path.isfile(path):
            continue
        raw = _read_file_shared(path)
        if not raw:
            continue
        if path.lower().endswith("lz4"):
            decoded = decompress_mozlz4(raw)
            if not decoded:
                continue
        else:
            decoded = raw
        try:
            payload = json.loads(decoded.decode("utf-8", errors="replace"))
        except Exception:
            continue
        wins: List[Dict[str, Any]] = []
        for w in payload.get("windows") or []:
            if not isinstance(w, dict):
                continue
            tabs: List[Dict[str, str]] = []
            for tab in w.get("tabs") or []:
                if not isinstance(tab, dict):
                    continue
                entries = tab.get("entries") or []
                if not entries:
                    continue
                idx = max(0, min(int(tab.get("index") or len(entries)) - 1, len(entries) - 1))
                ent = entries[idx] if isinstance(entries[idx], dict) else {}
                url = normalize_url(str(ent.get("url") or ""))
                title = str(ent.get("title") or "").strip()
                if url and is_safe_launch_url(url):
                    tabs.append({"url": url, "title": title})
            if tabs:
                wins.append({"tabs": tabs})
        if wins:
            return wins
    return []


def resolve_firefox_windows(
    ff_wins: List[Dict[str, Any]],
    browser_id: str = "firefox",
    *,
    profiles: Optional[Dict[str, Dict[str, Any]]] = None,
    cmdline_map: Optional[Dict[int, str]] = None,
    uia_map: Optional[Dict[int, Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Resolve profile_name, bounds, and best-effort tab URLs for Firefox-family windows."""
    if not ff_wins:
        return []
    spec = FIREFOX_BROWSERS.get((browser_id or "firefox").lower(), FIREFOX_BROWSERS["firefox"])
    newtab_url = spec["newtab_url"]
    profiles = profiles if profiles is not None else load_firefox_profiles(browser_id)
    cmdline_map = cmdline_map if cmdline_map is not None else query_browser_cmdline_profiles([spec["process_name"]])
    uia_map = uia_map if uia_map is not None else inspect_chrome_windows_uia([w["hwnd"] for w in ff_wins])

    default_profile = next(
        (name for name, meta in profiles.items() if meta.get("is_default")),
        next(iter(profiles.keys()), ""),
    )

    session_cache: Dict[str, List[Dict[str, Any]]] = {}
    used_sessions: Set[Tuple[str, int]] = set()
    resolved: List[Dict[str, Any]] = []

    for win in ff_wins:
        pid = int(win.get("pid", 0))
        prof_name = ""
        hint = cmdline_map.get(pid, "")
        if hint:
            if hint in profiles:
                prof_name = hint
            else:
                hint_norm = os.path.normcase(os.path.normpath(hint))
                for pname, meta in profiles.items():
                    if os.path.normcase(os.path.normpath(meta.get("path", ""))) == hint_norm:
                        prof_name = pname
                        break
        if not prof_name:
            prof_name = default_profile

        prof_path = profiles.get(prof_name, {}).get("path", "")
        if prof_name not in session_cache and prof_path:
            session_cache[prof_name] = load_firefox_session_windows(prof_path)

        uia = uia_map.get(win["hwnd"], {})
        active_url = normalize_url(uia.get("active_url", ""))
        uia_titles = [str(t).strip() for t in (uia.get("tab_titles") or []) if str(t).strip()]
        win_title = _strip_browser_window_suffix(win.get("title", ""), browser_id)

        best_idx: Optional[int] = None
        best_score = 0
        for idx, sw in enumerate(session_cache.get(prof_name, [])):
            if (prof_name, idx) in used_sessions:
                continue
            tabs = sw.get("tabs") or []
            sc = 0
            if active_url and any(_canonical_url_key(t["url"]) == _canonical_url_key(active_url) for t in tabs):
                sc += 50
            if uia_titles:
                sc += sum(
                    10 for ut in uia_titles
                    if any(_title_match_strength(ut, t.get("title", "")) >= 55 for t in tabs)
                )
            elif win_title and any(_title_match_strength(win_title, t.get("title", "")) >= 55 for t in tabs):
                sc += 20
            if sc > best_score:
                best_score = sc
                best_idx = idx

        urls: List[str] = []
        if best_idx is not None:
            used_sessions.add((prof_name, best_idx))
            urls = [t["url"] for t in session_cache[prof_name][best_idx].get("tabs", []) if t.get("url")]
        elif active_url:
            urls = [active_url]

        final_urls = filter_browser_urls(urls, default_newtab=newtab_url)
        entry: Dict[str, Any] = {
            "type": "firefox",
            "browser": browser_id,
            "urls": final_urls,
            "bounds": win["bounds"],
            "is_maximized": bool(win["is_maximized"]),
        }
        if prof_name:
            entry["profile_name"] = prof_name
        resolved.append(entry)
    return resolved


def resolve_generic_windows(
    generic_wins: List[Dict[str, Any]],
    *,
    uia_map: Optional[Dict[int, Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Capture bounds plus best-effort UIA active URL for generic browsers/windows."""
    if not generic_wins:
        return []
    uia_map = uia_map if uia_map is not None else inspect_chrome_windows_uia([w["hwnd"] for w in generic_wins])
    resolved: List[Dict[str, Any]] = []
    for win in generic_wins:
        uia = uia_map.get(win["hwnd"], {})
        active_url = normalize_url(uia.get("active_url", ""))
        urls = [active_url] if active_url and is_safe_launch_url(active_url) else []
        resolved.append(
            {
                "type": "generic",
                "process_name": str(win.get("process_name") or "").strip(),
                "class_name": str(win.get("class_name") or "").strip(),
                "urls": urls,
                "bounds": win["bounds"],
                "is_maximized": bool(win["is_maximized"]),
            }
        )
    return resolved


# ---------------------------------------------------------------------------
# File Explorer Tab Capture (Shell.Application)
# ---------------------------------------------------------------------------

def file_url_to_windows_path(location_url: str) -> str:
    """Convert a Shell.Application file:/// URL into a normalized Windows path."""
    raw = (location_url or "").strip()
    if not raw:
        return ""
    if not raw.lower().startswith("file:"):
        return raw

    parsed = urllib.parse.urlparse(raw)
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        unc_path = urllib.parse.unquote(parsed.path).replace("/", "\\")
        return f"\\\\{parsed.netloc}{unc_path}"

    path = urllib.request.url2pathname(parsed.path)
    if len(path) >= 2 and path[1] == ":":
        path = path[0].upper() + path[1:]
    if len(path) > 3:
        path = path.rstrip("\\/")
    elif len(path) == 2 and path[1] == ":":
        path = path + "\\"
    return path


def _query_explorer_shell_win32com() -> Optional[Dict[int, List[str]]]:
    try:
        import win32com.client  # type: ignore

        shell = win32com.client.Dispatch("Shell.Application")
        by_hwnd: Dict[int, List[str]] = {}
        for item in shell.Windows():
            try:
                hwnd = int(item.HWND)
                loc_url = str(item.LocationURL or "").strip()
                folder = file_url_to_windows_path(loc_url)
                if not folder:
                    try:
                        folder = str(item.Document.Folder.Self.Path or "").strip()
                    except Exception:
                        folder = ""
                if folder:
                    by_hwnd.setdefault(hwnd, []).append(folder)
            except Exception:
                continue
        return by_hwnd
    except Exception:
        return None


def _query_explorer_shell_powershell() -> Dict[int, List[str]]:
    ps_script = (
        "$shell = New-Object -ComObject Shell.Application;"
        "$rows = @();"
        "foreach ($w in $shell.Windows()) {"
        "  try {"
        "    $p = '';"
        "    try { $p = [string]$w.Document.Folder.Self.Path } catch {}"
        "    $rows += [PSCustomObject]@{hwnd=[int64]$w.HWND; url=[string]$w.LocationURL; path=$p}"
        "  } catch {}"
        "}"
        "$rows | ConvertTo-Json -Compress"
    )
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
            capture_output=True,
            text=True,
            creationflags=CREATE_NO_WINDOW,
            timeout=8,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return {}
        parsed = json.loads(proc.stdout)
        rows = parsed if isinstance(parsed, list) else [parsed]
    except Exception:
        return {}

    by_hwnd: Dict[int, List[str]] = {}
    for row in rows:
        if not isinstance(row, dict) or not row.get("hwnd"):
            continue
        hwnd = int(row["hwnd"])
        folder = file_url_to_windows_path(str(row.get("url") or ""))
        if not folder:
            folder = str(row.get("path") or "").strip()
        if folder:
            by_hwnd.setdefault(hwnd, []).append(folder)
    return by_hwnd


def query_explorer_tabs_by_hwnd() -> Dict[int, List[str]]:
    """Return {hwnd: [folder_path_1, folder_path_2, ...]} for all open Explorer tabs."""
    res = _query_explorer_shell_win32com()
    if res is not None:
        return res
    return _query_explorer_shell_powershell()


def resolve_explorer_windows(explorer_wins: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Match each captured CabinetWClass Explorer HWND to its ordered open folder tabs."""
    if not explorer_wins:
        return []
    tabs_by_hwnd = query_explorer_tabs_by_hwnd()
    resolved: List[Dict[str, Any]] = []
    for win in explorer_wins:
        folders = tabs_by_hwnd.get(win["hwnd"], [])
        if not folders:
            # Fallback to Shell MyComputer if Explorer tab was Home/This PC without LocationURL
            folders = ["shell:MyComputerFolder"]
        resolved.append(
            {
                "type": "explorer",
                "folders": folders,
                "bounds": win["bounds"],
                "is_maximized": bool(win["is_maximized"]),
            }
        )
    return resolved


# ---------------------------------------------------------------------------
# Atomic Layout Persistence & Multi-Layout Registry
# ---------------------------------------------------------------------------

def sanitize_layout_name(name: str) -> str:
    """
    Strictly validate a named layout identifier (alphanumeric, '-', '_' only)
    to prevent path traversal.
    """
    cleaned = (name or "").strip()
    if not cleaned or not LAYOUT_NAME_RE.fullmatch(cleaned):
        raise ValueError(
            f"Invalid layout name {name!r}. Use only letters, digits, hyphens (-), or underscores (_)."
        )
    return cleaned


def normalize_layout_name_input(raw_name: str) -> str:
    """
    Normalize interactive layout name input: trim edges, collapse internal
    whitespace runs to hyphens ('-'), and validate strictly against
    LAYOUT_NAME_RE to prevent path traversal.
    """
    cleaned = re.sub(r"\s+", "-", (raw_name or "").strip())
    return sanitize_layout_name(cleaned)


def resolve_layout_path(
    layout_name: Optional[str] = None,
    *,
    default_layout_path: str = DEFAULT_LAYOUT_PATH,
    layouts_dir: str = LAYOUTS_DIR,
) -> Tuple[str, str]:
    """
    Resolve a layout name to (canonical_name, absolute_json_path).
    - None / '' / 'default' -> ('default', workspace_layout.json)
    - '<name>' -> ('<name>', layouts/<name>.json), clamped inside layouts_dir.
    """
    if layout_name is None or not str(layout_name).strip():
        return DEFAULT_LAYOUT_NAME, default_layout_path
    cleaned = sanitize_layout_name(str(layout_name))
    if cleaned.lower() == DEFAULT_LAYOUT_NAME:
        return DEFAULT_LAYOUT_NAME, default_layout_path

    root = os.path.realpath(layouts_dir)
    target = os.path.realpath(os.path.join(root, f"{cleaned}.json"))
    try:
        if os.path.commonpath([root, target]) != root:
            raise ValueError(f"Layout path escaped layouts directory: {layout_name!r}")
    except ValueError as exc:
        raise ValueError(f"Invalid layout name {layout_name!r}") from exc
    return cleaned, target


def list_additional_layout_names(layouts_dir: str = LAYOUTS_DIR) -> List[str]:
    """Return sorted stems of valid additional named layout JSON files inside layouts_dir."""
    names: List[str] = []
    if not os.path.isdir(layouts_dir):
        return names
    for entry in os.listdir(layouts_dir):
        if not entry.lower().endswith(".json"):
            continue
        stem = entry[:-5]
        if not LAYOUT_NAME_RE.fullmatch(stem) or stem.lower() == DEFAULT_LAYOUT_NAME:
            continue
        full = os.path.join(layouts_dir, entry)
        if os.path.isfile(full):
            names.append(stem)
    names.sort(key=lambda s: s.lower())
    return names


def validate_new_layout_name(
    raw_name: str,
    *,
    layouts_dir: str = LAYOUTS_DIR,
    max_additional: int = MAX_ADDITIONAL_LAYOUTS,
) -> Tuple[Optional[str], Optional[str], bool]:
    """
    Validate a candidate name for Capture Additional Layout.
    Returns (canonical_name, error_message, is_overwrite).
    Enforces max_additional named layouts while allowing overwrite of an
    existing named layout even when the cap is reached.
    """
    try:
        normalized = normalize_layout_name_input(raw_name)
    except ValueError:
        return (
            None,
            "Use only letters, numbers, spaces, hyphens (-), or underscores (_).",
            False,
        )

    if normalized.lower() == DEFAULT_LAYOUT_NAME:
        return (
            None,
            "Reserved name. Use 'Capture Default Layout' to update default.",
            False,
        )

    try:
        resolve_layout_path(normalized, layouts_dir=layouts_dir)
    except ValueError:
        return (
            None,
            "Invalid layout name. Path characters are not allowed.",
            False,
        )

    existing = list_additional_layout_names(layouts_dir=layouts_dir)
    existing_by_lower = {name.lower(): name for name in existing}
    if normalized.lower() in existing_by_lower:
        return existing_by_lower[normalized.lower()], None, True

    if len(existing) >= max_additional:
        return (
            None,
            (
                f"Maximum of {max_additional} additional layouts reached. "
                "Enter an existing name to overwrite it, or delete one above."
            ),
            False,
        )

    return normalized, None, False


def delete_additional_layout(
    layout_name: str,
    *,
    layouts_dir: str = LAYOUTS_DIR,
    prefs_path: Optional[str] = PREFS_PATH,
    refresh_jumplist: bool = True,
    launcher_exe: Optional[str] = None,
) -> Tuple[bool, Optional[str]]:
    """
    Safely delete a named additional layout JSON file under layouts_dir.
    Strictly validates the layout name with LAYOUT_NAME_RE and clamps the
    resolved path inside layouts_dir (realpath + commonpath check). Refuses
    deleting the 'default' layout. Clears active_layout in prefs when it
    matched the deleted layout and refreshes the Jump List.
    """
    raw = (layout_name or "").strip()
    if not raw:
        return False, "No layout selected."
    try:
        cleaned = sanitize_layout_name(raw)
    except ValueError:
        return False, "Invalid layout name. Path characters are not allowed."

    if cleaned.lower() == DEFAULT_LAYOUT_NAME:
        return False, "The default layout cannot be deleted from Manage Layouts."

    existing_by_lower = {
        name.lower(): name for name in list_additional_layout_names(layouts_dir=layouts_dir)
    }
    canonical = existing_by_lower.get(cleaned.lower(), cleaned)

    root = os.path.realpath(layouts_dir)
    target = os.path.realpath(os.path.join(root, f"{canonical}.json"))
    try:
        if os.path.commonpath([root, target]) != root or target == root or os.path.dirname(target) != root:
            return False, "Invalid layout name. Path traversal is not allowed."
    except ValueError:
        return False, "Invalid layout name. Path traversal is not allowed."

    if not os.path.isfile(target):
        return False, f"Layout '{canonical}' was not found."

    try:
        os.remove(target)
    except OSError as exc:
        return False, f"Could not delete '{canonical}': {exc}"

    if prefs_path:
        active = get_active_layout(prefs_path=prefs_path)
        if active and active.lower() == canonical.lower():
            clear_active_layout(prefs_path=prefs_path)

    if refresh_jumplist:
        refresh_jump_list(launcher_exe=launcher_exe)

    return True, None


def list_saved_layouts(
    *,
    default_layout_path: str = DEFAULT_LAYOUT_PATH,
    layouts_dir: str = LAYOUTS_DIR,
) -> List[Dict[str, Any]]:
    """Return metadata for 'default' (if present) and all valid layouts/*.json files."""
    items: List[Dict[str, Any]] = []
    if os.path.isfile(default_layout_path):
        data = load_layout(default_layout_path)
        items.append(
            {
                "name": DEFAULT_LAYOUT_NAME,
                "path": default_layout_path,
                "windows": len(data.get("windows") or []) if data else 0,
                "captured_at": str(data.get("captured_at") or "") if data else "",
            }
        )
    for stem in list_additional_layout_names(layouts_dir=layouts_dir):
        full = os.path.join(layouts_dir, f"{stem}.json")
        data = load_layout(full)
        items.append(
            {
                "name": stem,
                "path": full,
                "windows": len(data.get("windows") or []) if data else 0,
                "captured_at": str(data.get("captured_at") or "") if data else "",
            }
        )
    return items


def save_layout_atomic(layout: Dict[str, Any], path: str = DEFAULT_LAYOUT_PATH) -> None:
    """Write layout JSON atomically via temp file + fsync + os.replace."""
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = path + ".tmp"
    payload = json.dumps(layout, indent=2, ensure_ascii=False)
    with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)


def load_layout(path: str = DEFAULT_LAYOUT_PATH) -> Optional[Dict[str, Any]]:
    """Load a layout JSON file; return None if missing or invalid."""
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("windows"), list):
            return data
    except Exception:
        return None
    return None



# ---------------------------------------------------------------------------
# Selective Close, Exact Placement & App Launchers
# ---------------------------------------------------------------------------

def filter_windows_for_selective_close(
    windows: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """
    Pure filter returning ONLY managed browser (Chromium / Firefox-family /
    known generic browsers) and File Explorer (CabinetWClass) windows eligible
    for selective WM_CLOSE. Never matches unrelated applications.
    """
    return [
        w for w in windows
        if classify_workspace_window(w.get("process_name", ""), w.get("class_name", ""))
        is not None
    ]


def close_managed_workspace_windows(timeout_s: float = 2.5) -> int:
    """
    Send WM_CLOSE only to top-level Chrome and File Explorer (CabinetWClass)
    windows and wait up to timeout_s for them to close.
    Never kills explorer.exe or touches any unrelated applications.
    """
    user32, _, _ = _ensure_win32()
    managed = filter_windows_for_selective_close(
        enumerate_managed_windows(include_minimized=True)
    )
    hwnds = [int(w["hwnd"]) for w in managed]
    if not hwnds:
        return 0

    for hwnd in hwnds:
        try:
            user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        except Exception:
            pass

    deadline = time.monotonic() + max(0.2, timeout_s)
    while time.monotonic() < deadline:
        remaining = [
            h for h in hwnds
            if user32.IsWindow(h) and user32.IsWindowVisible(h)
        ]
        if not remaining:
            break
        time.sleep(0.05)

    return len(hwnds)


def _normalize_folder_key(path: str) -> str:
    """Normalize a Windows folder or shell path for case-insensitive matching."""
    raw = (path or "").strip()
    if not raw:
        return ""
    if raw.lower().startswith("shell:"):
        return raw.lower()
    if raw.lower().startswith("file:"):
        raw = file_url_to_windows_path(raw)
    norm = os.path.normpath(raw)
    if len(norm) == 2 and norm[1] == ":":
        norm = norm + "\\"
    if len(norm) > 3:
        norm = norm.rstrip("\\/")
    return norm.lower()


def _bounds_match_layout_entry(
    win_bounds: Dict[str, Any],
    is_maximized: bool,
    entry: Dict[str, Any],
    tolerance_px: int = 48,
) -> bool:
    """Check whether a live window's visible rect matches a saved layout entry."""
    eb = entry.get("bounds")
    if not isinstance(eb, dict) or not isinstance(win_bounds, dict):
        return False
    if bool(is_maximized) != bool(entry.get("is_maximized", False)):
        return False
    try:
        dx = abs(int(win_bounds.get("x", 0)) - int(eb.get("x", 0)))
        dy = abs(int(win_bounds.get("y", 0)) - int(eb.get("y", 0)))
        dw = abs(int(win_bounds.get("w", 0)) - int(eb.get("w", 0)))
        dh = abs(int(win_bounds.get("h", 0)) - int(eb.get("h", 0)))
    except Exception:
        return False
    return dx <= tolerance_px and dy <= tolerance_px and dw <= tolerance_px and dh <= tolerance_px


def match_windows_to_layout(
    live_windows: Sequence[Dict[str, Any]],
    layout: Optional[Dict[str, Any]],
    *,
    explorer_tabs_by_hwnd: Optional[Dict[int, List[str]]] = None,
    chrome_resolved_by_hwnd: Optional[Dict[int, Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """
    Match live top-level managed windows (Chrome / File Explorer) against the
    active workspace_layout.json entries.
    - If layout is None (no layout file saved yet), falls back to all managed
      Chrome and File Explorer windows.
    - Never returns unrelated applications or Explorer desktop shell windows.
    """
    candidates = filter_windows_for_selective_close(live_windows)
    if layout is None:
        return candidates

    entries = [e for e in (layout.get("windows") or []) if isinstance(e, dict)]
    if not entries:
        return []

    def _entry_is_chromium_family(e: Dict[str, Any]) -> bool:
        t = str(e.get("type") or "").lower()
        return t in ("chrome", "chromium") or t in CHROMIUM_BROWSERS

    chrome_entries = [e for e in entries if _entry_is_chromium_family(e)]
    firefox_entries = [
        e for e in entries
        if str(e.get("type") or "").lower() == "firefox" or str(e.get("type") or "").lower() in FIREFOX_BROWSERS
    ]
    generic_entries = [e for e in entries if str(e.get("type") or "").lower() == "generic"]
    explorer_entries = [e for e in entries if e.get("type") == "explorer"]

    managed_profiles: Set[str] = {
        str(e.get("profile_dir") or "").strip().lower()
        for e in chrome_entries
        if str(e.get("profile_dir") or "").strip()
    }
    managed_url_keys: Set[str] = set()
    for e in chrome_entries:
        for u in e.get("urls") or []:
            ck = _canonical_url_key(str(u or ""))
            if ck and not ck.startswith(("chrome://newtab", "about:blank")):
                managed_url_keys.add(ck)
    layout_has_mc = any(
        bool(e.get("is_mission_control"))
        or any(is_mission_control_url(str(u or "")) for u in (e.get("urls") or []))
        for e in chrome_entries
    )

    managed_folders: Set[str] = set()
    for e in explorer_entries:
        for f in e.get("folders") or []:
            fk = _normalize_folder_key(str(f or ""))
            if fk:
                managed_folders.add(fk)

    tabs_map = explorer_tabs_by_hwnd or {}
    chrome_map = chrome_resolved_by_hwnd or {}

    matched: List[Dict[str, Any]] = []
    for win in candidates:
        hwnd = int(win["hwnd"])
        wtype = win.get("type") or classify_workspace_window(
            win.get("process_name", ""), win.get("class_name", "")
        )
        win_bounds = win.get("bounds") or {}
        is_max = bool(win.get("is_maximized", False))

        if wtype == "explorer":
            if not explorer_entries:
                continue
            live_folders = [_normalize_folder_key(p) for p in tabs_map.get(hwnd, [])]
            live_folders = [f for f in live_folders if f]
            folder_hit = any(f in managed_folders for f in live_folders)
            if not folder_hit and not live_folders and "shell:mycomputerfolder" in managed_folders:
                folder_hit = True
            bounds_hit = any(
                _bounds_match_layout_entry(win_bounds, is_max, e)
                for e in explorer_entries
            )
            if folder_hit or bounds_hit:
                matched.append(win)
        elif wtype in CHROMIUM_BROWSERS:
            if not chrome_entries:
                continue
            resolved = chrome_map.get(hwnd) or {}
            prof = str(resolved.get("profile_dir") or "").strip().lower()
            urls = list(resolved.get("urls") or [])
            url_keys = {
                _canonical_url_key(str(u or ""))
                for u in urls
                if _canonical_url_key(str(u or ""))
            }
            is_mc = bool(resolved.get("is_mission_control")) or is_mission_control_window(
                str(win.get("title") or ""), urls
            )

            profile_hit = bool(prof and prof in managed_profiles)
            url_hit = bool(url_keys & managed_url_keys)
            mc_hit = bool(is_mc and layout_has_mc)
            bounds_hit = any(
                _bounds_match_layout_entry(win_bounds, is_max, e)
                for e in chrome_entries
            )
            if profile_hit or url_hit or mc_hit or bounds_hit:
                matched.append(win)
        elif wtype in FIREFOX_BROWSERS:
            if not firefox_entries:
                continue
            if any(_bounds_match_layout_entry(win_bounds, is_max, e) for e in firefox_entries):
                matched.append(win)
        elif wtype == "generic":
            if not generic_entries:
                continue
            proc_low = str(win.get("process_name") or "").strip().lower()
            if any(
                str(e.get("process_name") or "").strip().lower() == proc_low
                or _bounds_match_layout_entry(win_bounds, is_max, e)
                for e in generic_entries
            ):
                matched.append(win)

    return matched


def _quit_explorer_hwnds_com(hwnds: Set[int]) -> None:
    """Ask Shell.Application to gracefully Quit() specific stubborn Explorer HWNDs."""
    if not hwnds:
        return
    try:
        import win32com.client  # type: ignore

        shell = win32com.client.Dispatch("Shell.Application")
        for item in list(shell.Windows()):
            try:
                if int(item.HWND) in hwnds:
                    item.Quit()
            except Exception:
                continue
    except Exception:
        pass


def _fallback_close_windows(remaining_windows: Sequence[Dict[str, Any]]) -> None:
    """
    Fallback clean closure for windows that did not exit within the initial
    WM_CLOSE grace period:
    - Explorer: Shell.Application Quit() + SC_CLOSE (never kills explorer.exe).
    - Chrome: restore if minimized + SendMessageTimeoutW(WM_SYSCOMMAND, SC_CLOSE)
      + re-post WM_CLOSE so Chrome preserves session state without crash prompts.
    """
    user32, _, _ = _ensure_win32()
    explorer_hwnds = {
        int(w["hwnd"])
        for w in remaining_windows
        if w.get("type") == "explorer"
    }
    if explorer_hwnds:
        _quit_explorer_hwnds_com(explorer_hwnds)

    for w in remaining_windows:
        hwnd = int(w["hwnd"])
        if not user32.IsWindow(hwnd):
            continue
        try:
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, SW_RESTORE)
        except Exception:
            pass
        try:
            res = ctypes.c_size_t(0)
            user32.SendMessageTimeoutW(
                hwnd,
                WM_SYSCOMMAND,
                SC_CLOSE,
                0,
                SMTO_ABORTIFHUNG,
                500,
                ctypes.byref(res),
            )
        except Exception:
            pass
        try:
            if user32.IsWindow(hwnd):
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        except Exception:
            pass


def _wait_for_hwnds_closed(hwnds: Sequence[int], timeout_s: float) -> List[int]:
    """Wait up to timeout_s for all HWNDs to close; return still-open HWNDs."""
    user32, _, _ = _ensure_win32()
    deadline = time.monotonic() + max(0.05, float(timeout_s))
    remaining = list(hwnds)
    while True:
        remaining = [
            h for h in remaining
            if user32.IsWindow(h) and user32.IsWindowVisible(h)
        ]
        if not remaining or time.monotonic() >= deadline:
            return remaining
        time.sleep(0.05)


def find_browser_executable(browser_id: str = "chrome") -> Optional[str]:
    """Locate executable path for any registered Chromium or Firefox-family browser."""
    spec = get_browser_spec(browser_id)
    if not spec:
        return None
    for parts in spec.get("exe_candidates") or ():
        cand = _resolve_env_path(parts)
        if cand and os.path.isfile(cand):
            return cand
    for name in spec.get("which_names") or ():
        found = shutil.which(name)
        if found:
            return found
    return None


def find_chrome_executable() -> Optional[str]:
    return find_browser_executable("chrome")


def find_generic_browser_executable(process_name: str) -> Optional[str]:
    """Best-effort lookup on PATH for a generic browser process name."""
    proc = (process_name or "").strip()
    if not proc or not re.fullmatch(r"[A-Za-z0-9._-]+\.exe", proc):
        return None
    return shutil.which(proc)


def _snapshot_hwnds_by_type(app_type: str) -> Set[int]:
    return {
        int(w["hwnd"])
        for w in enumerate_managed_windows(include_minimized=True)
        if w["type"] == app_type
    }


def _wait_for_new_hwnd(app_type: str, existing: Set[int], timeout_s: float) -> Optional[int]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        for w in enumerate_managed_windows(include_minimized=False):
            if w["type"] == app_type and int(w["hwnd"]) not in existing:
                return int(w["hwnd"])
        time.sleep(0.08)
    return None


def place_window_exact(
    hwnd: int,
    bounds: Dict[str, Any],
    is_maximized: bool = False,
    reassert_passes: int = 2,
    reassert_span_s: float = 0.6,
) -> bool:
    """
    Place a window at exact border-compensated physical pixel coordinates across
    mixed-DPI and negative-coordinate monitors, or maximize it on its target monitor.
    """
    user32, _, _ = _ensure_win32()
    if not user32.IsWindow(hwnd):
        return False

    flags = SWP_NOZORDER | SWP_NOACTIVATE

    def _apply_once(use_live_insets: bool) -> None:
        if not user32.IsWindow(hwnd):
            return
        user32.ShowWindow(hwnd, SW_RESTORE)
        insets = measure_live_insets(hwnd) if use_live_insets else None
        sx, sy, sw, sh = compute_compensated_rect(bounds, live_insets=insets)
        user32.SetWindowPos(hwnd, 0, sx, sy, sw, sh, flags)

    if is_maximized:
        # Move onto target monitor first, then maximize cleanly
        _apply_once(use_live_insets=False)
        time.sleep(0.12)
        user32.ShowWindow(hwnd, SW_MAXIMIZE)
        if reassert_passes > 0:
            time.sleep(min(0.35, reassert_span_s))
            if user32.IsWindow(hwnd) and not user32.IsZoomed(hwnd):
                user32.ShowWindow(hwnd, SW_MAXIMIZE)
        return True

    # First move onto target monitor using saved insets (updates per-monitor DPI)
    _apply_once(use_live_insets=False)
    time.sleep(0.10)
    # Immediately refine with live DWM frame insets measured on the target monitor
    _apply_once(use_live_insets=True)

    if reassert_passes > 0:
        interval = max(0.1, reassert_span_s / reassert_passes)
        for _ in range(reassert_passes):
            time.sleep(interval)
            _apply_once(use_live_insets=True)
    return True



def _send_ctrl_t() -> None:
    """Send Ctrl+T keyboard shortcut via Win32 SendInput to open a new Explorer tab."""
    user32, _, _ = _ensure_win32()
    VK_CONTROL = 0x11
    VK_T = 0x54
    KEYEVENTF_KEYUP = 0x0002
    INPUT_KEYBOARD = 1

    seq = [
        (VK_CONTROL, 0),
        (VK_T, 0),
        (VK_T, KEYEVENTF_KEYUP),
        (VK_CONTROL, KEYEVENTF_KEYUP),
    ]
    arr = (INPUT * len(seq))()
    for i, (vk, flags) in enumerate(seq):
        arr[i].type = INPUT_KEYBOARD
        arr[i].union.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=0)
    user32.SendInput(len(seq), arr, ctypes.sizeof(INPUT))


def _open_additional_explorer_tab(hwnd: int, folder_path: str) -> bool:
    """Open an additional folder tab inside an existing Windows 11 Explorer window."""
    user32, _, _ = _ensure_win32()
    if not user32.IsWindow(hwnd) or not folder_path:
        return False

    try:
        import win32com.client  # type: ignore

        shell = win32com.client.Dispatch("Shell.Application")
        before_count = sum(1 for w in shell.Windows() if int(w.HWND) == hwnd)

        user32.SetForegroundWindow(hwnd)
        time.sleep(0.08)
        _send_ctrl_t()

        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            matching = [w for w in shell.Windows() if int(w.HWND) == hwnd]
            if len(matching) > before_count:
                matching[-1].Navigate2(folder_path)
                time.sleep(0.15)
                return True
            time.sleep(0.08)
    except Exception:
        pass
    return False


def _build_safe_urls(urls: Sequence[str], default_newtab: str = "chrome://newtab/") -> List[str]:
    safe = [u for u in filter_browser_urls(urls, default_newtab=default_newtab) if is_safe_launch_url(u)]
    return safe if safe else [default_newtab]


def build_chromium_launch_command(
    browser_exe: str,
    entry: Dict[str, Any],
    browser_id: str = "chrome",
) -> List[str]:
    """
    Build the exact Chromium CLI launch command for a saved window entry.
    Validates all URL schemes before launching.
    """
    spec = CHROMIUM_BROWSERS.get((browser_id or "chrome").lower(), CHROMIUM_BROWSERS["chrome"])
    profile_dir = str(entry.get("profile_dir") or "Default").strip() or "Default"
    if profile_dir in (".", "..") or "/" in profile_dir or "\\" in profile_dir:
        profile_dir = "Default"
    urls = _build_safe_urls(entry.get("urls") or [], default_newtab=spec["newtab_url"])
    if "app_mode" in entry:
        app_mode = bool(entry.get("app_mode"))
    else:
        app_mode = bool(entry.get("is_mission_control", False))

    if app_mode:
        primary_url = urls[0]
        if is_mission_control_url(primary_url):
            primary_url = MISSION_CONTROL_URL
        return [browser_exe, f"--profile-directory={profile_dir}", f"--app={primary_url}"]

    return [browser_exe, f"--profile-directory={profile_dir}", "--new-window", *urls]


def build_chrome_launch_command(chrome_exe: str, entry: Dict[str, Any]) -> List[str]:
    return build_chromium_launch_command(chrome_exe, entry, browser_id="chrome")


def build_firefox_launch_command(
    ff_exe: str,
    entry: Dict[str, Any],
    browser_id: str = "firefox",
) -> List[str]:
    """Build Firefox-family CLI command using -P <profile> and validated URLs."""
    spec = FIREFOX_BROWSERS.get((browser_id or "firefox").lower(), FIREFOX_BROWSERS["firefox"])
    urls = _build_safe_urls(entry.get("urls") or [], default_newtab=spec["newtab_url"])
    prof_name = str(entry.get("profile_name") or "").strip()
    cmd = [ff_exe]
    if prof_name and not any(ch in prof_name for ch in ("\r", "\n", "\x00")):
        cmd.extend(["-P", prof_name])
    cmd.extend(["-new-window", *urls])
    return cmd


def _launch_browser_entry(
    app_type: str,
    cmd: List[str],
    entry: Dict[str, Any],
    work_areas: Optional[Sequence[Tuple[int, int, int, int]]] = None,
    timeout_s: float = 6.0,
) -> bool:
    existing = _snapshot_hwnds_by_type(app_type)
    try:
        subprocess.Popen(
            cmd,
            creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
            close_fds=True,
        )
    except Exception:
        return False

    new_hwnd = _wait_for_new_hwnd(app_type, existing, timeout_s=timeout_s)
    if not new_hwnd:
        return False

    raw_bounds = entry.get("bounds") or {}
    is_max = bool(entry.get("is_maximized", False))
    safe_bounds = clamp_bounds_to_monitors(raw_bounds, work_areas=work_areas, is_maximized=is_max)
    return place_window_exact(
        new_hwnd,
        safe_bounds,
        is_maximized=is_max,
        reassert_passes=2,
        reassert_span_s=0.6,
    )


def _launch_chrome_entry(
    chrome_exe: str,
    entry: Dict[str, Any],
    work_areas: Optional[Sequence[Tuple[int, int, int, int]]] = None,
) -> bool:
    cmd = build_chromium_launch_command(chrome_exe, entry, browser_id="chrome")
    return _launch_browser_entry("chrome", cmd, entry, work_areas=work_areas)


def _launch_explorer_entry(
    entry: Dict[str, Any],
    work_areas: Optional[Sequence[Tuple[int, int, int, int]]] = None,
) -> bool:
    folders = [
        str(f).strip()
        for f in (entry.get("folders") or [])
        if str(f).strip() and not any(ch in str(f) for ch in ("\r", "\n", "\x00"))
    ]
    if not folders:
        folders = ["shell:MyComputerFolder"]

    first = folders[0].replace('"', "")
    existing = _snapshot_hwnds_by_type("explorer")
    try:
        subprocess.Popen(
            ["explorer.exe", "/n,", first],
            creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
            close_fds=True,
        )
    except Exception:
        return False

    new_hwnd = _wait_for_new_hwnd("explorer", existing, timeout_s=4.0)
    if not new_hwnd:
        return False

    raw_bounds = entry.get("bounds") or {}
    is_max = bool(entry.get("is_maximized", False))
    safe_bounds = clamp_bounds_to_monitors(raw_bounds, work_areas=work_areas, is_maximized=is_max)
    placed = place_window_exact(
        new_hwnd,
        safe_bounds,
        is_maximized=is_max,
        reassert_passes=1,
        reassert_span_s=0.3,
    )

    for extra_folder in folders[1:]:
        _open_additional_explorer_tab(new_hwnd, extra_folder)

    return placed



# ---------------------------------------------------------------------------
# Topmost Capture Staging Dialog (Dark-Glass Tkinter UI)
# ---------------------------------------------------------------------------

class SSGWorkspaceCaptureDialog:
    """Compact topmost dark-glass staging window shown during --capture."""

    BG_ROOT = "#0B0E14"
    BG_CARD = "#121722"
    BORDER_CARD = "#1E293B"
    TEXT_PRIMARY = "#E2E8F0"
    ACCENT_CYAN = "#00E5FF"
    ACCENT_CYAN_HOVER = "#33ECFF"
    BTN_SECONDARY_BG = "#1E293B"
    BTN_SECONDARY_HOVER = "#334155"

    def __init__(
        self,
        layout_path: str = DEFAULT_LAYOUT_PATH,
        layout_name: str = DEFAULT_LAYOUT_NAME,
        on_capture: Optional[Callable[[], Any]] = None,
        withdraw_delay_s: float = 0.18,
        prefs_path: str = PREFS_PATH,
        launcher_exe: Optional[str] = None,
    ) -> None:
        import tkinter as tk

        self._tk = tk
        self.layout_path = layout_path
        self.layout_name = layout_name or DEFAULT_LAYOUT_NAME
        self._on_capture = on_capture
        self.withdraw_delay_s = max(0.0, float(withdraw_delay_s))
        self.prefs_path = prefs_path
        self.launcher_exe = launcher_exe
        self.captured = False
        self.withdrawn_before_capture = False
        self.result: Any = None
        self.exit_code = 0
        self._handled = False
        self._destroyed = False

        self.root = tk.Tk()
        self.root.title("SSG Workspace Capture")
        self.root.configure(bg=self.BG_ROOT)
        self.root.resizable(False, False)
        self.root.attributes("-topmost", True)

        for icon_src in (
            os.path.join(SCRIPT_DIR, "SSGWorkspace.exe"),
            os.path.join(SCRIPT_DIR, "ssg_workspace.ico"),
        ):
            if os.path.isfile(icon_src):
                try:
                    self.root.iconbitmap(icon_src)
                    break
                except Exception:
                    pass

        self._build_ui()
        self._position_bottom_right()
        self.root.protocol("WM_DELETE_WINDOW", self.cancel)
        self.root.bind("<Return>", lambda _e: self.trigger_capture())
        self.root.bind("<Escape>", lambda _e: self.cancel())

    def _build_ui(self) -> None:
        tk = self._tk
        outer = tk.Frame(self.root, bg=self.BG_ROOT, padx=12, pady=12)
        outer.pack(fill="both", expand=True)

        card = tk.Frame(
            outer, bg=self.BG_CARD, highlightbackground=self.BORDER_CARD,
            highlightthickness=1, padx=16, pady=14,
        )
        card.pack(fill="both", expand=True)

        heading = (
            "SSG Workspace Capture"
            if self.layout_name == DEFAULT_LAYOUT_NAME
            else f"SSG Workspace Capture — {self.layout_name}"
        )
        tk.Label(
            card, text=heading, bg=self.BG_CARD,
            fg=self.ACCENT_CYAN, font=("Segoe UI", 10, "bold"), anchor="w",
        ).pack(fill="x", pady=(0, 4))

        self.instruction_label = tk.Label(
            card,
            text="Close any extra folders and arrange your windows, then click Capture.",
            bg=self.BG_CARD, fg=self.TEXT_PRIMARY, font=("Segoe UI", 9),
            anchor="w", justify="left",
        )
        self.instruction_label.pack(fill="x", pady=(0, 12))

        btn_row = tk.Frame(card, bg=self.BG_CARD)
        btn_row.pack(fill="x")

        self.capture_button = tk.Button(
            btn_row, text="Capture Layout Now", command=self.trigger_capture,
            bg=self.ACCENT_CYAN, fg=self.BG_ROOT,
            activebackground=self.ACCENT_CYAN_HOVER, activeforeground=self.BG_ROOT,
            font=("Segoe UI", 9, "bold"), relief="flat", bd=0,
            padx=14, pady=7, cursor="hand2",
        )
        self.capture_button.pack(side="left")

        self.cancel_button = tk.Button(
            btn_row, text="Cancel", command=self.cancel,
            bg=self.BTN_SECONDARY_BG, fg=self.TEXT_PRIMARY,
            activebackground=self.BTN_SECONDARY_HOVER, activeforeground="#FFFFFF",
            font=("Segoe UI", 9), relief="flat", bd=0,
            padx=14, pady=7, cursor="hand2",
        )
        self.cancel_button.pack(side="right")

    def _position_bottom_right(self) -> None:
        self.root.update_idletasks()
        win_w = max(430, self.root.winfo_reqwidth())
        win_h = max(124, self.root.winfo_reqheight())
        work_l, work_t, work_r, work_b = _get_primary_work_area()
        if work_r <= work_l or work_b <= work_t:
            work_l, work_t = 0, 0
            work_r = self.root.winfo_screenwidth()
            work_b = self.root.winfo_screenheight() - 48
        pos_x = max(work_l, work_r - win_w - 24)
        pos_y = max(work_t, work_b - win_h - 24)
        self.root.geometry(f"{win_w}x{win_h}+{pos_x}+{pos_y}")

    def trigger_capture(self) -> Any:
        if self._handled:
            return self.result
        self._handled = True
        self.root.withdraw()
        self.root.update()
        self.withdrawn_before_capture = True
        if self.withdraw_delay_s > 0:
            time.sleep(self.withdraw_delay_s)
        try:
            if self._on_capture is not None:
                self.result = self._on_capture()
            else:
                self.result = capture_workspace(
                    layout_path=self.layout_path,
                    play_chime=True,
                    layout_name=self.layout_name,
                    prefs_path=self.prefs_path,
                    update_active=True,
                    refresh_jumplist=True,
                    launcher_exe=self.launcher_exe,
                )
            self.captured = True
            self.exit_code = 0
        finally:
            self.destroy()
        return self.result

    def cancel(self) -> None:
        if self._handled:
            return
        self._handled = True
        self.captured = False
        self.exit_code = 0
        self.destroy()

    def destroy(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        try:
            self.root.quit()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass

    def run(self) -> int:
        try:
            self.root.mainloop()
        finally:
            self.destroy()
        return self.exit_code


class SSGWorkspaceManageLayoutsDialog:
    """Dark-glass dialog for Manage Layouts (--manage-layouts / --capture-new alias)."""

    BG_ROOT = "#0B0E14"
    BG_CARD = "#121722"
    BG_INPUT = "#0F172A"
    BG_ROW = "#141C2B"
    BORDER_CARD = "#1E293B"
    TEXT_PRIMARY = "#E2E8F0"
    TEXT_MUTED = "#94A3B8"
    ACCENT_CYAN = "#00E5FF"
    ACCENT_CYAN_HOVER = "#33ECFF"
    BTN_SECONDARY_BG = "#1E293B"
    BTN_SECONDARY_HOVER = "#334155"
    DANGER_BG = "#3F1D24"
    DANGER_HOVER = "#7F1D1D"
    DANGER_TEXT = "#FCA5A5"
    ERROR_TEXT = "#F87171"
    WARN_TEXT = "#FBBF24"
    SUCCESS_TEXT = "#34D399"

    TITLE = "SSG Workspace \u2014 Manage Layouts"

    def __init__(
        self,
        *,
        layouts_dir: str = LAYOUTS_DIR,
        prefs_path: str = PREFS_PATH,
        launcher_exe: Optional[str] = None,
        max_additional: int = MAX_ADDITIONAL_LAYOUTS,
        on_capture: Optional[Callable[[str, str], Any]] = None,
        on_delete: Optional[Callable[[str], Tuple[bool, Optional[str]]]] = None,
        withdraw_delay_s: float = 0.18,
    ) -> None:
        import tkinter as tk

        self._tk = tk
        self.layouts_dir = layouts_dir
        self.prefs_path = prefs_path
        self.launcher_exe = launcher_exe
        self.max_additional = max(1, int(max_additional))
        self._on_capture = on_capture
        self._on_delete = on_delete
        self.withdraw_delay_s = max(0.0, float(withdraw_delay_s))
        self.existing_names = list_additional_layout_names(layouts_dir=self.layouts_dir)
        self.deleted_names: List[str] = []
        self._pending_delete: Optional[str] = None
        self.captured = False
        self.saved_name: Optional[str] = None
        self.saved_path: Optional[str] = None
        self.result: Any = None
        self.exit_code = 0
        self._handled = False
        self._destroyed = False

        self.root = tk.Tk()
        self.root.title(self.TITLE)
        self.root.configure(bg=self.BG_ROOT)
        self.root.resizable(False, False)
        self.root.attributes("-topmost", True)

        for icon_src in (
            os.path.join(SCRIPT_DIR, "SSGWorkspace.exe"),
            os.path.join(SCRIPT_DIR, "ssg_workspace.ico"),
        ):
            if os.path.isfile(icon_src):
                try:
                    self.root.iconbitmap(icon_src)
                    break
                except Exception:
                    pass

        self.name_var = tk.StringVar(value="")
        self._build_ui()
        self._position_center()
        self.root.protocol("WM_DELETE_WINDOW", self.cancel)
        self.root.bind("<Return>", lambda _e: self.confirm())
        self.root.bind("<Escape>", lambda _e: self.cancel())
        try:
            self.name_entry.focus_set()
        except Exception:
            pass

    def _build_ui(self) -> None:
        tk = self._tk
        outer = tk.Frame(self.root, bg=self.BG_ROOT, padx=14, pady=14)
        outer.pack(fill="both", expand=True)

        card = tk.Frame(
            outer,
            bg=self.BG_CARD,
            highlightbackground=self.BORDER_CARD,
            highlightthickness=1,
            padx=18,
            pady=16,
        )
        card.pack(fill="both", expand=True)

        header_row = tk.Frame(card, bg=self.BG_CARD)
        header_row.pack(fill="x", pady=(0, 8))

        tk.Label(
            header_row, text="Manage Layouts", bg=self.BG_CARD,
            fg=self.ACCENT_CYAN, font=("Segoe UI", 11, "bold"), anchor="w",
        ).pack(side="left")

        self.count_label = tk.Label(
            header_row, text="", bg=self.BG_CARD,
            fg=self.TEXT_MUTED, font=("Segoe UI", 9), anchor="e",
        )
        self.count_label.pack(side="right")

        tk.Label(
            card, text="Saved additional layouts (default cannot be deleted here):",
            bg=self.BG_CARD, fg=self.TEXT_PRIMARY, font=("Segoe UI", 9), anchor="w",
        ).pack(fill="x", pady=(0, 4))

        self.list_frame = tk.Frame(
            card, bg=self.BG_INPUT, highlightbackground=self.BORDER_CARD,
            highlightthickness=1, padx=8, pady=6,
        )
        self.list_frame.pack(fill="x", pady=(0, 12))

        tk.Frame(card, bg=self.BORDER_CARD, height=1).pack(fill="x", pady=(0, 12))

        tk.Label(
            card, text="Add or overwrite layout (letters, numbers, spaces, -, _):",
            bg=self.BG_CARD, fg=self.TEXT_PRIMARY, font=("Segoe UI", 9), anchor="w",
        ).pack(fill="x", pady=(0, 4))

        self.name_entry = tk.Entry(
            card, textvariable=self.name_var, bg=self.BG_INPUT, fg=self.TEXT_PRIMARY,
            insertbackground=self.ACCENT_CYAN, highlightbackground=self.BORDER_CARD,
            highlightcolor=self.ACCENT_CYAN, highlightthickness=1, relief="flat",
            font=("Segoe UI", 10), width=38,
        )
        self.name_entry.pack(fill="x", ipady=5, pady=(0, 6))

        self.status_label = tk.Label(
            card, text="", bg=self.BG_CARD, fg=self.TEXT_MUTED,
            font=("Segoe UI", 8), anchor="w", justify="left", wraplength=410,
        )
        self.status_label.pack(fill="x", pady=(0, 12))

        btn_row = tk.Frame(card, bg=self.BG_CARD)
        btn_row.pack(fill="x")

        self.capture_button = tk.Button(
            btn_row, text="Capture Current Windows", command=self.confirm,
            bg=self.ACCENT_CYAN, fg=self.BG_ROOT,
            activebackground=self.ACCENT_CYAN_HOVER, activeforeground=self.BG_ROOT,
            font=("Segoe UI", 9, "bold"), relief="flat", bd=0,
            padx=14, pady=7, cursor="hand2",
        )
        self.capture_button.pack(side="left")

        self.cancel_button = tk.Button(
            btn_row, text="Close", command=self.cancel,
            bg=self.BTN_SECONDARY_BG, fg=self.TEXT_PRIMARY,
            activebackground=self.BTN_SECONDARY_HOVER, activeforeground="#FFFFFF",
            font=("Segoe UI", 9), relief="flat", bd=0,
            padx=14, pady=7, cursor="hand2",
        )
        self.cancel_button.pack(side="right")

        self.refresh_layout_list(update_status=True)

    def refresh_layout_list(self, *, update_status: bool = False) -> None:
        tk = self._tk
        self.existing_names = list_additional_layout_names(layouts_dir=self.layouts_dir)
        count = len(self.existing_names)
        self.count_label.configure(text=f"{count} / {self.max_additional} used")

        if self._pending_delete and self._pending_delete not in self.existing_names:
            self._pending_delete = None

        for child in self.list_frame.winfo_children():
            child.destroy()

        active_lower = get_active_layout(prefs_path=self.prefs_path).lower() if self.prefs_path else ""

        if not self.existing_names:
            tk.Label(
                self.list_frame,
                text="No additional named layouts saved yet.",
                bg=self.BG_INPUT,
                fg=self.TEXT_MUTED,
                font=("Segoe UI", 9),
                anchor="w",
                pady=4,
            ).pack(fill="x")
        else:
            for name in self.existing_names:
                row = tk.Frame(self.list_frame, bg=self.BG_ROW, padx=8, pady=5)
                row.pack(fill="x", pady=2)

                is_active = bool(active_lower and name.lower() == active_lower)
                label_text = f"{name}  (active)" if is_active else name
                label_fg = self.ACCENT_CYAN if is_active else self.TEXT_PRIMARY
                tk.Label(
                    row, text=label_text, bg=self.BG_ROW, fg=label_fg,
                    font=("Segoe UI", 9), anchor="w",
                ).pack(side="left", fill="x", expand=True)

                if self._pending_delete == name:
                    tk.Button(
                        row, text="Cancel",
                        command=self._cancel_pending_delete,
                        bg=self.BTN_SECONDARY_BG, fg=self.TEXT_PRIMARY,
                        activebackground=self.BTN_SECONDARY_HOVER, activeforeground="#FFFFFF",
                        font=("Segoe UI", 8), relief="flat", bd=0,
                        padx=8, pady=3, cursor="hand2",
                    ).pack(side="right", padx=(6, 0))
                    tk.Button(
                        row, text="Confirm Delete",
                        command=lambda n=name: self.delete_layout(n, confirm=True),
                        bg=self.DANGER_HOVER, fg="#FFFFFF",
                        activebackground="#991B1B", activeforeground="#FFFFFF",
                        font=("Segoe UI", 8, "bold"), relief="flat", bd=0,
                        padx=8, pady=3, cursor="hand2",
                    ).pack(side="right")
                else:
                    tk.Button(
                        row, text="Delete",
                        command=lambda n=name: self.request_delete(n),
                        bg=self.DANGER_BG, fg=self.DANGER_TEXT,
                        activebackground=self.DANGER_HOVER, activeforeground="#FFFFFF",
                        font=("Segoe UI", 8), relief="flat", bd=0,
                        padx=10, pady=3, cursor="hand2",
                    ).pack(side="right")

        if update_status:
            if count >= self.max_additional:
                self.status_label.configure(
                    text=(
                        f"Maximum of {self.max_additional} additional layouts reached. "
                        "Enter an existing name to overwrite it, or delete one above."
                    ),
                    fg=self.WARN_TEXT,
                )
            else:
                self.status_label.configure(text="", fg=self.TEXT_MUTED)

        if not self._destroyed:
            self._position_center()

    def request_delete(self, layout_name: str) -> None:
        self._pending_delete = layout_name
        self.refresh_layout_list(update_status=False)

    def _cancel_pending_delete(self) -> None:
        self._pending_delete = None
        self.refresh_layout_list(update_status=False)

    def delete_layout(self, layout_name: str, *, confirm: bool = True) -> Tuple[bool, Optional[str]]:
        if not confirm:
            self.request_delete(layout_name)
            return False, None

        if self._on_delete is not None:
            ok, err = self._on_delete(layout_name)
        else:
            ok, err = delete_additional_layout(
                layout_name,
                layouts_dir=self.layouts_dir,
                prefs_path=self.prefs_path,
                refresh_jumplist=True,
                launcher_exe=self.launcher_exe,
            )

        self._pending_delete = None
        if ok:
            self.deleted_names.append(layout_name)
            self.refresh_layout_list(update_status=False)
            self.status_label.configure(
                text=f"Deleted layout '{layout_name}'.",
                fg=self.SUCCESS_TEXT,
            )
        else:
            self.refresh_layout_list(update_status=False)
            self.status_label.configure(
                text=err or "Could not delete layout.",
                fg=self.ERROR_TEXT,
            )
        return ok, err

    def _position_center(self) -> None:
        self.root.update_idletasks()
        win_w = max(460, self.root.winfo_reqwidth())
        win_h = max(260, self.root.winfo_reqheight())
        work_l, work_t, work_r, work_b = _get_primary_work_area()
        if work_r <= work_l or work_b <= work_t:
            work_l, work_t = 0, 0
            work_r = self.root.winfo_screenwidth()
            work_b = self.root.winfo_screenheight() - 48
        pos_x = work_l + max(0, (work_r - work_l - win_w) // 2)
        pos_y = work_t + max(0, (work_b - work_t - win_h) // 2)
        self.root.geometry(f"{win_w}x{win_h}+{pos_x}+{pos_y}")

    def confirm(self) -> Any:
        if self._handled:
            return self.result

        canonical, err, _is_overwrite = validate_new_layout_name(
            self.name_var.get(),
            layouts_dir=self.layouts_dir,
            max_additional=self.max_additional,
        )
        if err or not canonical:
            self.status_label.configure(text=err or "Invalid layout name.", fg=self.ERROR_TEXT)
            return None

        _, target_path = resolve_layout_path(canonical, layouts_dir=self.layouts_dir)
        self._handled = True
        self.saved_name = canonical
        self.saved_path = target_path

        self.root.withdraw()
        self.root.update()
        if self.withdraw_delay_s > 0:
            time.sleep(self.withdraw_delay_s)

        try:
            if self._on_capture is not None:
                self.result = self._on_capture(canonical, target_path)
            else:
                self.result = capture_workspace(
                    layout_path=target_path,
                    play_chime=True,
                    layout_name=canonical,
                    prefs_path=self.prefs_path,
                    update_active=True,
                    refresh_jumplist=True,
                    launcher_exe=self.launcher_exe,
                )
            self.captured = True
            self.exit_code = 0
        finally:
            self.destroy()
        return self.result

    def cancel(self) -> None:
        if self._handled:
            return
        self._handled = True
        self.captured = False
        self.exit_code = 0
        self.destroy()

    def destroy(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        try:
            self.root.quit()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass

    def run(self) -> int:
        try:
            self.root.mainloop()
        finally:
            self.destroy()
        return self.exit_code


SSGWorkspaceCaptureNewDialog = SSGWorkspaceManageLayoutsDialog


def show_manage_layouts_dialog(
    *,
    layouts_dir: str = LAYOUTS_DIR,
    prefs_path: str = PREFS_PATH,
    launcher_exe: Optional[str] = None,
    max_additional: int = MAX_ADDITIONAL_LAYOUTS,
    skip_headless_check: bool = False,
) -> int:
    """Open the Manage Layouts dialog; fail cleanly if headless or Tk unavailable."""
    if not skip_headless_check and _is_headless_session(ignore_pin_tip_env=True):
        return 0
    try:
        dialog = SSGWorkspaceManageLayoutsDialog(
            layouts_dir=layouts_dir,
            prefs_path=prefs_path,
            launcher_exe=launcher_exe,
            max_additional=max_additional,
        )
        return dialog.run()
    except Exception:
        return 0


def show_capture_new_dialog(
    *,
    layouts_dir: str = LAYOUTS_DIR,
    prefs_path: str = PREFS_PATH,
    launcher_exe: Optional[str] = None,
    max_additional: int = MAX_ADDITIONAL_LAYOUTS,
    skip_headless_check: bool = False,
) -> int:
    """Backward-compatible alias for show_manage_layouts_dialog (--capture-new)."""
    return show_manage_layouts_dialog(
        layouts_dir=layouts_dir,
        prefs_path=prefs_path,
        launcher_exe=launcher_exe,
        max_additional=max_additional,
        skip_headless_check=skip_headless_check,
    )


# ---------------------------------------------------------------------------
# Local UI Preferences & First-Run "Pin to Taskbar" Tip Dialog
# ---------------------------------------------------------------------------

def load_workspace_prefs(path: str = PREFS_PATH) -> Dict[str, Any]:
    """Load local UI preferences JSON; return an empty dict if missing or invalid."""
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception:
        return {}
    return {}


def save_workspace_prefs(prefs: Dict[str, Any], path: str = PREFS_PATH) -> None:
    """Persist local UI preferences JSON atomically."""
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = path + ".tmp"
    payload = json.dumps(prefs, indent=2, ensure_ascii=False)
    with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)


def get_active_layout(prefs_path: str = PREFS_PATH) -> str:
    """Return the persisted active layout name if valid, otherwise empty string."""
    prefs = load_workspace_prefs(prefs_path)
    raw = str(prefs.get("active_layout") or "").strip()
    if not raw:
        return ""
    if raw.lower() == DEFAULT_LAYOUT_NAME:
        return DEFAULT_LAYOUT_NAME
    try:
        return sanitize_layout_name(raw)
    except ValueError:
        return ""


def set_active_layout(layout_name: str, prefs_path: str = PREFS_PATH) -> str:
    """Persist the currently active layout name in ssg_workspace_prefs.json."""
    raw = (layout_name or "").strip()
    if not raw or raw.lower() == DEFAULT_LAYOUT_NAME:
        canonical = DEFAULT_LAYOUT_NAME
    else:
        canonical = sanitize_layout_name(raw)
    prefs = load_workspace_prefs(prefs_path)
    prefs["active_layout"] = canonical
    save_workspace_prefs(prefs, prefs_path)
    return canonical


def clear_active_layout(prefs_path: str = PREFS_PATH) -> None:
    """Remove active_layout from ssg_workspace_prefs.json if present."""
    prefs = load_workspace_prefs(prefs_path)
    if "active_layout" in prefs:
        prefs.pop("active_layout", None)
        save_workspace_prefs(prefs, prefs_path)


def resolve_launch_target(
    explicit_layout: Optional[str] = None,
    *,
    prefs_path: str = PREFS_PATH,
    has_open_windows: Optional[bool] = None,
    default_layout_path: str = DEFAULT_LAYOUT_PATH,
    layouts_dir: str = LAYOUTS_DIR,
) -> Tuple[str, str]:
    """
    Resolve which layout should be launched:
    - Explicit --layout <name>: always launch that named layout.
    - Implicit --launch (left-click taskbar icon):
      * If managed workspace windows are open and active_layout is set & exists,
        reload active_layout.
      * Otherwise (cold launch or missing active layout file), launch default.
    """
    if explicit_layout is not None and str(explicit_layout).strip():
        return resolve_layout_path(
            explicit_layout,
            default_layout_path=default_layout_path,
            layouts_dir=layouts_dir,
        )

    windows_open = (
        bool(has_open_windows)
        if has_open_windows is not None
        else bool(enumerate_managed_windows(include_minimized=True))
    )
    if windows_open:
        active = get_active_layout(prefs_path=prefs_path)
        if active:
            try:
                active_name, active_path = resolve_layout_path(
                    active,
                    default_layout_path=default_layout_path,
                    layouts_dir=layouts_dir,
                )
                if os.path.isfile(active_path):
                    return active_name, active_path
            except ValueError:
                pass

    return DEFAULT_LAYOUT_NAME, default_layout_path


def refresh_jump_list(launcher_exe: Optional[str] = None) -> bool:
    """Invoke SSGWorkspace.exe --register-jumplist when available to refresh Jump List."""
    if sys.platform != "win32":
        return False
    exe_path = launcher_exe or os.path.join(SCRIPT_DIR, "SSGWorkspace.exe")
    if not os.path.isfile(exe_path):
        return False
    try:
        proc = subprocess.run(
            [exe_path, "--register-jumplist"],
            capture_output=True,
            text=True,
            creationflags=CREATE_NO_WINDOW,
            timeout=15,
        )
        return proc.returncode == 0
    except Exception:
        return False


def _is_headless_session(ignore_pin_tip_env: bool = False) -> bool:
    """Best-effort check for headless or non-interactive sessions."""
    if not ignore_pin_tip_env and os.environ.get("SSG_NO_PIN_TIP", "").strip().lower() in (
        "1",
        "true",
        "yes",
    ):
        return True
    if sys.platform == "win32":
        if os.environ.get("SESSIONNAME", "").strip().lower() == "services":
            return True
        try:
            kernel32 = ctypes.windll.kernel32
            session_id = wintypes.DWORD(0)
            if kernel32.ProcessIdToSessionId(
                kernel32.GetCurrentProcessId(), ctypes.byref(session_id)
            ):
                if session_id.value == 0:
                    return True
        except Exception:
            pass
        return False
    return not bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def should_show_pin_tip(prefs_path: str = PREFS_PATH, skip_flag: bool = False) -> bool:
    """Return True when the first-run Pin to Taskbar reminder should be displayed."""
    if skip_flag or _is_headless_session():
        return False
    prefs = load_workspace_prefs(prefs_path)
    return not bool(prefs.get("hide_pin_tip", False))


class SSGWorkspacePinTipDialog:
    """Lightweight dark-glass Tkinter tip reminding users to pin SSG Workspace."""

    BG_ROOT = "#0B0E14"
    BG_CARD = "#121722"
    BORDER_CARD = "#1E293B"
    TEXT_PRIMARY = "#E2E8F0"
    TEXT_MUTED = "#94A3B8"
    ACCENT_CYAN = "#00E5FF"
    ACCENT_CYAN_HOVER = "#33ECFF"

    TITLE = "SSG Workspace — Tip"
    MESSAGE = (
        "Pin the SSG Workspace icon to the Windows taskbar to unlock the "
        "right-click Jump List.\n\n"
        "From the taskbar icon you can switch between saved layouts and run "
        "Capture actions directly."
    )

    def __init__(self, prefs_path: str = PREFS_PATH) -> None:
        import tkinter as tk

        self._tk = tk
        self.prefs_path = prefs_path
        self.accepted = False
        self.saved_hide_pref = False
        self._destroyed = False

        self.root = tk.Tk()
        self.root.title(self.TITLE)
        self.root.configure(bg=self.BG_ROOT)
        self.root.resizable(False, False)
        self.root.attributes("-topmost", True)

        for icon_src in (
            os.path.join(SCRIPT_DIR, "SSGWorkspace.exe"),
            os.path.join(SCRIPT_DIR, "ssg_workspace.ico"),
        ):
            if os.path.isfile(icon_src):
                try:
                    self.root.iconbitmap(icon_src)
                    break
                except Exception:
                    pass

        self.dont_show_var = tk.BooleanVar(value=False)
        self._build_ui()
        self._position_center()
        self.root.protocol("WM_DELETE_WINDOW", self.dismiss)
        self.root.bind("<Return>", lambda _e: self.accept())
        self.root.bind("<Escape>", lambda _e: self.dismiss())

    def _build_ui(self) -> None:
        tk = self._tk
        outer = tk.Frame(self.root, bg=self.BG_ROOT, padx=12, pady=12)
        outer.pack(fill="both", expand=True)

        card = tk.Frame(
            outer,
            bg=self.BG_CARD,
            highlightbackground=self.BORDER_CARD,
            highlightthickness=1,
            padx=18,
            pady=16,
        )
        card.pack(fill="both", expand=True)

        tk.Label(
            card,
            text="Pin SSG Workspace to Your Taskbar",
            bg=self.BG_CARD,
            fg=self.ACCENT_CYAN,
            font=("Segoe UI", 10, "bold"),
            anchor="w",
        ).pack(fill="x", pady=(0, 8))

        tk.Label(
            card,
            text=self.MESSAGE,
            bg=self.BG_CARD,
            fg=self.TEXT_PRIMARY,
            font=("Segoe UI", 9),
            anchor="w",
            justify="left",
            wraplength=390,
        ).pack(fill="x", pady=(0, 12))

        tk.Label(
            card,
            text='Tip: Right-click the SSG Workspace shortcut → "Pin to taskbar".',
            bg=self.BG_CARD,
            fg=self.TEXT_MUTED,
            font=("Segoe UI", 8),
            anchor="w",
            justify="left",
        ).pack(fill="x", pady=(0, 14))

        footer = tk.Frame(card, bg=self.BG_CARD)
        footer.pack(fill="x")

        self.checkbox = tk.Checkbutton(
            footer,
            text="Don't show this again",
            variable=self.dont_show_var,
            bg=self.BG_CARD,
            fg=self.TEXT_PRIMARY,
            selectcolor=self.BG_ROOT,
            activebackground=self.BG_CARD,
            activeforeground=self.TEXT_PRIMARY,
            highlightthickness=0,
            bd=0,
            font=("Segoe UI", 9),
            cursor="hand2",
        )
        self.checkbox.pack(side="left")

        self.ok_button = tk.Button(
            footer,
            text="OK",
            command=self.accept,
            bg=self.ACCENT_CYAN,
            fg=self.BG_ROOT,
            activebackground=self.ACCENT_CYAN_HOVER,
            activeforeground=self.BG_ROOT,
            font=("Segoe UI", 9, "bold"),
            relief="flat",
            bd=0,
            padx=20,
            pady=6,
            cursor="hand2",
        )
        self.ok_button.pack(side="right")

    def _position_center(self) -> None:
        self.root.update_idletasks()
        win_w = max(440, self.root.winfo_reqwidth())
        win_h = max(190, self.root.winfo_reqheight())
        work_l, work_t, work_r, work_b = _get_primary_work_area()
        if work_r <= work_l or work_b <= work_t:
            work_l, work_t = 0, 0
            work_r = self.root.winfo_screenwidth()
            work_b = self.root.winfo_screenheight() - 48
        pos_x = work_l + max(0, (work_r - work_l - win_w) // 2)
        pos_y = work_t + max(0, (work_b - work_t - win_h) // 2)
        self.root.geometry(f"{win_w}x{win_h}+{pos_x}+{pos_y}")

    def accept(self) -> None:
        self.accepted = True
        if self.dont_show_var.get():
            try:
                prefs = load_workspace_prefs(self.prefs_path)
                prefs["hide_pin_tip"] = True
                save_workspace_prefs(prefs, self.prefs_path)
                self.saved_hide_pref = True
            except Exception:
                pass
        self.destroy()

    def dismiss(self) -> None:
        self.destroy()

    def destroy(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        try:
            self.root.quit()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass

    def run(self) -> int:
        try:
            self.root.mainloop()
        finally:
            self.destroy()
        return 0


def show_pin_tip_dialog(prefs_path: str = PREFS_PATH, skip_flag: bool = False) -> int:
    """Display the Pin to Taskbar tip dialog if enabled; fail silently on error."""
    if not should_show_pin_tip(prefs_path=prefs_path, skip_flag=skip_flag):
        return 0
    try:
        dialog = SSGWorkspacePinTipDialog(prefs_path=prefs_path)
        return dialog.run()
    except Exception:
        return 0


def spawn_pin_tip_popup() -> bool:
    """Spawn the Pin to Taskbar tip in a detached child process so --launch never blocks."""
    if _is_headless_session():
        return False
    try:
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--pin-tip"]
            flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
        else:
            script_path = os.path.abspath(__file__)
            py_exe = sys.executable
            flags = 0
            if sys.platform == "win32":
                flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
                if py_exe.lower().endswith("python.exe"):
                    pythonw = os.path.join(os.path.dirname(py_exe), "pythonw.exe")
                    if os.path.isfile(pythonw):
                        py_exe = pythonw
                    else:
                        flags |= CREATE_NO_WINDOW
                elif not py_exe.lower().endswith("pythonw.exe"):
                    flags |= CREATE_NO_WINDOW
            cmd = [py_exe, script_path, "--pin-tip"]
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
            close_fds=True,
        )
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# High-Level Actions: Capture & Launch
# ---------------------------------------------------------------------------

def _get_primary_work_area() -> Tuple[int, int, int, int]:
    """Return primary monitor work area (left, top, right, bottom) excluding taskbar."""
    if sys.platform == "win32":
        try:
            user32, _, _ = _ensure_win32()
            rect = RECT()
            if user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0):
                return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
        except Exception:
            pass
    return 0, 0, 1920, 1040


def _play_capture_chime() -> None:
    if sys.platform != "win32":
        return
    try:
        if winsound is not None:
            winsound.MessageBeep(winsound.MB_OK)
            return
    except Exception:
        pass
    try:
        user32, _, _ = _ensure_win32()
        user32.MessageBeep(MB_ICONASTERISK)
    except Exception:
        pass


def _play_alert_chime() -> None:
    if sys.platform != "win32":
        return
    try:
        if winsound is not None:
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
            return
    except Exception:
        pass
    try:
        user32, _, _ = _ensure_win32()
        user32.MessageBeep(MB_ICONEXCLAMATION)
    except Exception:
        pass


def close_workspace(
    layout_path: str = DEFAULT_LAYOUT_PATH,
    timeout_s: float = 1.5,
    fallback_timeout_s: float = 1.0,
    play_chime: bool = True,
    prefs_path: str = PREFS_PATH,
    match_all_managed: bool = False,
) -> Dict[str, Any]:
    """
    Gracefully close active managed workspace windows.
    When match_all_managed=True (default for --close without --layout), closes
    all managed browser and File Explorer windows regardless of which layout
    launched them. Always clears active_layout from ssg_workspace_prefs.json.
    """
    init_dpi_awareness()
    user32, _, _ = _ensure_win32()
    layout = None if match_all_managed else load_layout(layout_path)

    try:
        live_windows = enumerate_managed_windows(include_minimized=True)
        if not live_windows:
            return {"matched": 0, "closed": 0, "remaining": 0, "fallback_attempted": False}

        explorer_tabs_by_hwnd: Dict[int, List[str]] = {}
        chrome_resolved_by_hwnd: Dict[int, Dict[str, Any]] = {}

        if layout is not None:
            layout_entries = [e for e in (layout.get("windows") or []) if isinstance(e, dict)]
            has_explorer_layout = any(e.get("type") == "explorer" for e in layout_entries)
            has_chromium_layout = any(
                str(e.get("type") or "").lower() in ("chrome", "chromium")
                or str(e.get("type") or "").lower() in CHROMIUM_BROWSERS
                for e in layout_entries
            )

            if has_explorer_layout and any(w["type"] == "explorer" for w in live_windows):
                explorer_tabs_by_hwnd = query_explorer_tabs_by_hwnd()

            if has_chromium_layout:
                by_browser: Dict[str, List[Dict[str, Any]]] = {}
                for w in live_windows:
                    if w["type"] in CHROMIUM_BROWSERS:
                        by_browser.setdefault(w["type"], []).append(w)
                for bid, b_wins in by_browser.items():
                    resolved_list = resolve_chromium_windows(
                        b_wins,
                        browser_id=bid,
                        history_by_profile={},
                        bookmarks_by_profile={},
                    )
                    for w, res in zip(b_wins, resolved_list):
                        chrome_resolved_by_hwnd[int(w["hwnd"])] = res

        matched = match_windows_to_layout(
            live_windows,
            layout,
            explorer_tabs_by_hwnd=explorer_tabs_by_hwnd,
            chrome_resolved_by_hwnd=chrome_resolved_by_hwnd,
        )
        if not matched:
            return {"matched": 0, "closed": 0, "remaining": 0, "fallback_attempted": False}

        by_hwnd = {int(w["hwnd"]): w for w in matched}
        hwnds = list(by_hwnd.keys())

        for hwnd in hwnds:
            try:
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            except Exception:
                pass

        remaining_hwnds = _wait_for_hwnds_closed(hwnds, timeout_s=timeout_s)
        fallback_attempted = False

        if remaining_hwnds:
            fallback_attempted = True
            _fallback_close_windows([by_hwnd[h] for h in remaining_hwnds if h in by_hwnd])
            remaining_hwnds = _wait_for_hwnds_closed(
                remaining_hwnds, timeout_s=fallback_timeout_s
            )

        if remaining_hwnds:
            # Bring first stubborn window forward (e.g. unsaved-changes prompt) and alert
            try:
                first_stubborn = remaining_hwnds[0]
                if user32.IsIconic(first_stubborn):
                    user32.ShowWindow(first_stubborn, SW_RESTORE)
                user32.SetForegroundWindow(first_stubborn)
            except Exception:
                pass
            if play_chime:
                _play_alert_chime()
        elif play_chime:
            _play_capture_chime()

        return {
            "matched": len(hwnds),
            "closed": len(hwnds) - len(remaining_hwnds),
            "remaining": len(remaining_hwnds),
            "fallback_attempted": fallback_attempted,
        }
    finally:
        if prefs_path:
            clear_active_layout(prefs_path=prefs_path)


def capture_workspace(
    layout_path: str = DEFAULT_LAYOUT_PATH,
    play_chime: bool = True,
    *,
    layout_name: Optional[str] = None,
    prefs_path: Optional[str] = None,
    update_active: bool = False,
    refresh_jumplist: bool = False,
    launcher_exe: Optional[str] = None,
) -> Dict[str, Any]:
    """Capture all visible managed browser & Explorer windows and save atomically."""
    init_dpi_awareness()
    raw_windows = enumerate_managed_windows(include_minimized=False)

    chromium_by_browser: Dict[str, List[Dict[str, Any]]] = {}
    firefox_by_browser: Dict[str, List[Dict[str, Any]]] = {}
    generic_raw: List[Dict[str, Any]] = []
    explorer_raw: List[Dict[str, Any]] = []

    for w in raw_windows:
        wt = w["type"]
        if wt == "explorer":
            explorer_raw.append(w)
        elif wt in CHROMIUM_BROWSERS:
            chromium_by_browser.setdefault(wt, []).append(w)
        elif wt in FIREFOX_BROWSERS:
            firefox_by_browser.setdefault(wt, []).append(w)
        elif wt == "generic":
            generic_raw.append(w)

    resolved_by_hwnd: Dict[int, Dict[str, Any]] = {}
    for bid, b_wins in chromium_by_browser.items():
        for w, ent in zip(b_wins, resolve_chromium_windows(b_wins, browser_id=bid)):
            resolved_by_hwnd[int(w["hwnd"])] = ent
    for bid, b_wins in firefox_by_browser.items():
        for w, ent in zip(b_wins, resolve_firefox_windows(b_wins, browser_id=bid)):
            resolved_by_hwnd[int(w["hwnd"])] = ent
    if generic_raw:
        for w, ent in zip(generic_raw, resolve_generic_windows(generic_raw)):
            resolved_by_hwnd[int(w["hwnd"])] = ent
    if explorer_raw:
        for w, ent in zip(explorer_raw, resolve_explorer_windows(explorer_raw)):
            resolved_by_hwnd[int(w["hwnd"])] = ent

    ordered_windows = [
        resolved_by_hwnd[int(w["hwnd"])]
        for w in raw_windows
        if int(w["hwnd"]) in resolved_by_hwnd
    ]

    layout: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "captured_at": datetime.now().isoformat(timespec="seconds"),
        "windows": ordered_windows,
    }
    save_layout_atomic(layout, layout_path)

    if update_active and prefs_path:
        set_active_layout(layout_name or DEFAULT_LAYOUT_NAME, prefs_path=prefs_path)

    if refresh_jumplist:
        refresh_jump_list(launcher_exe=launcher_exe)

    if play_chime:
        _play_capture_chime()

    return layout


def launch_workspace(
    layout_path: str = DEFAULT_LAYOUT_PATH,
    *,
    layout_name: str = DEFAULT_LAYOUT_NAME,
    prefs_path: Optional[str] = None,
    update_active: bool = False,
    refresh_jumplist: bool = True,
    launcher_exe: Optional[str] = None,
) -> int:
    """
    Selectively close managed windows and restore the saved workspace layout,
    clamping any off-screen bounds onto active monitor work areas (rcWork).
    """
    init_dpi_awareness()
    layout = load_layout(layout_path)
    if layout is None:
        capture_workspace(
            layout_path=layout_path,
            play_chime=True,
            layout_name=layout_name,
            prefs_path=prefs_path,
            update_active=update_active,
            refresh_jumplist=refresh_jumplist,
            launcher_exe=launcher_exe,
        )
        return 0

    if update_active and prefs_path:
        set_active_layout(layout_name or DEFAULT_LAYOUT_NAME, prefs_path=prefs_path)

    windows = layout.get("windows") or []
    if not windows:
        return 0

    work_areas = get_active_monitor_work_areas()
    close_managed_workspace_windows(timeout_s=2.5)
    time.sleep(0.15)

    exe_cache: Dict[str, Optional[str]] = {}
    for entry in windows:
        if not isinstance(entry, dict):
            continue
        wtype = str(entry.get("type") or "").lower()
        if wtype == "explorer":
            _launch_explorer_entry(entry, work_areas=work_areas)
            continue

        bkey = _entry_browser_key(entry)
        if bkey in CHROMIUM_BROWSERS:
            if bkey not in exe_cache:
                exe_cache[bkey] = find_browser_executable(bkey)
            exe = exe_cache[bkey]
            if exe:
                cmd = build_chromium_launch_command(exe, entry, browser_id=bkey)
                _launch_browser_entry(bkey, cmd, entry, work_areas=work_areas)
            continue

        if bkey in FIREFOX_BROWSERS:
            if bkey not in exe_cache:
                exe_cache[bkey] = find_browser_executable(bkey)
            exe = exe_cache[bkey]
            if exe:
                cmd = build_firefox_launch_command(exe, entry, browser_id=bkey)
                _launch_browser_entry(bkey, cmd, entry, work_areas=work_areas)
            continue

        if wtype == "generic":
            proc = str(entry.get("process_name") or "").strip()
            exe = find_generic_browser_executable(proc)
            if exe:
                safe_urls = [
                    u for u in (normalize_url(str(x)) for x in (entry.get("urls") or []))
                    if u and is_safe_launch_url(u)
                ]
                cmd = [exe, *safe_urls]
                _launch_browser_entry("generic", cmd, entry, work_areas=work_areas)

    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    init_dpi_awareness()
    args = list(sys.argv[1:] if argv is None else argv)

    layout_arg: Optional[str] = None
    mode = "launch"
    capture_now = False
    skip_pin_tip = False
    i = 0
    while i < len(args):
        tok = args[i].strip()
        if tok == "--capture":
            mode = "capture"
        elif tok in ("--manage-layouts", "--capture-new"):
            mode = "manage_layouts"
        elif tok == "--now":
            capture_now = True
        elif tok == "--launch":
            mode = "launch"
        elif tok == "--close":
            mode = "close"
        elif tok == "--list":
            mode = "list"
        elif tok == "--pin-tip":
            mode = "pin_tip"
        elif tok in ("--no-pin-tip", "--headless"):
            skip_pin_tip = True
        elif tok == "--layout" and i + 1 < len(args):
            layout_arg = args[i + 1]
            i += 1
        elif tok.startswith("--layout="):
            layout_arg = tok.split("=", 1)[1]
        i += 1

    if mode == "pin_tip":
        return show_pin_tip_dialog(prefs_path=PREFS_PATH, skip_flag=skip_pin_tip)

    if mode == "manage_layouts":
        return show_manage_layouts_dialog(
            layouts_dir=LAYOUTS_DIR,
            prefs_path=PREFS_PATH,
            max_additional=MAX_ADDITIONAL_LAYOUTS,
        )

    if mode == "list":
        layouts = list_saved_layouts()
        if not layouts:
            print("No saved layouts found.")
            return 0
        for item in layouts:
            cap = f"  captured={item['captured_at']}" if item["captured_at"] else ""
            print(f"{item['name']}  ({item['windows']} windows){cap}  -> {item['path']}")
        return 0

    explicit_layout = layout_arg is not None and bool(str(layout_arg).strip())
    try:
        if mode == "launch":
            layout_name, layout_path = resolve_launch_target(
                layout_arg if explicit_layout else None,
                prefs_path=PREFS_PATH,
                default_layout_path=DEFAULT_LAYOUT_PATH,
                layouts_dir=LAYOUTS_DIR,
            )
        else:
            layout_name, layout_path = resolve_layout_path(layout_arg)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if mode == "capture":
        if capture_now:
            capture_workspace(
                layout_path=layout_path,
                play_chime=True,
                layout_name=layout_name,
                prefs_path=PREFS_PATH,
                update_active=True,
                refresh_jumplist=True,
            )
            return 0
        dialog = SSGWorkspaceCaptureDialog(
            layout_path=layout_path,
            layout_name=layout_name,
            prefs_path=PREFS_PATH,
        )
        return dialog.run()
    if mode == "close":
        close_workspace(
            layout_path=layout_path,
            play_chime=True,
            prefs_path=PREFS_PATH,
            match_all_managed=not explicit_layout,
        )
        return 0
    rc = launch_workspace(
        layout_path=layout_path,
        layout_name=layout_name,
        prefs_path=PREFS_PATH,
        update_active=True,
    )
    if should_show_pin_tip(prefs_path=PREFS_PATH, skip_flag=skip_pin_tip):
        spawn_pin_tip_popup()
    return rc


if __name__ == "__main__":
    sys.exit(main())

