r"""
SSG Workspace Native Icon Launcher (.exe), Dynamic Jump List & Shortcut Installer

1. Uses local new_icon.png / ssg_workspace.png (if present) with edge-seeded
   flood-fill background removal and multi-resolution PNG-in-ICO packing
   (16, 24, 32, 48, 64, 128, 256 px) into %TEMP%. When no local PNG is found,
   losslessly extracts the existing embedded icon from SSGWorkspace.exe (if
   present) or synthesizes a clean geometric fallback icon.
2. Compiles native WinExe launcher SSGWorkspace.exe via built-in .NET csc.exe
   with the .ico embedded in PE resources, explicit AppUserModelID
   ("SSG.Workspace.Launcher"), CLI argument forwarding, and dynamic Windows
   Taskbar Jump List registration (default + all layouts\*.json).
3. Creates/updates Desktop and Start Menu shortcuts targeting SSGWorkspace.exe
   with AppUserModelID stamped, refreshes HKCU context menu, and flushes shell
   icon caches (SHChangeNotify + ie4uinit). Supports --skip-taskbar-refresh
   to leave an existing pinned Taskbar shortcut untouched.
"""

from __future__ import annotations

import ctypes
import io
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib
from typing import List, Optional, Tuple

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
WORKSPACE_SCRIPT = os.path.join(SCRIPT_DIR, "ssg_workspace.py")
LAYOUTS_DIR = os.path.join(SCRIPT_DIR, "layouts")
PRIMARY_ICON_PNG = os.path.join(SCRIPT_DIR, "new_icon.png")
LEGACY_ICON_PNG = os.path.join(SCRIPT_DIR, "ssg_workspace.png")
LAUNCHER_EXE_PATH = os.path.join(SCRIPT_DIR, "SSGWorkspace.exe")
CAPTURE_BAT_PATH = os.path.join(SCRIPT_DIR, "ssg_workspace_capture.bat")
LAUNCH_BAT_PATH = os.path.join(SCRIPT_DIR, "ssg_workspace_launch.bat")

APP_USER_MODEL_ID = "SSG.Workspace.Launcher"
LAYOUT_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
MAX_ADDITIONAL_LAYOUTS = 5
DEFAULT_LAYOUT_FILENAME = "workspace_layout.json"

LOCAL_ICON_CANDIDATES = [
    PRIMARY_ICON_PNG,
    LEGACY_ICON_PNG,
]

CSC_EXE_CANDIDATES = [
    r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe",
    r"C:\Windows\Microsoft.NET\Framework\v4.0.30319\csc.exe",
]
ICON_SIZES = (16, 24, 32, 48, 64, 128, 256)
WHITE_BG_THRESHOLD = 235
EXTERIOR_ALPHA_THRESHOLD = 32
ALPHA_BBOX_THRESHOLD = 16
CROP_PADDING_RATIO = 0.02

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

CONTEXT_MENU_REG_SUBKEY = r"Software\Classes\lnkfile\shell\SSGCloseWorkspace"
CONTEXT_MENU_LABEL = "Close All Workspace Windows"
CONTEXT_MENU_APPLIES_TO = 'System.FileName:"SSG Workspace.lnk"'

SHCNE_ASSOCCHANGED = 0x08000000
SHCNF_IDLIST = 0x0000


def find_local_source_icon() -> Optional[str]:
    for candidate in LOCAL_ICON_CANDIDATES:
        if os.path.isfile(candidate):
            return candidate
    return None


def find_source_icon() -> str:
    found = find_local_source_icon()
    if found:
        return found
    raise FileNotFoundError(
        "No local source icon PNG found at: " + ", ".join(LOCAL_ICON_CANDIDATES)
    )


def find_pythonw() -> str:
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    sibling = os.path.join(exe_dir, "pythonw.exe")
    if os.path.isfile(sibling):
        return sibling
    found = shutil.which("pythonw.exe") or shutil.which("pythonw")
    if found:
        return found
    return "pythonw.exe"


def find_csc_exe() -> str:
    for candidate in CSC_EXE_CANDIDATES:
        if os.path.isfile(candidate):
            return candidate
    found = shutil.which("csc.exe")
    if found:
        return found
    raise FileNotFoundError(
        "Built-in .NET C# compiler (csc.exe) not found at: "
        + ", ".join(CSC_EXE_CANDIDATES)
    )


def _pack_png_frames_to_ico(frames: List[Tuple[int, bytes]]) -> bytes:
    """Pack (size_px, png_bytes) pairs into a multi-resolution PNG-in-ICO buffer."""
    count = len(frames)
    header = struct.pack("<HHH", 0, 1, count)
    offset = 6 + 16 * count
    entries = []
    payloads = []

    for size_px, png_bytes in frames:
        dim = 0 if size_px >= 256 else int(size_px)
        entry = struct.pack(
            "<BBBBHHII",
            dim,
            dim,
            0,
            0,
            1,
            32,
            len(png_bytes),
            offset,
        )
        entries.append(entry)
        payloads.append(png_bytes)
        offset += len(png_bytes)

    return header + b"".join(entries) + b"".join(payloads)


def _read_png_dimensions(png_bytes: bytes) -> Tuple[int, int]:
    if len(png_bytes) >= 24 and png_bytes[:8] == b"\x89PNG\r\n\x1a\n":
        w, h = struct.unpack(">II", png_bytes[16:24])
        return int(w), int(h)
    return 256, 256


