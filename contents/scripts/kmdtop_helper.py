#!/usr/bin/env python3
"""
Backend helper for Konsole Desktop Widget (org.naeru.kmdtop).

Responsibilities:
1. Discover and parse Konsole .profile and .colorscheme files
   (~/.local/share/konsole/ with fallback to /usr/share/konsole/).
2. Execute any configured shell command inside a PTY configured for
   256-color/truecolor ANSI and iTerm2 OSC 1337 inline images.
3. Extract OSC 1337 inline image payloads into data URIs without
   leaking raw base64 into the text output.
4. Render ANSI cursor positioning and SGR sequences through a lightweight
   2D virtual terminal grid into Qt-compatible RichText HTML, supporting
   both Konsole profile color palettes and custom monochrome themes.
"""

from __future__ import annotations

import argparse
import base64
import configparser
import fcntl
import html
import json
import os
import pty
import re
import select
import struct
import subprocess
import sys
import termios
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

USER_KONSOLE_DIR = Path.home() / ".local" / "share" / "konsole"
SYSTEM_KONSOLE_DIR = Path("/usr/share/konsole")
KONSOLERC_PATH = Path.home() / ".config" / "konsolerc"

# Breeze Dark fallback palette if no colorscheme is found or keys are missing
DEFAULT_PALETTE: Dict[str, str] = {
    "foreground": "#fcfcfc",
    "foregroundIntense": "#ffffff",
    "foregroundFaint": "#bdc3c7",
    "background": "#232629",
    "backgroundIntense": "#000000",
    "backgroundFaint": "#31363b",
    "color0": "#232627",
    "color1": "#ed1515",
    "color2": "#11d116",
    "color3": "#f67400",
    "color4": "#1d99f3",
    "color5": "#9b59b6",
    "color6": "#1abc9c",
    "color7": "#fcfcfc",
    "color0Intense": "#7f8c8d",
    "color1Intense": "#c0392b",
    "color2Intense": "#1cdc9a",
    "color3Intense": "#fdbc4b",
    "color4Intense": "#3daee9",
    "color5Intense": "#8e44ad",
    "color6Intense": "#16a085",
    "color7Intense": "#ffffff",
}

DEFAULT_FONT_FAMILY = "Monospace"
DEFAULT_FONT_SIZE = 10


def read_ini(path: Path) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str  # preserve key casing
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            parser.read_file(fh)
    except OSError:
        pass
    return parser


def normalize_hex_color(value: str, fallback: str) -> str:
    parsed = rgb_to_hex(value)
    return parsed if parsed else fallback


def rgb_to_hex(value: str) -> Optional[str]:
    text = value.strip()
    if not text:
        return None
    if text.startswith("#"):
        hex_part = text[1:]
        if len(hex_part) == 3 and all(c in "0123456789abcdefABCDEF" for c in hex_part):
            return "#" + "".join(c * 2 for c in hex_part.lower())
        if len(hex_part) == 6 and all(c in "0123456789abcdefABCDEF" for c in hex_part):
            return f"#{hex_part.lower()}"
        if len(hex_part) == 8 and all(c in "0123456789abcdefABCDEF" for c in hex_part):
            # Qt #AARRGGBB -> #RRGGBB
            return f"#{hex_part[2:].lower()}"
        return None
    parts = [p.strip() for p in text.split(",")]
    if len(parts) >= 3:
        try:
            r = max(0, min(255, int(parts[0])))
            g = max(0, min(255, int(parts[1])))
            b = max(0, min(255, int(parts[2])))
            return f"#{r:02x}{g:02x}{b:02x}"
        except ValueError:
            return None
    return None


def blend_hex(fg_hex: str, bg_hex: str, factor: float = 0.65) -> str:
    """Blend fg_hex toward bg_hex (used for ANSI dim/faint text)."""
    try:
        fr, fg, fb = int(fg_hex[1:3], 16), int(fg_hex[3:5], 16), int(fg_hex[5:7], 16)
        br, bg, bb = int(bg_hex[1:3], 16), int(bg_hex[3:5], 16), int(bg_hex[5:7], 16)
        r = round(fr * factor + br * (1.0 - factor))
        g = round(fg * factor + bg * (1.0 - factor))
        b = round(fb * factor + bb * (1.0 - factor))
        return f"#{r:02x}{g:02x}{b:02x}"
    except Exception:
        return fg_hex


