"""Generate the app icon and wire it into the Windows bootstrap launchers.

Standard library only, safe to re-run:
  - writes frontend/public/favicon.ico (Pages site favicon)
  - writes bootstrap/app-icon.b64 (base64 ICO, written to the user's workspace
    by the guided install, because bootstrap files are UTF-8 text only)
  - updates run-windows.bat / remove-shortcuts-windows.bat in place so the
    desktop + startup shortcuts use the icon and the desktop shortcut starts
    both the backend and the page

Usage: python tools/patch_app_icon.py
"""

import base64
import math
import os
import struct
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BOOT = os.path.join(ROOT, "bootstrap")
SS = 4
BG_TOP = (22, 32, 92)
BG_BOTTOM = (60, 85, 201)
WHITE = (246, 249, 255)
WAVE = (152, 181, 255)


# ---------- icon rendering ----------

def sdf_round_rect(px, py, cx, cy, hx, hy, r):
    dx, dy = abs(px - cx) - (hx - r), abs(py - cy) - (hy - r)
    return math.hypot(max(dx, 0), max(dy, 0)) + min(max(dx, dy), 0) - r


def sample(px, py):
    if sdf_round_rect(px, py, 32, 32, 30, 30, 14) > 0:
        return (0, 0, 0, 0)
    t = max(0.0, min(1.0, py / 64.0))
    color = tuple(round(BG_TOP[i] + (BG_BOTTOM[i] - BG_TOP[i]) * t) for i in range(3))
    dx, dy = px - 32, py - 26
    dist = math.hypot(dx, dy)
    ang = math.degrees(math.atan2(dy, dx))
    if (11.8 <= dist <= 13.0 or 15.8 <= dist <= 17.0) and (
        -50 <= ang <= 50 or ang >= 130 or ang <= -130
    ):
        color = WAVE
    if math.hypot(px - 32, py - 37) in range(0) or False:
        pass  # placeholder removed below
    return (*color, 255)


def sample(px, py):
    if sdf_round_rect(px, py, 32, 32, 30, 30, 14) > 0:
        return (0, 0, 0, 0)
    t = max(0.0, min(1.0, py / 64.0))
    color = tuple(round(BG_TOP[i] + (BG_BOTTOM[i] - BG_TOP[i]) * t) for i in range(3))
    dx, dy = px - 32, py - 26
    dist = math.hypot(dx, dy)
    ang = math.degrees(math.atan2(dy, dx))
    if (11.8 <= dist <= 13.0 or 15.8 <= dist <= 17.0) and (
        -50 <= ang <= 50 or ang >= 130 or ang <= -130
    ):
        color = WAVE
    stand = 12.0 <= math.hypot(px - 32, py - 37) <= 15.0 and py >= 37
    stem = 31.0 <= px <= 33.0 and 49.0 <= py <= 56.0
    base = sdf_round_rect(px, py, 32, 55.2, 10.0, 1.6, 1.6) <= 0
    if stand or stem or base:
        color = WHITE
    if sdf_round_rect(px, py, 32, 26, 9, 15, 9) <= 0:
        color = WHITE
    return (*color, 255)


def render(size):
    scale = size / 64.0
    rows = []
    for y in range(size):
        row = bytearray()
        for x in range(size):
            acc = [0, 0, 0, 0]
            for sy in range(SS):
                for sx in range(SS):
                    c = sample((x + (sx + 0.5) / SS) / scale, (y + (sy + 0.5) / SS) / scale)
                    for i in range(4):
                        acc[i] += c[i]
            row.extend(round(v / (SS * SS)) for v in acc)
        rows.append(bytes(row))
    return rows


def png_chunk(tag, data):
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)


def make_png(size, rows):
    raw = b"".join(b"\x00" + row for row in rows)
    return (
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
        + png_chunk(b"IDAT", zlib.compress(raw, 9))
        + png_chunk(b"IEND", b"")
    )


def make_ico():
    entries = [(size, make_png(size, render(size))) for size in (16, 32, 48, 64)]
    ico = struct.pack("<HHH", 0, 1, len(entries))
    offset = 6 + 16 * len(entries)
    for size, png in entries:
        ico += struct.pack("<BBBBHHII", size, size, 0, 0, 1, 32, len(png), offset)
        offset += len(png)
    return ico + b"".join(png for _, png in entries)


# ---------- launcher patching (idempotent) ----------

BS = chr(92)
Q = chr(34)