def clean_and_crop_icon_image(img):
    """
    Strip exterior near-white backdrop (R,G,B > 235) and low-alpha border haze
    (alpha <= 16) via edge-seeded flood-fill while preserving bright highlights
    inside the 3D letters, apply soft anti-aliased alpha feathering on near-white
    boundary pixels, tight-crop to alpha > 16, and center with ~2% padding onto
    a square transparent canvas.
    """
    from PIL import Image, ImageDraw, ImageFilter  # type: ignore

    rgba = img.convert("RGBA")
    w, h = rgba.size
    raw = bytearray(rgba.tobytes())
    t_white = WHITE_BG_THRESHOLD
    t_ext_alpha = EXTERIOR_ALPHA_THRESHOLD
    t_alpha = ALPHA_BBOX_THRESHOLD

    # Build candidate exterior mask (low-alpha border haze or near-white backdrop)
    cand = bytearray(w * h)
    for idx in range(w * h):
        p = idx * 4
        if raw[p + 3] <= t_ext_alpha or (
            raw[p] > t_white and raw[p + 1] > t_white and raw[p + 2] > t_white
        ):
            cand[idx] = 255

    # Pad by 1px of 255 so floodfill from (0, 0) seeds all 4 image edges at once
    padded = Image.new("L", (w + 2, h + 2), 255)
    padded.paste(Image.frombytes("L", (w, h), bytes(cand)), (1, 1))
    ImageDraw.floodfill(padded, (0, 0), 128)
    ext_mask_img = padded.crop((1, 1, w + 1, h + 1))
    ext_bytes = ext_mask_img.tobytes()

    # Zero all exterior background pixels to exact RGBA (0, 0, 0, 0)
    for idx, mval in enumerate(ext_bytes):
        if mval == 128:
            p = idx * 4
            raw[p] = 0
            raw[p + 1] = 0
            raw[p + 2] = 0
            raw[p + 3] = 0

    # Soft anti-aliased alpha feathering on foreground boundary pixels touching exterior
    ext_bin = ext_mask_img.point(lambda v: 255 if v == 128 else 0)
    dilated_bytes = ext_bin.filter(ImageFilter.MaxFilter(3)).tobytes()
    for idx, dval in enumerate(dilated_bytes):
        if dval == 255 and ext_bytes[idx] != 128:
            p = idx * 4
            r, g, b, a = raw[p], raw[p + 1], raw[p + 2], raw[p + 3]
            if a <= 0:
                continue
            cmin = min(r, g, b)
            cmax = max(r, g, b)
            # Only feather desaturated near-white fringe; preserve cyan/metallic edges
            if cmin > 200 and (cmax - cmin) < 35:
                factor = max(0.0, min(1.0, (245.0 - float(cmin)) / 45.0))
                new_a = int(round(a * factor))
                raw[p + 3] = new_a
                if new_a == 0:
                    raw[p] = 0
                    raw[p + 1] = 0
                    raw[p + 2] = 0

    cleaned = Image.frombytes("RGBA", (w, h), bytes(raw))

    # Tight-crop to bounding box of all pixels with alpha > 16
    alpha_band = cleaned.getchannel("A")
    bbox = alpha_band.point(lambda p: 255 if p > t_alpha else 0).getbbox()
    cropped = cleaned.crop(bbox) if bbox else cleaned

    cw, ch = cropped.size
    max_dim = max(cw, ch)
    pad = max(1, int(round(max_dim * CROP_PADDING_RATIO)))
    canvas_side = max_dim + 2 * pad
    square = Image.new("RGBA", (canvas_side, canvas_side), (0, 0, 0, 0))
    square.paste(cropped, ((canvas_side - cw) // 2, (canvas_side - ch) // 2))
    return square


def build_ico_from_png(src_png: str, dst_ico: str) -> List[int]:
    """
    Clean, tight-crop, and generate a multi-resolution Windows .ico
    (16, 24, 32, 48, 64, 128, 256 px PNG-in-ICO) using Pillow.
    """
    frames: List[Tuple[int, bytes]] = []
    try:
        from PIL import Image  # type: ignore

        resample = getattr(Image, "Resampling", Image).LANCZOS
        with Image.open(src_png) as img:
            prepared = clean_and_crop_icon_image(img)
            for sz in ICON_SIZES:
                resized = prepared.resize((sz, sz), resample=resample)
                buf = io.BytesIO()
                resized.save(buf, format="PNG", optimize=True)
                frames.append((sz, buf.getvalue()))
    except ImportError:
        with open(src_png, "rb") as f:
            raw = f.read()
        w, _ = _read_png_dimensions(raw)
        frames.append((min(256, w), raw))

    ico_bytes = _pack_png_frames_to_ico(frames)
    os.makedirs(os.path.dirname(dst_ico), exist_ok=True)
    tmp_path = dst_ico + ".tmp"
    with open(tmp_path, "wb") as f:
        f.write(ico_bytes)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, dst_ico)
    return [sz for sz, _ in frames]


def extract_ico_from_exe(exe_path: str, dst_ico: str) -> List[int]:
    """
    Losslessly extract the primary RT_GROUP_ICON / RT_ICON resource from an
    existing Windows executable into a standalone .ico file so recompiling
    preserves the exact embedded multi-resolution icon bit-for-bit.
    """
    if sys.platform != "win32" or not os.path.isfile(exe_path):
        return []
    from ctypes import wintypes

    LOAD_LIBRARY_AS_DATAFILE = 0x00000002
    RT_ICON = 3
    RT_GROUP_ICON = 14
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.LoadLibraryExW.argtypes = [wintypes.LPCWSTR, wintypes.HANDLE, wintypes.DWORD]
    k32.LoadLibraryExW.restype = wintypes.HMODULE
    k32.FreeLibrary.argtypes = [wintypes.HMODULE]
    k32.FindResourceW.argtypes = [wintypes.HMODULE, ctypes.c_void_p, ctypes.c_void_p]
    k32.FindResourceW.restype = wintypes.HRSRC
    k32.SizeofResource.argtypes = [wintypes.HMODULE, wintypes.HRSRC]
    k32.SizeofResource.restype = wintypes.DWORD
    k32.LoadResource.argtypes = [wintypes.HMODULE, wintypes.HRSRC]
    k32.LoadResource.restype = wintypes.HGLOBAL
    k32.LockResource.argtypes = [wintypes.HGLOBAL]
    k32.LockResource.restype = ctypes.c_void_p
    ENUMRESNAMEPROC = ctypes.WINFUNCTYPE(
        wintypes.BOOL, wintypes.HMODULE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p
    )
    k32.EnumResourceNamesW.argtypes = [
        wintypes.HMODULE, ctypes.c_void_p, ENUMRESNAMEPROC, ctypes.c_void_p
    ]
    k32.EnumResourceNamesW.restype = wintypes.BOOL

    hmod = k32.LoadLibraryExW(exe_path, None, LOAD_LIBRARY_AS_DATAFILE)
    if not hmod:
        return []
    try:
        groups: List[int] = []

        def _enum_cb(_hm, _t, name_ptr, _lp):
            if name_ptr:
                groups.append(int(name_ptr))
            return True

        k32.EnumResourceNamesW(hmod, ctypes.c_void_p(RT_GROUP_ICON), ENUMRESNAMEPROC(_enum_cb), None)
        if not groups:
            return []

        gres = k32.FindResourceW(hmod, ctypes.c_void_p(groups[0]), ctypes.c_void_p(RT_GROUP_ICON))
        if not gres:
            return []
        gsize = k32.SizeofResource(hmod, gres)
        gptr = k32.LockResource(k32.LoadResource(hmod, gres))
        if not gptr or gsize < 6:
            return []
        gdata = ctypes.string_at(gptr, gsize)
        _reserved, rtype, count = struct.unpack_from("<HHH", gdata, 0)
        if rtype != 1 or count <= 0:
            return []

        header = struct.pack("<HHH", 0, 1, count)
        offset = 6 + 16 * count
        entries: List[bytes] = []
        payloads: List[bytes] = []
        sizes: List[int] = []
        for i in range(count):
            w, h, cc, resv, planes, bpp, _bsz, nid = struct.unpack_from(
                "<BBBBHHIH", gdata, 6 + i * 14
            )
            ires = k32.FindResourceW(hmod, ctypes.c_void_p(nid), ctypes.c_void_p(RT_ICON))
            if not ires:
                return []
            isz = k32.SizeofResource(hmod, ires)
            iptr = k32.LockResource(k32.LoadResource(hmod, ires))
            if not iptr or isz <= 0:
                return []
            idata = ctypes.string_at(iptr, isz)
            entries.append(struct.pack("<BBBBHHII", w, h, cc, resv, planes, bpp, len(idata), offset))
            payloads.append(idata)
            sizes.append(256 if w == 0 else int(w))
            offset += len(idata)

        os.makedirs(os.path.dirname(dst_ico), exist_ok=True)
        with open(dst_ico, "wb") as f:
            f.write(header + b"".join(entries) + b"".join(payloads))
        return sizes
    finally:
        k32.FreeLibrary(hmod)


def _encode_png_rgba(size_px: int, rgba_bytes: bytes) -> bytes:
    """Minimal stdlib PNG encoder for fallback icon generation."""
    stride = size_px * 4
    raw = b"".join(b"\x00" + rgba_bytes[y * stride : (y + 1) * stride] for y in range(size_px))

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", size_px, size_px, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw, 9)) + _chunk(b"IEND", b"")


def build_fallback_ico(dst_ico: str) -> List[int]:
    """Generate a clean dark-slate & cyan geometric window-grid fallback .ico."""
    frames: List[Tuple[int, bytes]] = []
    for sz in (16, 32, 48, 64, 128, 256):
        buf = bytearray(sz * sz * 4)
        pad = max(1, sz // 10)
        gap = max(1, sz // 16)
        inner = sz - 2 * pad
        split_x = pad + (inner * 3) // 5
        split_y = pad + inner // 2
        for y in range(sz):
            for x in range(sz):
                p = (y * sz + x) * 4
                if pad <= x < sz - pad and pad <= y < sz - pad:
                    in_gap = (split_x - gap // 2 <= x < split_x + (gap + 1) // 2) or (
                        x >= split_x and split_y - gap // 2 <= y < split_y + (gap + 1) // 2
                    )
                    if in_gap:
                        buf[p : p + 4] = b"\x0b\x0e\x14\xff"
                    elif x < split_x:
                        buf[p : p + 4] = b"\x00\xe1\xff\xff"
                    else:
                        buf[p : p + 4] = b"\x1e\x29\x3b\xff"
                else:
                    buf[p : p + 4] = b"\x00\x00\x00\x00"
        frames.append((sz, _encode_png_rgba(sz, bytes(buf))))
    os.makedirs(os.path.dirname(dst_ico), exist_ok=True)
    with open(dst_ico, "wb") as f:
        f.write(_pack_png_frames_to_ico(frames))
    return [sz for sz, _ in frames]


def _create_shortcut_win32com(
    lnk_path: str,
    target_path: str,
    arguments: str,
    working_dir: str,
    icon_location: str,
    window_style: int = 7,
    description: str = "SSG Workspace Launcher",
) -> bool:
    try:
        import win32com.client  # type: ignore

        os.makedirs(os.path.dirname(lnk_path), exist_ok=True)
        shell = win32com.client.Dispatch("WScript.Shell")
        shortcut = shell.CreateShortcut(lnk_path)
        shortcut.TargetPath = target_path
        shortcut.Arguments = arguments
        shortcut.WorkingDirectory = working_dir
        shortcut.IconLocation = icon_location
        shortcut.WindowStyle = int(window_style)
        shortcut.Description = description
        shortcut.Save()
        return os.path.isfile(lnk_path)
    except Exception:
        return False


def _ps_single_quote(val: str) -> str:
    return "'" + val.replace("'", "''") + "'"


def _create_shortcut_powershell(
    lnk_path: str,
    target_path: str,
    arguments: str,
    working_dir: str,
    icon_location: str,
    window_style: int = 7,
    description: str = "SSG Workspace Launcher",
) -> bool:
    os.makedirs(os.path.dirname(lnk_path), exist_ok=True)
    script = (
        "$wsh = New-Object -ComObject WScript.Shell; "
        f"$sc = $wsh.CreateShortcut({_ps_single_quote(lnk_path)}); "
        f"$sc.TargetPath = {_ps_single_quote(target_path)}; "
        f"$sc.Arguments = {_ps_single_quote(arguments)}; "
        f"$sc.WorkingDirectory = {_ps_single_quote(working_dir)}; "
        f"$sc.IconLocation = {_ps_single_quote(icon_location)}; "
        f"$sc.WindowStyle = {int(window_style)}; "
        f"$sc.Description = {_ps_single_quote(description)}; "
        "$sc.Save()"
    )
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
        capture_output=True,
        text=True,
        creationflags=CREATE_NO_WINDOW,
        timeout=15,
    )
    return proc.returncode == 0 and os.path.isfile(lnk_path)


def create_shortcut(
    lnk_path: str,
    target_path: str,
    arguments: str,
    working_dir: str,
    icon_location: str,
    window_style: int = 7,
) -> str:
    if _create_shortcut_win32com(
        lnk_path, target_path, arguments, working_dir, icon_location, window_style
    ):
        return "win32com"
    if _create_shortcut_powershell(
        lnk_path, target_path, arguments, working_dir, icon_location, window_style
    ):
        return "powershell"
    raise RuntimeError(f"Failed to create Windows shortcut: {lnk_path}")


def ensure_batch_launchers() -> None:
    """Create generic capture and launch batch files if missing."""
    template = (
        "@echo off\r\n"
        "setlocal\r\n\r\n"
        'set "SCRIPT=%~dp0ssg_workspace.py"\r\n\r\n'
        'if not exist "%SCRIPT%" exit /b 1\r\n\r\n'
        "where pythonw >nul 2>&1\r\n"
        "if %errorlevel%==0 (\r\n"
        '    start "" pythonw "%SCRIPT%" {flag} %*\r\n'
        "    exit /b 0\r\n"
        ")\r\n\r\n"
        "where pyw >nul 2>&1\r\n"
        "if %errorlevel%==0 (\r\n"
        '    start "" pyw -3 "%SCRIPT%" {flag} %*\r\n'
        "    exit /b 0\r\n"
        ")\r\n\r\n"
        "where py >nul 2>&1\r\n"
        "if %errorlevel%==0 (\r\n"
        '    start "" /min py -3 "%SCRIPT%" {flag} %*\r\n'
        "    exit /b 0\r\n"
        ")\r\n\r\n"
        "where python >nul 2>&1\r\n"
        "if %errorlevel%==0 (\r\n"
        '    start "" /min python "%SCRIPT%" {flag} %*\r\n'
        "    exit /b 0\r\n"
        ")\r\n\r\n"
        "exit /b 1\r\n"
    )
    for path, flag in ((CAPTURE_BAT_PATH, "--capture"), (LAUNCH_BAT_PATH, "--launch")):
        if not os.path.isfile(path):
            with open(path, "w", encoding="ascii", newline="") as f:
                f.write(template.format(flag=flag))


def _cs_escape_string(val: str) -> str:
    return (
        val.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", "\\r")
        .replace("\n", "\\n")
    )


_LAUNCHER_CS_COM_BLOCK = r'''
        private static readonly Guid CLSID_DestinationList = new Guid("77f10cf0-3db5-4966-b520-b7c54fd35ed6");
        private static readonly Guid CLSID_EnumerableObjectCollection = new Guid("2d3468c1-36a7-43b6-ac24-d3f02fd9607a");
        private static readonly Guid CLSID_ShellLink = new Guid("00021401-0000-0000-C000-000000000046");
        private static readonly Guid IID_IObjectArray = new Guid("92CA9DCD-5622-4bba-A805-5E9F541BD8C9");

        private static PropertyKey PKEY_Title = new PropertyKey(new Guid("F29F85E0-4FF9-1068-AB91-08002B27B3D9"), 2);
        private static PropertyKey PKEY_AppUserModel_ID = new PropertyKey(new Guid("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3"), 5);

        [DllImport("shell32.dll", CharSet = CharSet.Unicode)]
        private static extern int SetCurrentProcessExplicitAppUserModelID(string appID);

        [DllImport("ole32.dll")]
        private static extern int PropVariantClear(ref PropVariant pvar);

        [StructLayout(LayoutKind.Sequential, Pack = 4)]
        private struct PropertyKey
        {
            public Guid fmtid;
            public uint pid;
            public PropertyKey(Guid formatId, uint propertyId) { fmtid = formatId; pid = propertyId; }
        }

        [StructLayout(LayoutKind.Explicit)]
        private struct PropVariant
        {
            [FieldOffset(0)] public ushort vt;
            [FieldOffset(2)] public ushort wReserved1;
            [FieldOffset(4)] public ushort wReserved2;
            [FieldOffset(6)] public ushort wReserved3;
            [FieldOffset(8)] public IntPtr ptr;
            [FieldOffset(16)] public IntPtr ptr2;

            public static PropVariant FromString(string value)
            {
                return new PropVariant { vt = 31 /* VT_LPWSTR */, ptr = Marshal.StringToCoTaskMemUni(value ?? string.Empty) };
            }
        }

        [ComImport, Guid("92CA9DCD-5622-4bba-A805-5E9F541BD8C9"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
        private interface IObjectArray
        {
            void GetCount(out uint pcObjects);
            void GetAt(uint uiIndex, ref Guid riid, [MarshalAs(UnmanagedType.Interface)] out object ppv);
        }

        [ComImport, Guid("5632b1a4-e38a-400a-928a-d4cd63230295"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
        private interface IObjectCollection
        {
            void GetCount(out uint pcObjects);
            void GetAt(uint uiIndex, ref Guid riid, [MarshalAs(UnmanagedType.Interface)] out object ppv);
            void AddObject([MarshalAs(UnmanagedType.IUnknown)] object punk);
            void AddFromArray(IObjectArray poaSource);
            void RemoveObjectAt(uint uiIndex);
            void Clear();
        }

        [ComImport, Guid("6332debf-87b5-4670-90c0-5e57b408a49e"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
        private interface ICustomDestinationList
        {
            void SetAppID([MarshalAs(UnmanagedType.LPWStr)] string pszAppID);
            void BeginList(out uint pcMinSlots, ref Guid riid, [MarshalAs(UnmanagedType.Interface)] out object ppv);
            void AppendCategory([MarshalAs(UnmanagedType.LPWStr)] string pszCategory, IObjectArray poa);
            void AppendKnownCategory(int category);
            void AddUserTasks(IObjectArray poa);
            void CommitList();
            void GetRemovedDestinations(ref Guid riid, [MarshalAs(UnmanagedType.Interface)] out object ppv);
            void DeleteList([MarshalAs(UnmanagedType.LPWStr)] string pszAppID);
            void AbortList();
        }

        [ComImport, Guid("000214F9-0000-0000-C000-000000000046"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
        private interface IShellLinkW
        {
            void GetPath([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszFile, int cchMaxPath, IntPtr pfd, uint fFlags);
            void GetIDList(out IntPtr ppidl);
            void SetIDList(IntPtr pidl);
            void GetDescription([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszName, int cchMaxName);
            void SetDescription([MarshalAs(UnmanagedType.LPWStr)] string pszName);
            void GetWorkingDirectory([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszDir, int cchMaxPath);
            void SetWorkingDirectory([MarshalAs(UnmanagedType.LPWStr)] string pszDir);
            void GetArguments([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszArgs, int cchMaxPath);
            void SetArguments([MarshalAs(UnmanagedType.LPWStr)] string pszArgs);
            void GetHotkey(out ushort pwHotkey);
            void SetHotkey(ushort wHotkey);
            void GetShowCmd(out int piShowCmd);
            void SetShowCmd(int iShowCmd);
            void GetIconLocation([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder pszIconPath, int cchIconPath, out int piIcon);
            void SetIconLocation([MarshalAs(UnmanagedType.LPWStr)] string pszIconPath, int iIcon);
            void SetRelativePath([MarshalAs(UnmanagedType.LPWStr)] string pszPathRel, uint dwReserved);
            void Resolve(IntPtr hwnd, uint fFlags);
            void SetPath([MarshalAs(UnmanagedType.LPWStr)] string pszFile);
        }

        [ComImport, Guid("886d8eeb-8cf2-4446-8d02-cdba1dbdcf99"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
        private interface IPropertyStore
        {
            void GetCount(out uint cProps);
            void GetAt(uint iProp, out PropertyKey pkey);
            void GetValue(ref PropertyKey key, out PropVariant pv);
            void SetValue(ref PropertyKey key, ref PropVariant pv);
            void Commit();
        }
'''


_LAUNCHER_CS_BODY = r'''
        private static IShellLinkW CreateTaskLink(string title, string arguments, string description)
        {
            string exePath = LauncherExe;
            try
            {
                string currentExe = Process.GetCurrentProcess().MainModule.FileName;
                if (!string.IsNullOrEmpty(currentExe) && File.Exists(currentExe)) exePath = currentExe;
            }
            catch { }

            IShellLinkW link = (IShellLinkW)Activator.CreateInstance(Type.GetTypeFromCLSID(CLSID_ShellLink));
            link.SetPath(exePath);
            link.SetArguments(arguments);
            link.SetWorkingDirectory(WorkingDir);
            link.SetDescription(description);
            link.SetIconLocation(exePath, 0);

            IPropertyStore store = (IPropertyStore)link;
            PropVariant pvTitle = PropVariant.FromString(title);
            try
            {
                store.SetValue(ref PKEY_Title, ref pvTitle);
                store.Commit();
            }
            finally
            {
                PropVariantClear(ref pvTitle);
            }
            return link;
        }

        private const int MaxAdditionalLayouts = 5;

        private static string[] DiscoverNamedLayouts()
        {
            var names = new System.Collections.Generic.List<string>();
            try
            {
                string layoutsDir = Path.Combine(WorkingDir, "layouts");
                if (Directory.Exists(layoutsDir))
                {
                    string[] files = Directory.GetFiles(layoutsDir, "*.json");
                    var stems = new System.Collections.Generic.List<string>();
                    foreach (string file in files)
                    {
                        string stem = Path.GetFileNameWithoutExtension(file);
                        if (string.IsNullOrEmpty(stem)) continue;
                        if (string.Equals(stem, "default", StringComparison.OrdinalIgnoreCase)) continue;
                        if (!System.Text.RegularExpressions.Regex.IsMatch(stem, "^[A-Za-z0-9_-]+$")) continue;
                        stems.Add(stem);
                    }
                    stems.Sort(StringComparer.OrdinalIgnoreCase);
                    foreach (string stem in stems)
                    {
                        names.Add(stem);
                        if (names.Count >= MaxAdditionalLayouts) break;
                    }
                }
            }
            catch { }
            return names.ToArray();
        }

        private static void RegisterJumpList()
        {
            ICustomDestinationList list = (ICustomDestinationList)Activator.CreateInstance(Type.GetTypeFromCLSID(CLSID_DestinationList));
            list.SetAppID(AppId);

            uint minSlots;
            object removedObj;
            Guid iidArray = IID_IObjectArray;
            list.BeginList(out minSlots, ref iidArray, out removedObj);

            IObjectCollection tasks = (IObjectCollection)Activator.CreateInstance(Type.GetTypeFromCLSID(CLSID_EnumerableObjectCollection));
            string defaultLayoutPath = Path.Combine(WorkingDir, "workspace_layout.json");
            bool hasDefaultLayout = File.Exists(defaultLayoutPath);

            tasks.AddObject(CreateTaskLink("Capture Default Layout", "--capture", "Capture current workspace window layout to default"));
            if (hasDefaultLayout)
            {
                tasks.AddObject(CreateTaskLink("Launch Default Layout", "--launch --layout default", "Launch and position the default workspace layout"));
                tasks.AddObject(CreateTaskLink("Manage Layouts", "--manage-layouts", "Add (up to 5) or delete saved named workspace layouts"));
                foreach (string name in DiscoverNamedLayouts())
                {
                    tasks.AddObject(CreateTaskLink("Launch " + name, "--launch --layout " + name, "Launch saved layout: " + name));
                }
                tasks.AddObject(CreateTaskLink("Close All Workspace Windows", "--close", "Gracefully close all managed SSG Workspace windows"));
            }

            list.AddUserTasks((IObjectArray)tasks);
            list.CommitList();
        }

        private static void StampShortcutAppId(string lnkPath)
        {
            if (string.IsNullOrEmpty(lnkPath) || !File.Exists(lnkPath))
                throw new FileNotFoundException("Shortcut not found", lnkPath);

            object shellLink = Activator.CreateInstance(Type.GetTypeFromCLSID(CLSID_ShellLink));
            IPersistFile persist = (IPersistFile)shellLink;
            persist.Load(lnkPath, 2 /* STGM_READWRITE */);

            IPropertyStore store = (IPropertyStore)shellLink;
            PropVariant pvAppId = PropVariant.FromString(AppId);
            try
            {
                store.SetValue(ref PKEY_AppUserModel_ID, ref pvAppId);
                store.Commit();
            }
            finally
            {
                PropVariantClear(ref pvAppId);
            }
            persist.Save(lnkPath, true);
        }

        private static string QuoteArg(string arg)
        {
            if (string.IsNullOrEmpty(arg)) return "\"\"";
            if (arg.IndexOfAny(new[] { ' ', '\t', '"' }) < 0) return arg;
            return "\"" + arg.Replace("\\", "\\\\").Replace("\"", "\\\"") + "\"";
        }

        [STAThread]
        private static int Main(string[] args)
        {
            try { SetCurrentProcessExplicitAppUserModelID(AppId); } catch { }

            if (args.Length >= 1 && string.Equals(args[0], "--register-jumplist", StringComparison.OrdinalIgnoreCase))
            {
                try { RegisterJumpList(); return 0; }
                catch (Exception ex) { Console.Error.WriteLine(ex.ToString()); return 1; }
            }

            if (args.Length >= 2 && string.Equals(args[0], "--stamp-shortcut", StringComparison.OrdinalIgnoreCase))
            {
                try { StampShortcutAppId(args[1]); return 0; }
                catch (Exception ex) { Console.Error.WriteLine(ex.ToString()); return 1; }
            }

            try { RegisterJumpList(); } catch { }

            string[] forwardArgs = (args == null || args.Length == 0) ? new[] { "--launch" } : args;

            StringBuilder sb = new StringBuilder();
            sb.Append(QuoteArg(WorkspaceScript));
            foreach (string a in forwardArgs)
            {
                sb.Append(' ');
                sb.Append(QuoteArg(a));
            }

            string workDir = Directory.Exists(WorkingDir) ? WorkingDir : Environment.CurrentDirectory;
            string[] candidates = File.Exists(PreferredPythonW)
                ? new[] { PreferredPythonW, "pythonw.exe", "pyw.exe", "python.exe" }
                : new[] { "pythonw.exe", "pyw.exe", "python.exe" };

            foreach (string candidate in candidates)
            {
                string fullArgs = string.Equals(candidate, "pyw.exe", StringComparison.OrdinalIgnoreCase)
                    ? "-3 " + sb.ToString()
                    : sb.ToString();
                ProcessStartInfo psi = new ProcessStartInfo
                {
                    FileName = candidate,
                    Arguments = fullArgs,
                    WorkingDirectory = workDir,
                    UseShellExecute = false,
                    CreateNoWindow = true,
                };
                try
                {
                    Process.Start(psi);
                    return 0;
                }
                catch { }
            }
            return 1;
        }
'''


def generate_launcher_cs(
    launcher_exe: str = LAUNCHER_EXE_PATH,
    pythonw_exe: str = "pythonw.exe",
    workspace_script: str = WORKSPACE_SCRIPT,
    working_dir: str = SCRIPT_DIR,
    app_id: str = APP_USER_MODEL_ID,
) -> str:
    """Generate self-contained C# source for native SSGWorkspace.exe launcher."""
    header = (
        "using System;\n"
        "using System.Diagnostics;\n"
        "using System.IO;\n"
        "using System.Runtime.InteropServices;\n"
        "using System.Runtime.InteropServices.ComTypes;\n"
        "using System.Text;\n\n"
        "namespace SSGWorkspaceLauncher\n{\n"
        "    internal static class Program\n    {\n"
        f'        private const string AppId = "{_cs_escape_string(app_id)}";\n'
        f'        private const string LauncherExe = "{_cs_escape_string(launcher_exe)}";\n'
        f'        private const string PreferredPythonW = "{_cs_escape_string(pythonw_exe)}";\n'
        f'        private const string WorkspaceScript = "{_cs_escape_string(workspace_script)}";\n'
        f'        private const string WorkingDir = "{_cs_escape_string(working_dir)}";\n'
    )
    return header + _LAUNCHER_CS_COM_BLOCK + _LAUNCHER_CS_BODY + "    }\n}\n"


def compile_launcher_exe(
    ico_path: str,
    exe_out_path: str = LAUNCHER_EXE_PATH,
    pythonw_exe: str = "pythonw.exe",
) -> str:
    """Compile SSGWorkspace.exe using built-in .NET csc.exe with embedded .ico."""
    csc_exe = find_csc_exe()
    cs_source = generate_launcher_cs(
        launcher_exe=exe_out_path,
        pythonw_exe=pythonw_exe,
        workspace_script=WORKSPACE_SCRIPT,
        working_dir=SCRIPT_DIR,
        app_id=APP_USER_MODEL_ID,
    )
    os.makedirs(os.path.dirname(exe_out_path), exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix="ssg_launcher_build_", dir=tempfile.gettempdir()
    ) as tmp_dir:
        cs_path = os.path.join(tmp_dir, "SSGWorkspaceLauncher.cs")
        tmp_exe = os.path.join(tmp_dir, "SSGWorkspace.exe")
        with open(cs_path, "w", encoding="utf-8") as f:
            f.write(cs_source)

        cmd = [
            csc_exe,
            "/nologo",
            "/target:winexe",
            "/optimize+",
            "/platform:x64",
            f"/win32icon:{ico_path}",
            f"/out:{tmp_exe}",
            cs_path,
        ]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            creationflags=CREATE_NO_WINDOW,
            timeout=30,
        )
        if proc.returncode != 0 or not os.path.isfile(tmp_exe):
            details = (proc.stdout or "") + "\n" + (proc.stderr or "")
            raise RuntimeError(
                f"csc.exe compilation failed (rc={proc.returncode}): {details.strip()}"
            )

        shutil.copy2(tmp_exe, exe_out_path)
    return exe_out_path


def get_desktop_dir() -> str:
    """Resolve the active Windows Desktop folder (handles OneDrive redirection)."""
    if sys.platform == "win32":
        try:
            proc = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-Command",
                    "[Environment]::GetFolderPath('Desktop')",
                ],
                capture_output=True,
                text=True,
                creationflags=CREATE_NO_WINDOW,
                timeout=8,
            )
            val = (proc.stdout or "").strip()
            if proc.returncode == 0 and val and os.path.isdir(val):
                return val
        except Exception:
            pass
    userprofile = os.environ.get("USERPROFILE", os.path.expanduser("~"))
    return os.path.join(userprofile, "Desktop") if userprofile else ""