def parse_qt_font(font_str: str) -> Tuple[str, int]:
    """Parse Qt QFont::toString() value like 'Ubuntu Mono,11,-1,5,50,0,0,0,0,0'."""
    if not font_str:
        return DEFAULT_FONT_FAMILY, DEFAULT_FONT_SIZE
    parts = [p.strip() for p in font_str.split(",")]
    family = parts[0] if parts and parts[0] else DEFAULT_FONT_FAMILY
    size = DEFAULT_FONT_SIZE
    if len(parts) >= 2:
        try:
            pt = int(float(parts[1]))
            if pt > 0:
                size = pt
            elif len(parts) >= 3:
                px = int(float(parts[2]))
                if px > 0:
                    size = max(6, round(px * 0.75))
        except ValueError:
            pass
    return family, size


def get_default_konsole_profile_filename() -> Optional[str]:
    if not KONSOLERC_PATH.is_file():
        return None
    ini = read_ini(KONSOLERC_PATH)
    for section in ("Desktop Entry", "Favorite Profiles"):
        if ini.has_option(section, "DefaultProfile"):
            val = ini.get(section, "DefaultProfile").strip()
            if val:
                return val
    return None


def read_profile_with_parent(path: Path, depth: int = 0) -> Tuple[str, str, str, bool]:
    """Read (display_name, font_raw, color_scheme, bold_intense) with Parent= inheritance."""
    ini = read_ini(path)
    display_name = ini.get("General", "Name", fallback="").strip() or path.stem
    font_raw = (
        ini.get("Appearance", "Font", fallback="").strip()
        or ini.get("General", "Font", fallback="").strip()
    )
    color_scheme = (
        ini.get("Appearance", "ColorScheme", fallback="").strip()
        or ini.get("General", "ColorScheme", fallback="").strip()
    )
    has_bold_intense = ini.has_option("Appearance", "BoldIntense")
    bold_intense_raw = (
        ini.get("Appearance", "BoldIntense", fallback="true").strip().lower()
    )
    bold_intense = bold_intense_raw not in ("false", "0", "no")

    parent = ini.get("General", "Parent", fallback="").strip()
    if (
        depth < 4
        and parent
        and parent != "FALLBACK/"
        and (not font_raw or not color_scheme or not has_bold_intense)
    ):
        for directory in (USER_KONSOLE_DIR, SYSTEM_KONSOLE_DIR):
            parent_path = directory / parent
            if parent_path.is_file() and parent_path != path:
                _, p_font, p_scheme, p_bold = read_profile_with_parent(
                    parent_path, depth + 1
                )
                if not font_raw:
                    font_raw = p_font
                if not color_scheme:
                    color_scheme = p_scheme
                if not has_bold_intense:
                    bold_intense = p_bold
                break

    return display_name, font_raw, color_scheme, bold_intense


def discover_profiles() -> List[Dict[str, object]]:
    """List Konsole profiles from ~/.local/share/konsole/ with /usr/share/konsole/ fallback."""
    seen_stems: set[str] = set()
    profiles: List[Dict[str, object]] = []
    default_file = get_default_konsole_profile_filename()

    search_dirs = [
        (USER_KONSOLE_DIR, "user"),
        (SYSTEM_KONSOLE_DIR, "system"),
    ]

    for directory, source in search_dirs:
        if not directory.is_dir():
            continue
        try:
            entries = sorted(directory.glob("*.profile"), key=lambda p: p.name.lower())
        except OSError:
            continue

        for path in entries:
            stem_key = path.stem.lower()
            if stem_key in seen_stems:
                continue
            seen_stems.add(stem_key)

            display_name, font_raw, color_scheme, bold_intense = (
                read_profile_with_parent(path)
            )
            font_family, font_size = parse_qt_font(font_raw)

            profiles.append(
                {
                    "id": path.stem,
                    "filename": path.name,
                    "name": display_name,
                    "source": source,
                    "path": str(path),
                    "fontFamily": font_family,
                    "fontSize": font_size,
                    "colorScheme": color_scheme,
                    "boldIntense": bold_intense,
                    "isDefault": bool(default_file and path.name == default_file),
                }
            )

    return profiles