def patch_lines(name, transform, required):
    path = os.path.join(BOOT, name)
    parts = open(path, "rb").read().split(b"\n")
    out, hits = [], 0
    for part in parts:
        body = part[:-1] if part.endswith(b"\r") else part
        ending = part[len(body):]
        result = transform(body.decode("ascii"))
        if result is None:
            out.append(part)
        else:
            hits += 1
            for i, new in enumerate(result):
                out.append(new.encode("ascii") + (ending if i == len(result) - 1 else b""))
    if hits != required:
        raise SystemExit(f"{name}: expected {required} replacements, got {hits}")
    open(path, "wb").write(b"\n".join(out))
    print(f"{name}: {hits} change(s)")


CREATE = (
    "powershell -NoProfile -ExecutionPolicy Bypass -Command " + Q + "$ws=New-Object -ComObject WScript.Shell; "
    "$d=[Environment]::GetFolderPath('Desktop'); $s=[Environment]::GetFolderPath('Startup'); "
    "$t=Join-Path $env:LWDIR 'start-windows.bat'; $ic=Join-Path $env:LWDIR 'app-icon.ico'; $q=[char]34; "
    "$a=$ws.CreateShortcut((Join-Path $d 'Listen Writing.lnk')); "
    "$a.TargetPath=($env:SystemRoot+'" + BS + BS + "System32" + BS + BS + "cmd.exe'); $a.WorkingDirectory=$env:LWDIR; "
    "$a.Arguments=('/c call '+$q+$t+$q); if (Test-Path -LiteralPath $ic) { $a.IconLocation=($ic+',0') }; $a.Save(); "
    "$b=$ws.CreateShortcut((Join-Path $s 'Listen Writing Backend.lnk')); "
    "$b.TargetPath=($env:SystemRoot+'" + BS + BS + "System32" + BS + BS + "cmd.exe'); $b.WorkingDirectory=$env:LWDIR; "
    "$b.Arguments=('/c set '+$q+'LW_SILENT=1'+$q+' & call '+$q+$t+$q); $b.WindowStyle=7; "
    "if (Test-Path -LiteralPath $ic) { $b.IconLocation=($ic+',0') }; $b.Save()" + Q
)
DECODE = (
    'if exist "app-icon.b64" powershell -NoProfile -ExecutionPolicy Bypass -Command ' + Q
    + "try { $b=[Convert]::FromBase64String(((Get-Content -Raw -LiteralPath 'app-icon.b64').Trim())); "
    + "[IO.File]::WriteAllBytes((Join-Path $env:LWDIR 'app-icon.ico'),$b) } catch { }" + Q
)
MARK2 = 'if exist ".runtime' + BS + 'shortcuts_v2"'
MARK3 = 'if exist ".runtime' + BS + 'shortcuts_v3"'


def run_transform(text):
    if text.startswith("powershell -NoProfile") and "CreateShortcut" in text:
        return [DECODE, "echo [2.6/4] Creating desktop and startup shortcuts ...", CREATE]
    if text == MARK2 + " goto install_deps":
        return [MARK3 + " goto install_deps"]
    if text == "type nul > " + Q + ".runtime" + BS + "shortcuts_v2" + Q:
        return ["type nul > " + Q + ".runtime" + BS + "shortcuts_v3" + Q]
    if text == MARK2 + ' del /q ".runtime' + BS + 'shortcuts_v2"':
        return [text, MARK3 + ' del /q ".runtime' + BS + 'shortcuts_v3"']
    return None


def cleanup_transform(text):
    if text == MARK2 + ' del /q ".runtime' + BS + 'shortcuts_v2"':
        return [text, MARK3 + ' del /q ".runtime' + BS + 'shortcuts_v3"']
    return None


def main():
    ico = make_ico()
    with open(os.path.join(ROOT, "frontend", "public", "favicon.ico"), "wb") as f:
        f.write(ico)
    with open(os.path.join(BOOT, "app-icon.b64"), "w", encoding="ascii", newline="") as f:
        f.write(base64.b64encode(ico).decode("ascii"))
    print(f"favicon.ico + app-icon.b64: {len(ico)} bytes")

    # If the launchers already carry the icon wiring, nothing to do.
    run = open(os.path.join(BOOT, "run-windows.bat"), encoding="ascii").read()
    if "IconLocation" not in run:
        patch_lines("run-windows.bat", run_transform, 4)
    clean = open(os.path.join(BOOT, "remove-shortcuts-windows.bat"), encoding="ascii").read()
    # Idempotency: the v3 marker may already be on a separate line.
    if MARK3 not in clean:
        patch_lines("remove-shortcuts-windows.bat", cleanup_transform, 1)


if __name__ == "__main__":
    main()