def get_shortcut_paths() -> List[str]:
    appdata = os.environ.get("APPDATA", "")
    desktop_dir = get_desktop_dir()
    paths = []
    if appdata:
        paths.append(
            os.path.join(
                appdata,
                "Microsoft",
                "Windows",
                "Start Menu",
                "Programs",
                "SSG Suite",
                "SSG Workspace.lnk",
            )
        )
    if desktop_dir:
        paths.append(os.path.join(desktop_dir, "SSG Workspace.lnk"))
    return paths


def format_context_menu_command(
    launcher_exe: str = LAUNCHER_EXE_PATH,
) -> str:
    """Format the HKCU shell command string to invoke SSGWorkspace.exe --close."""
    exe = f'"{launcher_exe}"' if " " in launcher_exe else launcher_exe
    return f"{exe} --close"


def register_context_menu(
    launcher_exe: str = LAUNCHER_EXE_PATH,
    icon_path: str = "",
    reg_subkey: str = CONTEXT_MENU_REG_SUBKEY,
) -> str:
    """
    Register the user-scoped right-click context menu option strictly for
    "SSG Workspace.lnk" under HKCU\\Software\\Classes\\lnkfile\\shell\\SSGCloseWorkspace.
    Requires no UAC elevation because it writes to HKEY_CURRENT_USER.
    """
    import winreg

    icon_val = icon_path or f"{launcher_exe},0"
    command_str = format_context_menu_command(launcher_exe)
    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER, reg_subkey, 0, winreg.KEY_SET_VALUE
    ) as verb_key:
        winreg.SetValueEx(verb_key, "MUIVerb", 0, winreg.REG_SZ, CONTEXT_MENU_LABEL)
        winreg.SetValueEx(verb_key, "Icon", 0, winreg.REG_SZ, icon_val)
        winreg.SetValueEx(
            verb_key, "AppliesTo", 0, winreg.REG_SZ, CONTEXT_MENU_APPLIES_TO
        )

    cmd_subkey = reg_subkey + r"\command"
    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER, cmd_subkey, 0, winreg.KEY_SET_VALUE
    ) as cmd_key:
        winreg.SetValueEx(cmd_key, "", 0, winreg.REG_SZ, command_str)

    return command_str