def find_colorscheme_path(scheme_name: str) -> Optional[Path]:
    if not scheme_name:
        return None
    target_names = [
        f"{scheme_name}.colorscheme",
        scheme_name,
    ]
    for directory in (USER_KONSOLE_DIR, SYSTEM_KONSOLE_DIR):
        if not directory.is_dir():
            continue
        for candidate in target_names:
            path = directory / candidate
            if path.is_file():
                return path
        lower_target = scheme_name.lower()
        try:
            for path in directory.glob("*.colorscheme"):
                if path.stem.lower() == lower_target:
                    return path
        except OSError:
            continue
    return None


def load_colorscheme(scheme_name: str) -> Tuple[Dict[str, str], float]:
    palette = dict(DEFAULT_PALETTE)
    opacity = 1.0

    path = find_colorscheme_path(scheme_name)
    if path is None:
        return palette, opacity

    ini = read_ini(path)
    key_map = {
        "Foreground": "foreground",
        "ForegroundIntense": "foregroundIntense",
        "ForegroundFaint": "foregroundFaint",
        "Background": "background",
        "BackgroundIntense": "backgroundIntense",
        "BackgroundFaint": "backgroundFaint",
    }
    for i in range(8):
        key_map[f"Color{i}"] = f"color{i}"
        key_map[f"Color{i}Intense"] = f"color{i}Intense"

    for section, out_key in key_map.items():
        if ini.has_option(section, "Color"):
            parsed = rgb_to_hex(ini.get(section, "Color"))
            if parsed:
                palette[out_key] = parsed

    if ini.has_option("General", "Opacity"):
        try:
            val = float(ini.get("General", "Opacity").strip())
            opacity = max(0.0, min(1.0, val))
        except ValueError:
            pass

    return palette, opacity


def resolve_profile(requested_name: str) -> Dict[str, object]:
    profiles = discover_profiles()
    chosen: Optional[Dict[str, object]] = None

    if requested_name:
        req_lower = requested_name.strip().lower()
        for prof in profiles:
            if (
                str(prof["id"]).lower() == req_lower
                or str(prof["name"]).lower() == req_lower
                or str(prof["filename"]).lower() == req_lower
            ):
                chosen = prof
                break

    if chosen is None and profiles:
        for prof in profiles:
            if prof.get("isDefault"):
                chosen = prof
                break
        if chosen is None:
            chosen = profiles[0]

    if chosen is None:
        palette, opacity = load_colorscheme("")
        return {
            "id": "",
            "name": "Default",
            "fontFamily": DEFAULT_FONT_FAMILY,
            "fontSize": DEFAULT_FONT_SIZE,
            "colorScheme": "",
            "boldIntense": True,
            "opacity": opacity,
            "palette": palette,
        }

    palette, opacity = load_colorscheme(str(chosen.get("colorScheme", "")))
    return {
        "id": chosen["id"],
        "name": chosen["name"],
        "fontFamily": chosen["fontFamily"],
        "fontSize": chosen["fontSize"],
        "colorScheme": chosen["colorScheme"],
        "boldIntense": chosen["boldIntense"],
        "opacity": opacity,
        "palette": palette,
    }