def discover_named_layouts(
    working_dir: str = SCRIPT_DIR,
    max_additional: int = MAX_ADDITIONAL_LAYOUTS,
) -> List[str]:
    """Discover up to max_additional valid named layout stems under layouts/*.json."""
    layouts_dir = os.path.join(working_dir, "layouts")
    if not os.path.isdir(layouts_dir):
        return []
    stems: List[str] = []
    for entry in os.listdir(layouts_dir):
        if not entry.lower().endswith(".json"):
            continue
        stem = entry[:-5]
        if not stem or stem.lower() == "default":
            continue
        if not LAYOUT_NAME_RE.fullmatch(stem):
            continue
        if os.path.isfile(os.path.join(layouts_dir, entry)):
            stems.append(stem)
    stems.sort(key=lambda s: s.lower())
    return stems[:max(0, int(max_additional))]


def build_jump_list_tasks(
    working_dir: str = SCRIPT_DIR,
    max_additional: int = MAX_ADDITIONAL_LAYOUTS,
) -> List[Tuple[str, str, str]]:
    """
    Build the ordered dynamic Jump List Tasks entries as (title, args, description).
    - Without workspace_layout.json: only Capture Default Layout.
    - With workspace_layout.json: Capture Default, Launch Default,
      Manage Layouts, up to max_additional named layouts, Close All.
    """
    tasks: List[Tuple[str, str, str]] = [
        (
            "Capture Default Layout",
            "--capture",
            "Capture current workspace window layout to default",
        )
    ]
    default_layout_path = os.path.join(working_dir, DEFAULT_LAYOUT_FILENAME)
    if not os.path.isfile(default_layout_path):
        return tasks

    tasks.append(
        (
            "Launch Default Layout",
            "--launch --layout default",
            "Launch and position the default workspace layout",
        )
    )
    tasks.append(
        (
            "Manage Layouts",
            "--manage-layouts",
            f"Add (up to {max_additional}) or delete saved named workspace layouts",
        )
    )
    for name in discover_named_layouts(working_dir=working_dir, max_additional=max_additional):
        tasks.append(
            (
                f"Launch {name}",
                f"--launch --layout {name}",
                f"Launch saved layout: {name}",
            )
        )
    tasks.append(
        (
            "Close All Workspace Windows",
            "--close",
            "Gracefully close all managed SSG Workspace windows",
        )
    )
    return tasks


def register_jump_list(launcher_exe: str = LAUNCHER_EXE_PATH) -> None:
    """Invoke SSGWorkspace.exe --register-jumplist to register Windows Taskbar Jump List."""
    proc = subprocess.run(
        [launcher_exe, "--register-jumplist"],
        capture_output=True,
        text=True,
        creationflags=CREATE_NO_WINDOW,
        timeout=15,
    )
    if proc.returncode != 0:
        details = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"Jump List registration failed (rc={proc.returncode}): {details}")


def stamp_shortcut_app_id(
    lnk_path: str,
    launcher_exe: str = LAUNCHER_EXE_PATH,
) -> bool:
    """Stamp System.AppUserModel.ID = SSG.Workspace.Launcher onto a .lnk shortcut."""
    if not os.path.isfile(lnk_path) or not os.path.isfile(launcher_exe):
        return False
    proc = subprocess.run(
        [launcher_exe, "--stamp-shortcut", lnk_path],
        capture_output=True,
        text=True,
        creationflags=CREATE_NO_WINDOW,
        timeout=15,
    )
    return proc.returncode == 0


def _get_shortcut_target(lnk_path: str) -> str:
    """Return the TargetPath of an existing .lnk file, or empty string on failure."""
    try:
        import win32com.client  # type: ignore

        shell = win32com.client.Dispatch("WScript.Shell")
        shortcut = shell.CreateShortcut(lnk_path)
        return str(shortcut.TargetPath or "")
    except Exception:
        pass
    try:
        script = (
            "$wsh = New-Object -ComObject WScript.Shell; "
            f"$sc = $wsh.CreateShortcut({_ps_single_quote(lnk_path)}); "
            "Write-Output $sc.TargetPath"
        )
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True,
            text=True,
            creationflags=CREATE_NO_WINDOW,
            timeout=10,
        )
        if proc.returncode == 0:
            return (proc.stdout or "").strip()
    except Exception:
        pass
    return ""