def run_command_pty(
    command: str, cols: int = 120, rows: int = 60, timeout: float = 15.0
) -> Tuple[str, int]:
    """Run any shell command inside a PTY so CLI tools emit ANSI colors and OSC 1337 images cleanly."""
    cols = max(20, min(400, cols))
    rows = max(10, min(200, rows))
    master_fd, slave_fd = pty.openpty()

    # Configure window size (rows, cols, xpix, ypix)
    xpix = cols * 8
    ypix = rows * 18
    fcntl.ioctl(
        slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, xpix, ypix)
    )

    # Disable echo so terminal query replies don't leak into output
    try:
        attrs = termios.tcgetattr(slave_fd)
        attrs[3] &= ~termios.ECHO
        termios.tcsetattr(slave_fd, termios.TCSANOW, attrs)
    except termios.error:
        pass

    def _setup_ctty() -> None:
        os.setsid()
        try:
            fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)
        except OSError:
            pass

    env = os.environ.copy()
    env.update(
        {
            "TERM": "xterm-256color",
            "COLORTERM": "truecolor",
            "TERM_PROGRAM": "iTerm.app",
            "CLICOLOR": "1",
            "CLICOLOR_FORCE": "1",
            "FORCE_COLOR": "1",
            "COLUMNS": str(cols),
            "LINES": str(rows),
        }
    )

    shell = "/bin/bash" if os.path.isfile("/bin/bash") else (env.get("SHELL") or "/bin/sh")
    if not os.path.isfile(shell):
        shell = "/bin/sh"

    # Set argv[0] to "Konsole Desktop Widget" and keep the shell in the process tree
    # (preventing single-command exec optimization) so tools like fastfetch report
    # "Shell: Konsole Desktop Widget" instead of "kmdtop_helper.py".
    shell_label = "Konsole Desktop Widget"
    proc = subprocess.Popen(
        [shell_label, "-c", 'eval "$1"; __kmdtop_rc=$?; exit $__kmdtop_rc', shell_label, command],
        executable=shell,
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        env=env,
        preexec_fn=_setup_ctty,
        close_fds=True,
    )
    os.close(slave_fd)

    chunks: List[bytes] = []
    deadline = time.monotonic() + timeout

    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                proc.kill()
                chunks.append(b"\n[Command timed out]")
                break

            wait_time = min(0.15, remaining)
            readable, _, _ = select.select([master_fd], [], [], wait_time)
            if not readable:
                if proc.poll() is not None:
                    break
                continue

            try:
                data = os.read(master_fd, 65536)
            except OSError:
                break

            if not data:
                break

            chunks.append(data)

            # Reply to standard terminal capability/cursor queries if a CLI tool asks
            if b"\x1b[6n" in data:
                try:
                    os.write(master_fd, b"\x1b[15;25R")
                except OSError:
                    pass
            if b"\x1b[14t" in data:
                try:
                    os.write(master_fd, f"\x1b[4;{ypix};{xpix}t".encode("ascii"))
                except OSError:
                    pass
            if b"\x1b[16t" in data:
                try:
                    os.write(master_fd, b"\x1b[6;18;8t")
                except OSError:
                    pass
            if b"\x1b[18t" in data:
                try:
                    os.write(master_fd, f"\x1b[8;{rows};{cols}t".encode("ascii"))
                except OSError:
                    pass
    finally:
        try:
            os.close(master_fd)
        except OSError:
            pass

    try:
        returncode = proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        returncode = -1

    raw_text = b"".join(chunks).decode("utf-8", errors="replace")
    return raw_text, returncode


OSC_1337_RE = re.compile(
    r"\x1b\]1337;File=([^:\x07\x1b]*):([A-Za-z0-9+/=\r\n \t]+?)(?:\x07|\x1b\\)"
)


def sniff_image_mime(raw_bytes: bytes) -> str:
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw_bytes.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if raw_bytes.startswith(b"RIFF") and raw_bytes[8:12] == b"WEBP":
        return "image/webp"
    if raw_bytes.startswith(b"BM"):
        return "image/bmp"
    head = raw_bytes[:256].lstrip()
    if head.startswith(b"<svg") or b"<svg" in head:
        return "image/svg+xml"
    return "image/png"


def extract_osc1337_images(text: str) -> Tuple[str, List[Dict[str, object]]]:
    """Strip OSC 1337 inline image sequences and decode payloads into data URIs."""
    images: List[Dict[str, object]] = []

    def _replace(match: re.Match[str]) -> str:
        params_raw = match.group(1)
        b64_raw = re.sub(r"\s+", "", match.group(2))
        params: Dict[str, str] = {}
        for item in params_raw.split(";"):
            if "=" in item:
                k, v = item.split("=", 1)
                params[k.strip()] = v.strip()

        try:
            decoded = base64.b64decode(b64_raw, validate=False)
            if decoded:
                mime = sniff_image_mime(decoded)
                clean_b64 = base64.b64encode(decoded).decode("ascii")
                images.append(
                    {
                        "dataUri": f"data:{mime};base64,{clean_b64}",
                        "mime": mime,
                        "width": params.get("width", ""),
                        "height": params.get("height", ""),
                    }
                )
        except Exception:
            pass
        return ""

    cleaned = OSC_1337_RE.sub(_replace, text)
    return cleaned, images


def xterm_256_color(index: int, palette: Dict[str, str]) -> str:
    if 0 <= index <= 7:
        return palette[f"color{index}"]
    if 8 <= index <= 15:
        return palette[f"color{index - 8}Intense"]
    if 16 <= index <= 231:
        idx = index - 16
        r_i = idx // 36
        g_i = (idx % 36) // 6
        b_i = idx % 6
        levels = (0, 95, 135, 175, 215, 255)
        return f"#{levels[r_i]:02x}{levels[g_i]:02x}{levels[b_i]:02x}"
    if 232 <= index <= 255:
        v = 8 + (index - 232) * 10
        return f"#{v:02x}{v:02x}{v:02x}"
    return palette["foreground"]