def refresh_stale_taskbar_pins(
    launcher_exe: str = LAUNCHER_EXE_PATH,
    icon_loc: str = "",
) -> List[str]:
    """
    Check %APPDATA%\\Microsoft\\Internet Explorer\\Quick Launch\\User Pinned\\TaskBar
    for any pinned shortcut targeting SSGWorkspace.exe (or named SSG Workspace.lnk)
    and update it to point to SSGWorkspace.exe with the fresh embedded icon
    (SSGWorkspace.exe,0) and explicit AppUserModelID.
    """
    appdata = os.environ.get("APPDATA", "")
    if not appdata:
        return []
    taskbar_dir = os.path.join(
        appdata,
        "Microsoft",
        "Internet Explorer",
        "Quick Launch",
        "User Pinned",
        "TaskBar",
    )
    if not os.path.isdir(taskbar_dir):
        return []

    updated: List[str] = []
    icon_val = icon_loc or f"{launcher_exe},0"
    launcher_norm = os.path.normcase(os.path.abspath(launcher_exe))
    launcher_name = os.path.basename(launcher_norm)
    for entry in os.listdir(taskbar_dir):
        low = entry.lower()
        if not low.endswith(".lnk"):
            continue
        lnk_path = os.path.join(taskbar_dir, entry)
        name_match = "ssg workspace" in low or "ssgworkspace" in low
        target_match = False
        if not name_match:
            target = _get_shortcut_target(lnk_path)
            if target:
                target_norm = os.path.normcase(os.path.abspath(target))
                target_match = (
                    target_norm == launcher_norm
                    or os.path.basename(target_norm) == launcher_name
                )
        if name_match or target_match:
            existing_target = _get_shortcut_target(lnk_path)
            if existing_target and os.path.normcase(os.path.abspath(existing_target)) == launcher_norm:
                # Already targets the active launcher; leave pinned taskbar shortcut untouched
                continue
            create_shortcut(
                lnk_path=lnk_path,
                target_path=launcher_exe,
                arguments="",
                working_dir=SCRIPT_DIR,
                icon_location=icon_val,
                window_style=1,
            )
            stamp_shortcut_app_id(lnk_path, launcher_exe)
            updated.append(lnk_path)
    return updated