@dataclass(frozen=True)
class CellStyle:
    fg: Optional[str] = None
    bg: Optional[str] = None
    fg_ansi_idx: Optional[int] = None
    bold: bool = False
    dim: bool = False
    italic: bool = False
    underline: bool = False
    strikethrough: bool = False
    inverse: bool = False


def apply_sgr(
    style: CellStyle, params: List[int], palette: Dict[str, str]
) -> CellStyle:
    if not params:
        return CellStyle()

    fg = style.fg
    bg = style.bg
    fg_ansi_idx = style.fg_ansi_idx
    bold = style.bold
    dim = style.dim
    italic = style.italic
    underline = style.underline
    strikethrough = style.strikethrough
    inverse = style.inverse

    i = 0
    n = len(params)
    while i < n:
        code = params[i]
        if code == 0:
            fg = None
            bg = None
            fg_ansi_idx = None
            bold = dim = italic = underline = strikethrough = inverse = False
        elif code == 1:
            bold = True
        elif code == 2:
            dim = True
        elif code == 3:
            italic = True
        elif code == 4:
            underline = True
        elif code == 7:
            inverse = True
        elif code == 9:
            strikethrough = True
        elif code == 22:
            bold = False
            dim = False
        elif code == 23:
            italic = False
        elif code == 24:
            underline = False
        elif code == 27:
            inverse = False
        elif code == 29:
            strikethrough = False
        elif 30 <= code <= 37:
            fg_ansi_idx = code - 30
            fg = palette[f"color{fg_ansi_idx}"]
        elif code == 39:
            fg = None
            fg_ansi_idx = None
        elif 40 <= code <= 47:
            bg = palette[f"color{code - 40}"]
        elif code == 49:
            bg = None
        elif 90 <= code <= 97:
            fg_ansi_idx = None
            fg = palette[f"color{code - 90}Intense"]
        elif 100 <= code <= 107:
            bg = palette[f"color{code - 100}Intense"]
        elif code in (38, 48):
            is_fg = code == 38
            if i + 1 < n:
                mode = params[i + 1]
                if mode == 5 and i + 2 < n:
                    color = xterm_256_color(params[i + 2], palette)
                    if is_fg:
                        fg = color
                        fg_ansi_idx = None
                    else:
                        bg = color
                    i += 2
                elif mode == 2 and i + 4 < n:
                    r = max(0, min(255, params[i + 2]))
                    g = max(0, min(255, params[i + 3]))
                    b = max(0, min(255, params[i + 4]))
                    color = f"#{r:02x}{g:02x}{b:02x}"
                    if is_fg:
                        fg = color
                        fg_ansi_idx = None
                    else:
                        bg = color
                    i += 4
        i += 1

    return CellStyle(
        fg=fg,
        bg=bg,
        fg_ansi_idx=fg_ansi_idx,
        bold=bold,
        dim=dim,
        italic=italic,
        underline=underline,
        strikethrough=strikethrough,
        inverse=inverse,
    )


def parse_csi_params(param_str: str) -> List[int]:
    if not param_str:
        return []
    if ":" in param_str and ";" not in param_str:
        tokens = param_str.split(":")
        if len(tokens) >= 6 and tokens[0] in ("38", "48") and tokens[1] == "2":
            tokens = [tokens[0], tokens[1], tokens[3], tokens[4], tokens[5]]
    else:
        tokens = param_str.replace(":", ";").split(";")
    out: List[int] = []
    for tok in tokens:
        tok = tok.strip()
        if not tok:
            out.append(0)
        else:
            try:
                out.append(int(tok))
            except ValueError:
                out.append(0)
    return out


TOKEN_RE = re.compile(
    r"(?P<csi>\x1b\[[0-?]*[ -/]*[@-~])"
    r"|(?P<osc>\x1b\][^\x07\x1b]*(?:\x07|\x1b\\))"
    r"|(?P<esc2>\x1b[@-Z\\-_]|\x1b[()#][0-9A-Za-z])"
    r"|(?P<ctrl>[\r\n\t\b])"
    r"|(?P<text>[^\x1b\r\n\t\b]+)"
)