def notify_shell_icon_change() -> None:
    """Notify Windows Explorer to flush cached shortcut icons and shell verbs."""
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SHChangeNotify(
            SHCNE_ASSOCCHANGED, SHCNF_IDLIST, None, None
        )
    except Exception:
        pass
    ie4uinit = os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"), "System32", "ie4uinit.exe"
    )
    if not os.path.isfile(ie4uinit):
        ie4uinit = shutil.which("ie4uinit.exe") or ""
    if ie4uinit:
        try:
            subprocess.run(
                [ie4uinit, "-show"],
                capture_output=True,
                creationflags=CREATE_NO_WINDOW,
                timeout=10,
            )
        except Exception:
            pass


def install(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    force_rebuild = "--rebuild" in args
    skip_taskbar = "--skip-taskbar-refresh" in args

    pythonw_exe = find_pythonw()
    local_png = find_local_source_icon()

    should_build = force_rebuild or bool(local_png) or not os.path.isfile(LAUNCHER_EXE_PATH)
    if should_build:
        with tempfile.TemporaryDirectory(
            prefix="ssg_icon_build_", dir=tempfile.gettempdir()
        ) as tmp_icon_dir:
            temp_ico_path = os.path.join(tmp_icon_dir, "ssg_workspace.ico")
            if local_png:
                sizes = build_ico_from_png(local_png, temp_ico_path)
                print(
                    f"[OK] Temporary multi-res icon built in %TEMP% "
                    f"(source: {local_png}, frames: {sizes})"
                )
            elif os.path.isfile(LAUNCHER_EXE_PATH):
                sizes = extract_ico_from_exe(LAUNCHER_EXE_PATH, temp_ico_path)
                if sizes:
                    print(
                        f"[OK] Extracted existing embedded icon losslessly "
                        f"from {LAUNCHER_EXE_PATH} (frames: {sizes})"
                    )
                else:
                    sizes = build_fallback_ico(temp_ico_path)
                    print(f"[OK] Built geometric fallback icon (frames: {sizes})")
            else:
                sizes = build_fallback_ico(temp_ico_path)
                print(f"[OK] Built geometric fallback icon (frames: {sizes})")

            exe_path = compile_launcher_exe(
                ico_path=temp_ico_path,
                exe_out_path=LAUNCHER_EXE_PATH,
                pythonw_exe=pythonw_exe,
            )
        print(
            f"[OK] Native launcher compiled: {exe_path} "
            f"(AppUserModelID: {APP_USER_MODEL_ID}; temp icon cleaned up)"
        )
    else:
        exe_path = LAUNCHER_EXE_PATH
        print(
            f"[OK] Preserving existing embedded icon and binary: {exe_path}"
        )

    register_jump_list(exe_path)
    print(
        f"[OK] Taskbar Jump List registered for {APP_USER_MODEL_ID} "
        f"(Capture Default + Launch Default + Manage Layouts + up to {MAX_ADDITIONAL_LAYOUTS} Named + Close All)"
    )

    ensure_batch_launchers()
    print(f"[OK] Batch launchers ready: {CAPTURE_BAT_PATH}, {LAUNCH_BAT_PATH}")

    icon_loc = f"{exe_path},0"
    for lnk_path in get_shortcut_paths():
        method = create_shortcut(
            lnk_path=lnk_path,
            target_path=exe_path,
            arguments="",
            working_dir=SCRIPT_DIR,
            icon_location=icon_loc,
            window_style=1,
        )
        stamped = stamp_shortcut_app_id(lnk_path, exe_path)
        print(f"[OK] Shortcut updated ({method}, AppID stamped={stamped}): {lnk_path}")

    if skip_taskbar:
        print("[OK] Skipped pinned Taskbar shortcut refresh (left untouched).")
    else:
        refreshed_pins = refresh_stale_taskbar_pins(exe_path, icon_loc)
        if refreshed_pins:
            for pin in refreshed_pins:
                print(f"[OK] Refreshed stale pinned Taskbar shortcut: {pin}")
        else:
            print("[OK] Taskbar pinned folder checked (no stale SSG Workspace.lnk found).")

    cmd_str = register_context_menu(
        launcher_exe=exe_path,
        icon_path=icon_loc,
    )
    print(
        f"[OK] Context menu registered: HKCU\\{CONTEXT_MENU_REG_SUBKEY} "
        f"(command: {cmd_str})"
    )

    notify_shell_icon_change()
    print("[OK] Windows Shell icon cache refresh triggered (SHChangeNotify + ie4uinit -show).")

    return 0


if __name__ == "__main__":
    sys.exit(install())