def render_ansi_to_html(
    text: str,
    palette: Dict[str, str],
    bold_intense: bool = True,
    dedent_shared_margin: bool = False,
    monochrome: bool = False,
) -> Tuple[str, str, str]:
    """
    Interpret ANSI CSI cursor positioning & SGR codes on a virtual 2D grid,
    returning (rich_html, plain_text).
    """
    default_style = CellStyle()
    grid: List[List[Tuple[str, CellStyle]]] = [[]]
    row = 0
    col = 0
    style = default_style

    def ensure_row(r: int) -> None:
        while len(grid) <= r:
            grid.append([])

    def put_char(ch: str) -> None:
        nonlocal col
        ensure_row(row)
        line = grid[row]
        while len(line) <= col:
            line.append((" ", default_style))
        line[col] = (ch, style)
        width = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        col += 1
        if width == 2:
            while len(line) <= col:
                line.append((" ", default_style))
            line[col] = ("", style)  # continuation cell for wide character
            col += 1

    for match in TOKEN_RE.finditer(text):
        kind = match.lastgroup
        val = match.group()

        if kind == "text":
            for ch in val:
                if ord(ch) < 32:
                    continue
                put_char(ch)
        elif kind == "ctrl":
            if val == "\r":
                col = 0
            elif val == "\n":
                row += 1
                col = 0
                ensure_row(row)
            elif val == "\t":
                next_tab = ((col // 8) + 1) * 8
                while col < next_tab:
                    put_char(" ")
            elif val == "\b":
                col = max(0, col - 1)
        elif kind == "csi":
            final = val[-1]
            body = val[2:-1]
            if body.startswith(("?", ">", "<", "=")):
                continue
            params = parse_csi_params(body)

            if final == "m":
                style = apply_sgr(style, params, palette)
            elif final == "A":  # CUU: cursor up
                n = params[0] if params and params[0] > 0 else 1
                row = max(0, row - n)
            elif final == "B":  # CUD: cursor down
                n = params[0] if params and params[0] > 0 else 1
                row += n
                ensure_row(row)
            elif final == "C":  # CUF: cursor forward
                n = params[0] if params and params[0] > 0 else 1
                col += n
            elif final == "D":  # CUB: cursor back
                n = params[0] if params and params[0] > 0 else 1
                col = max(0, col - n)
            elif final == "E":  # CNL: next line
                n = params[0] if params and params[0] > 0 else 1
                row += n
                col = 0
                ensure_row(row)
            elif final == "F":  # CPL: previous line
                n = params[0] if params and params[0] > 0 else 1
                row = max(0, row - n)
                col = 0
            elif final == "G":  # CHA: cursor horizontal absolute (1-based)
                target = params[0] if params and params[0] > 0 else 1
                col = max(0, target - 1)
            elif final == "d":  # VPA: vertical position absolute (1-based)
                target = params[0] if params and params[0] > 0 else 1
                row = max(0, target - 1)
                ensure_row(row)
            elif final in ("H", "f"):  # CUP: cursor position (1-based row;col)
                r_target = params[0] if len(params) >= 1 and params[0] > 0 else 1
                c_target = params[1] if len(params) >= 2 and params[1] > 0 else 1
                row = max(0, r_target - 1)
                col = max(0, c_target - 1)
                ensure_row(row)
            elif final == "X":  # ECH: erase characters
                n = params[0] if params and params[0] > 0 else 1
                ensure_row(row)
                line = grid[row]
                for idx in range(col, min(col + n, len(line))):
                    line[idx] = (" ", default_style)
            elif final == "P":  # DCH: delete characters
                n = params[0] if params and params[0] > 0 else 1
                ensure_row(row)
                del grid[row][col : col + n]
            elif final == "K":  # EL: erase in line
                mode = params[0] if params else 0
                ensure_row(row)
                line = grid[row]
                if mode == 0:
                    del line[col:]
                elif mode == 1:
                    for idx in range(min(col + 1, len(line))):
                        line[idx] = (" ", default_style)
                elif mode == 2:
                    line.clear()
            elif final == "J":  # ED: erase in display
                mode = params[0] if params else 0
                if mode in (2, 3):
                    grid = [[]]
                    row = 0
                    col = 0
                elif mode == 0:
                    ensure_row(row)
                    del grid[row][col:]
                    del grid[row + 1 :]
        elif kind in ("osc", "esc2"):
            continue

    # Trim trailing whitespace cells (keeping colored background spaces intact in color mode)
    trimmed_rows: List[List[Tuple[str, CellStyle]]] = []
    for line in grid:
        end = len(line)
        while end > 0:
            ch, st = line[end - 1]
            has_visible_bg = (not monochrome and st.bg is not None) or st.inverse
            if ch == " " and not has_visible_bg and not st.underline:
                end -= 1
            else:
                break
        trimmed_rows.append(line[:end])

    while trimmed_rows and not trimmed_rows[0]:
        trimmed_rows.pop(0)
    while trimmed_rows and not trimmed_rows[-1]:
        trimmed_rows.pop()

    # If an inline image was extracted and text was shifted right to make room for it,
    # strip the shared left blank gutter (>= 4 spaces) so text sits cleanly next to Image.
    if dedent_shared_margin and trimmed_rows:
        min_indent: Optional[int] = None
        for line in trimmed_rows:
            if not line:
                continue
            indent = 0
            while indent < len(line):
                ch, st = line[indent]
                has_visible_bg = (not monochrome and st.bg is not None) or st.inverse
                if ch == " " and not has_visible_bg and not st.underline:
                    indent += 1
                else:
                    break
            if indent < len(line):
                if min_indent is None or indent < min_indent:
                    min_indent = indent
        if min_indent is not None and min_indent >= 4:
            trimmed_rows = [
                line[min_indent:] if len(line) >= min_indent else []
                for line in trimmed_rows
            ]

    def resolve_css(st: CellStyle) -> str:
        if monochrome:
            fg: Optional[str] = None
            bg: Optional[str] = None
            if st.dim:
                fg = blend_hex(palette["foreground"], palette["background"], 0.65)
            if st.inverse:
                fg = palette["background"]
                bg = palette["foreground"]
        else:
            fg = st.fg
            bg = st.bg

            if bold_intense and st.bold and st.fg_ansi_idx is not None:
                fg = palette[f"color{st.fg_ansi_idx}Intense"]
            elif st.bold and fg is None and palette.get("foregroundIntense"):
                fg = palette["foregroundIntense"]

            if st.dim:
                base_fg = fg if fg is not None else palette["foreground"]
                fg = blend_hex(base_fg, palette["background"], 0.65)

            if st.inverse:
                eff_fg = bg if bg is not None else palette["background"]
                eff_bg = fg if fg is not None else palette["foreground"]
                fg, bg = eff_fg, eff_bg

        props: List[str] = []
        if fg is not None:
            props.append(f"color:{fg}")
        if bg is not None:
            props.append(f"background-color:{bg}")
        if st.bold:
            props.append("font-weight:bold")
        if st.italic:
            props.append("font-style:italic")

        decorations: List[str] = []
        if st.underline:
            decorations.append("underline")
        if st.strikethrough:
            decorations.append("line-through")
        if decorations:
            props.append(f"text-decoration:{' '.join(decorations)}")

        return ";".join(props)

    html_lines: List[str] = []
    plain_lines: List[str] = []

    for line in trimmed_rows:
        line_html_parts: List[str] = []
        line_plain_parts: List[str] = []

        run_css: Optional[str] = None
        run_chars: List[str] = []

        def flush_run() -> None:
            if not run_chars:
                return
            escaped = html.escape("".join(run_chars), quote=False)
            if run_css:
                line_html_parts.append(f'<span style="{run_css}">{escaped}</span>')
            else:
                line_html_parts.append(escaped)
            run_chars.clear()

        for ch, st in line:
            if ch == "":
                continue
            line_plain_parts.append(ch)
            css = resolve_css(st)
            if css != run_css:
                flush_run()
                run_css = css
            run_chars.append(ch)
        flush_run()

        html_lines.append("".join(line_html_parts))
        plain_lines.append("".join(line_plain_parts))

    # Emit inner HTML lines (no <pre>, because Qt's QTextHtmlParser forces <pre>
    # to the system fixed monospace font and ignores custom font-family).
    rich_body_html = "\n".join(html_lines)
    rich_html = '<div style="margin:0; white-space:pre;">' + rich_body_html + "</div>"
    plain_text = "\n".join(plain_lines)
    return rich_html, rich_body_html, plain_text


def main() -> int:
    parser = argparse.ArgumentParser(description="Konsole Desktop Widget helper")
    parser.add_argument(
        "--list-profiles",
        action="store_true",
        help="List available Konsole profiles as JSON",
    )
    parser.add_argument(
        "--run",
        action="store_true",
        help="Run a shell command and return styled output JSON",
    )
    parser.add_argument("--cmd", default="fastfetch", help="Shell command to execute")
    parser.add_argument(
        "--profile", default="", help="Konsole profile name or filename stem"
    )
    parser.add_argument(
        "--color-mode",
        choices=("profile", "monochrome"),
        default="profile",
        help="Color theme mode",
    )
    parser.add_argument(
        "--mono-fg", default="#fcfcfc", help="Monochrome foreground hex color"
    )
    parser.add_argument(
        "--mono-bg", default="#1e1e1e", help="Monochrome background hex color"
    )
    parser.add_argument("--payload-b64", default="", help="Base64-encoded JSON payload")
    parser.add_argument(
        "--cols", type=int, default=120, help="Virtual terminal width in columns"
    )
    parser.add_argument(
        "--rows", type=int, default=60, help="Virtual terminal height in rows"
    )
    args = parser.parse_args()

    if args.list_profiles:
        profiles = discover_profiles()
        print(json.dumps({"profiles": profiles}, ensure_ascii=False))
        return 0

    if args.run:
        cmd = args.cmd
        profile_name = args.profile
        color_mode = args.color_mode
        mono_fg = args.mono_fg
        mono_bg = args.mono_bg
        cols = args.cols
        rows = args.rows

        if args.payload_b64:
            try:
                payload = json.loads(base64.b64decode(args.payload_b64).decode("utf-8"))
                cmd = str(payload.get("cmd", cmd))
                profile_name = str(payload.get("profile", profile_name))
                color_mode = str(payload.get("colorMode", color_mode))
                mono_fg = str(payload.get("monoFg", mono_fg))
                mono_bg = str(payload.get("monoBg", mono_bg))
                cols = int(payload.get("cols", cols))
                rows = int(payload.get("rows", rows))
            except Exception as exc:
                print(json.dumps({"error": f"Invalid payload: {exc}"}))
                return 0

        cmd = cmd.strip()
        if not cmd:
            cmd = "fastfetch"

        is_monochrome = color_mode.strip().lower() == "monochrome"
        profile = resolve_profile(profile_name)
        palette = dict(profile["palette"])

        if is_monochrome:
            palette["foreground"] = normalize_hex_color(mono_fg, "#fcfcfc")
            palette["background"] = normalize_hex_color(mono_bg, "#1e1e1e")

        try:
            raw_output, returncode = run_command_pty(cmd, cols=cols, rows=rows)
        except Exception as exc:
            err_color = palette["foreground"] if is_monochrome else palette["color1"]
            print(
                json.dumps(
                    {
                        "profile": {
                            "id": profile["id"],
                            "name": profile["name"],
                            "fontFamily": profile["fontFamily"],
                            "fontSize": profile["fontSize"],
                            "colorScheme": profile["colorScheme"],
                            "opacity": profile["opacity"],
                            "foreground": palette["foreground"],
                            "background": palette["background"],
                        },
                        "imageDataUri": "",
                        "richHtml": f'<div style="margin:0; white-space:pre; color:{err_color};">{html.escape(str(exc))}</div>',
                        "richBodyHtml": f'<span style="color:{err_color};">{html.escape(str(exc))}</span>',
                        "plainText": str(exc),
                        "exitCode": -1,
                        "error": str(exc),
                    },
                    ensure_ascii=False,
                )
            )
            return 0

        cleaned_text, images = extract_osc1337_images(raw_output)
        image_uri = str(images[0]["dataUri"]) if images else ""
        rich_html, rich_body_html, plain_text = render_ansi_to_html(
            cleaned_text,
            palette=palette,
            bold_intense=bool(profile.get("boldIntense", True)),
            dedent_shared_margin=bool(images),
            monochrome=is_monochrome,
        )

        result = {
            "profile": {
                "id": profile["id"],
                "name": profile["name"],
                "fontFamily": profile["fontFamily"],
                "fontSize": profile["fontSize"],
                "colorScheme": profile["colorScheme"],
                "opacity": profile["opacity"],
                "foreground": palette["foreground"],
                "background": palette["background"],
            },
            "imageDataUri": image_uri,
            "richHtml": rich_html,
            "richBodyHtml": rich_body_html,
            "plainText": plain_text,
            "exitCode": returncode,
            "error": "",
        }
        print(json.dumps(result, ensure_ascii=False))
        return 0

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
