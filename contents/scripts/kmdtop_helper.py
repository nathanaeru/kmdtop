#!/usr/bin/env python3
"""
Backend helper for Konsole Desktop Widget (org.naeru.kmdtop).

Responsibilities:
1. Discover and parse Konsole .profile and .colorscheme files
   (~/.local/share/konsole/ with fallback to /usr/share/konsole/).
2. Execute any configured shell command inside a PTY configured for
   256-color/truecolor ANSI and iTerm2 OSC 1337 inline images.
3. Support both:
   - One-shot polling mode (--run) for commands refreshed on a timer.
   - Continuous live-streaming mode (--start-stream / --stream-daemon)
     for persistent TUI and streaming apps (htop, btop, top, tail -f,
     watch, ping, etc.) using an ephemeral localhost HTTP long-poll API
     with automatic resize (SIGWINCH) and orphan watchdog cleanup.
4. Render ANSI/VT100 cursor positioning, BCE background fills, alternate
   screen buffers, DEC line-drawing graphics, SGR styling, and OSC 1337
   inline images into Qt-compatible RichText HTML.
"""

from __future__ import annotations

import argparse
import base64
import codecs
import configparser
import fcntl
import html
import http.server
import json
import os
import pty
import re
import secrets
import select
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
import unicodedata
import urllib.parse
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

# DEC Special Graphics character set (active after ESC ( 0)
DEC_SPECIAL_GRAPHICS: Dict[str, str] = {
    "`": "◆",
    "a": "▒",
    "f": "°",
    "g": "±",
    "j": "┘",
    "k": "┐",
    "l": "┌",
    "m": "└",
    "n": "┼",
    "o": "⎺",
    "p": "⎻",
    "q": "─",
    "r": "⎼",
    "s": "⎽",
    "t": "├",
    "u": "┤",
    "v": "┴",
    "w": "┬",
    "x": "│",
    "y": "≤",
    "z": "≥",
    "{": "π",
    "|": "≠",
    "}": "£",
    "~": "·",
}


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


def spawn_pty_process(
    command: str, cols: int, rows: int
) -> Tuple[int, subprocess.Popen[bytes]]:
    """Spawn command inside a configured PTY and return (master_fd, proc)."""
    cols = max(20, min(400, cols))
    rows = max(5, min(200, rows))
    master_fd, slave_fd = pty.openpty()

    xpix = cols * 8
    ypix = rows * 18
    fcntl.ioctl(
        slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, xpix, ypix)
    )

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

    shell = (
        "/bin/bash" if os.path.isfile("/bin/bash") else (env.get("SHELL") or "/bin/sh")
    )
    if not os.path.isfile(shell):
        shell = "/bin/sh"

    # Set argv[0] to "Konsole Desktop Widget" and keep the shell in the process tree
    # (preventing single-command exec optimization) so tools like fastfetch report
    # "Shell: Konsole Desktop Widget" instead of "kmdtop_helper.py".
    shell_label = "Konsole Desktop Widget"
    proc = subprocess.Popen(
        [
            shell_label,
            "-c",
            'eval "$1"; __kmdtop_rc=$?; exit $__kmdtop_rc',
            shell_label,
            command,
        ],
        executable=shell,
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
        env=env,
        preexec_fn=_setup_ctty,
        close_fds=True,
    )
    os.close(slave_fd)
    return master_fd, proc


def reply_terminal_queries(master_fd: int, data: bytes, cols: int, rows: int) -> None:
    xpix = cols * 8
    ypix = rows * 18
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


def terminate_process_group(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=0.4)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        pgid = os.getpgid(proc.pid)
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        pass


def run_command_pty(
    command: str, cols: int = 120, rows: int = 60, timeout: float = 15.0
) -> Tuple[str, int]:
    """Run a one-shot shell command inside a PTY."""
    master_fd, proc = spawn_pty_process(command, cols=cols, rows=rows)
    chunks: List[bytes] = []
    deadline = time.monotonic() + timeout

    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                terminate_process_group(proc)
                chunks.append(
                    b"\n[Command timed out - set Polling rate to 0 for live TUI/streaming apps]"
                )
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
            reply_terminal_queries(master_fd, data, cols, rows)
    finally:
        try:
            os.close(master_fd)
        except OSError:
            pass

    try:
        returncode = proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        terminate_process_group(proc)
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
    r"|(?P<charset>\x1b[()][0-9A-Za-z])"
    r"|(?P<esc2>\x1b[@-Z\\-_78=>])"
    r"|(?P<ctrl>[\r\n\t\b])"
    r"|(?P<text>[^\x1b\r\n\t\b]+)"
)


def split_incomplete_escape(buf: str) -> Tuple[str, str]:
    """
    If buf ends with an incomplete ANSI CSI/OSC/ESC sequence (split across
    PTY reads), return (complete_prefix, incomplete_tail).
    """
    last_esc = buf.rfind("\x1b")
    if last_esc == -1:
        return buf, ""
    tail = buf[last_esc:]
    if len(tail) == 1:
        return buf[:last_esc], tail
    second = tail[1]
    if second == "[":
        # CSI ends with a byte in 0x40..0x7E
        for idx in range(2, len(tail)):
            if 0x40 <= ord(tail[idx]) <= 0x7E:
                return buf, ""
        return buf[:last_esc], tail
    if second == "]":
        # OSC ends with BEL (\x07) or ST (\x1b\\)
        if "\x07" in tail or "\x1b\\" in tail[2:]:
            return buf, ""
        # Safety cap against malformed unterminated OSC
        if len(tail) > 8 * 1024 * 1024:
            return buf, ""
        return buf[:last_esc], tail
    if second in ("(", ")"):
        if len(tail) < 3:
            return buf[:last_esc], tail
        return buf, ""
    return buf, ""


class VirtualTerminal:
    """
    Stateful VT100/xterm virtual terminal supporting both one-shot CLI tools
    and persistent full-screen TUI apps (htop, btop, top, watch, tail -f, etc.).
    """

    def __init__(
        self,
        cols: int,
        rows: int,
        palette: Dict[str, str],
        bold_intense: bool = True,
        monochrome: bool = False,
        stream_viewport: bool = False,
    ) -> None:
        self.cols = max(20, min(400, cols))
        self.rows = max(5, min(200, rows))
        self.palette = palette
        self.bold_intense = bold_intense
        self.monochrome = monochrome
        self.stream_viewport = stream_viewport

        self.default_style = CellStyle()
        self.grid: List[List[Tuple[str, CellStyle]]] = [[]]
        self.saved_main_grid: Optional[List[List[Tuple[str, CellStyle]]]] = None
        self.saved_main_cursor: Tuple[int, int] = (0, 0)
        self.in_alt_screen = False

        self.row = 0
        self.col = 0
        self.saved_cursor: Tuple[int, int] = (0, 0)
        self.scroll_top = 0
        self.scroll_bottom = self.rows - 1
        self.style = self.default_style
        self.dec_graphics = False
        self.last_char = " "

        self.pending_tail = ""
        self.image_data_uri = ""
        self.has_image = False

    def resize(self, cols: int, rows: int) -> None:
        self.cols = max(20, min(400, cols))
        self.rows = max(5, min(200, rows))
        self.scroll_top = 0
        self.scroll_bottom = self.rows - 1
        if self.in_alt_screen:
            while len(self.grid) < self.rows:
                self.grid.append([])
            if len(self.grid) > self.rows:
                self.grid = self.grid[: self.rows]
            self.row = min(self.row, self.rows - 1)
            self.col = min(self.col, self.cols - 1)

    def _erase_style(self) -> CellStyle:
        # BCE (Background Color Erase): preserve current background color on erase ops
        if self.style.bg is not None:
            return CellStyle(bg=self.style.bg)
        return self.default_style

    def _ensure_row(self, r: int) -> None:
        while len(self.grid) <= r:
            self.grid.append([])

    def _scroll_region_up(self, count: int = 1) -> None:
        top = max(0, self.scroll_top)
        bottom = min(self.rows - 1, self.scroll_bottom)
        self._ensure_row(bottom)
        for _ in range(max(1, count)):
            if top <= bottom < len(self.grid):
                del self.grid[top]
                self.grid.insert(bottom, [])

    def _scroll_region_down(self, count: int = 1) -> None:
        top = max(0, self.scroll_top)
        bottom = min(self.rows - 1, self.scroll_bottom)
        self._ensure_row(bottom)
        for _ in range(max(1, count)):
            if top <= bottom < len(self.grid):
                del self.grid[bottom]
                self.grid.insert(top, [])

    def _newline(self) -> None:
        if self.in_alt_screen:
            if self.row == self.scroll_bottom:
                self._scroll_region_up(1)
            else:
                self.row = min(self.rows - 1, self.row + 1)
            self._ensure_row(self.row)
        else:
            self.row += 1
            self._ensure_row(self.row)
            if self.stream_viewport and len(self.grid) > self.rows:
                overflow = len(self.grid) - self.rows
                del self.grid[:overflow]
                self.row = max(0, self.row - overflow)

    def _put_char(self, ch: str) -> None:
        if self.dec_graphics and ch in DEC_SPECIAL_GRAPHICS:
            ch = DEC_SPECIAL_GRAPHICS[ch]
        self.last_char = ch

        if self.in_alt_screen and self.col >= self.cols:
            # Clamp to last column on alt screen (matches ncurses/htop behavior)
            self.col = self.cols - 1

        self._ensure_row(self.row)
        line = self.grid[self.row]
        while len(line) <= self.col:
            line.append((" ", self.default_style))
        line[self.col] = (ch, self.style)

        width = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        self.col += 1
        if width == 2:
            if not self.in_alt_screen or self.col < self.cols:
                while len(line) <= self.col:
                    line.append((" ", self.default_style))
                line[self.col] = ("", self.style)
                self.col += 1

    def _enter_alt_screen(self) -> None:
        if not self.in_alt_screen:
            self.saved_main_grid = self.grid
            self.saved_main_cursor = (self.row, self.col)
            self.in_alt_screen = True
            self.grid = [[] for _ in range(self.rows)]
            self.row = 0
            self.col = 0
            self.scroll_top = 0
            self.scroll_bottom = self.rows - 1

    def _leave_alt_screen(self) -> None:
        if self.in_alt_screen:
            self.in_alt_screen = False
            if self.saved_main_grid is not None:
                self.grid = self.saved_main_grid
                self.saved_main_grid = None
                self.row, self.col = self.saved_main_cursor
            self.scroll_top = 0
            self.scroll_bottom = self.rows - 1

    def feed(self, chunk: str) -> None:
        data = self.pending_tail + chunk
        complete, self.pending_tail = split_incomplete_escape(data)
        if not complete:
            return

        cleaned, images = extract_osc1337_images(complete)
        if images:
            self.image_data_uri = str(images[-1]["dataUri"])
            self.has_image = True

        for match in TOKEN_RE.finditer(cleaned):
            kind = match.lastgroup
            val = match.group()

            if kind == "text":
                for ch in val:
                    if ord(ch) < 32:
                        continue
                    self._put_char(ch)
            elif kind == "ctrl":
                if val == "\r":
                    self.col = 0
                elif val == "\n":
                    self._newline()
                    self.col = 0
                elif val == "\t":
                    next_tab = ((self.col // 8) + 1) * 8
                    if self.in_alt_screen:
                        next_tab = min(self.cols - 1, next_tab)
                    while self.col < next_tab:
                        self._put_char(" ")
                elif val == "\b":
                    self.col = max(0, self.col - 1)
            elif kind == "charset":
                if val.startswith("\x1b("):
                    self.dec_graphics = val[-1] == "0"
            elif kind == "esc2":
                code = val[1:]
                if code == "7":
                    self.saved_cursor = (self.row, self.col)
                elif code == "8":
                    self.row, self.col = self.saved_cursor
                elif code == "M":  # RI: reverse index
                    if self.in_alt_screen and self.row == self.scroll_top:
                        self._scroll_region_down(1)
                    else:
                        self.row = max(0, self.row - 1)
                elif code == "D":  # IND: index
                    self._newline()
                elif code == "E":  # NEL: next line
                    self._newline()
                    self.col = 0
                elif code == "c":  # RIS: reset
                    self.grid = (
                        [[] for _ in range(self.rows)] if self.in_alt_screen else [[]]
                    )
                    self.row = 0
                    self.col = 0
                    self.style = self.default_style
                    self.dec_graphics = False
            elif kind == "csi":
                final = val[-1]
                body = val[2:-1]

                # Handle DEC private modes (e.g. ?1049h / ?1049l for alt screen)
                if body.startswith("?"):
                    modes = parse_csi_params(body[1:])
                    if final == "h":
                        for m in modes:
                            if m in (47, 1047, 1049):
                                self._enter_alt_screen()
                    elif final == "l":
                        for m in modes:
                            if m in (47, 1047, 1049):
                                self._leave_alt_screen()
                    continue

                if body.startswith((">", "<", "=")):
                    continue

                params = parse_csi_params(body)

                if final == "m":
                    self.style = apply_sgr(self.style, params, self.palette)
                elif final == "A":  # CUU
                    n = params[0] if params and params[0] > 0 else 1
                    self.row = max(0, self.row - n)
                elif final == "B":  # CUD
                    n = params[0] if params and params[0] > 0 else 1
                    self.row += n
                    if self.in_alt_screen:
                        self.row = min(self.rows - 1, self.row)
                    self._ensure_row(self.row)
                elif final == "C":  # CUF
                    n = params[0] if params and params[0] > 0 else 1
                    self.col += n
                    if self.in_alt_screen:
                        self.col = min(self.cols - 1, self.col)
                elif final == "D":  # CUB
                    n = params[0] if params and params[0] > 0 else 1
                    self.col = max(0, self.col - n)
                elif final == "E":  # CNL
                    n = params[0] if params and params[0] > 0 else 1
                    self.row += n
                    if self.in_alt_screen:
                        self.row = min(self.rows - 1, self.row)
                    self.col = 0
                    self._ensure_row(self.row)
                elif final == "F":  # CPL
                    n = params[0] if params and params[0] > 0 else 1
                    self.row = max(0, self.row - n)
                    self.col = 0
                elif final == "G":  # CHA (1-based col)
                    target = params[0] if params and params[0] > 0 else 1
                    self.col = max(0, target - 1)
                    if self.in_alt_screen:
                        self.col = min(self.cols - 1, self.col)
                elif final == "d":  # VPA (1-based row)
                    target = params[0] if params and params[0] > 0 else 1
                    self.row = max(0, target - 1)
                    if self.in_alt_screen:
                        self.row = min(self.rows - 1, self.row)
                    self._ensure_row(self.row)
                elif final in ("H", "f"):  # CUP (1-based row;col)
                    r_target = params[0] if len(params) >= 1 and params[0] > 0 else 1
                    c_target = params[1] if len(params) >= 2 and params[1] > 0 else 1
                    self.row = max(0, r_target - 1)
                    self.col = max(0, c_target - 1)
                    if self.in_alt_screen:
                        self.row = min(self.rows - 1, self.row)
                        self.col = min(self.cols - 1, self.col)
                    self._ensure_row(self.row)
                elif final == "r":  # DECSTBM scroll region
                    top = params[0] if len(params) >= 1 and params[0] > 0 else 1
                    bottom = (
                        params[1] if len(params) >= 2 and params[1] > 0 else self.rows
                    )
                    self.scroll_top = max(0, min(self.rows - 1, top - 1))
                    self.scroll_bottom = max(
                        self.scroll_top, min(self.rows - 1, bottom - 1)
                    )
                    self.row = 0
                    self.col = 0
                elif final == "s":
                    self.saved_cursor = (self.row, self.col)
                elif final == "u":
                    self.row, self.col = self.saved_cursor
                elif final == "b":  # REP: repeat previous graphic char
                    n = params[0] if params and params[0] > 0 else 1
                    for _ in range(min(n, self.cols)):
                        self._put_char(self.last_char)
                elif final == "X":  # ECH: erase characters with BCE
                    n = params[0] if params and params[0] > 0 else 1
                    self._ensure_row(self.row)
                    line = self.grid[self.row]
                    est = self._erase_style()
                    end_col = (
                        min(self.cols, self.col + n)
                        if self.in_alt_screen
                        else (self.col + n)
                    )
                    while len(line) < end_col:
                        line.append((" ", self.default_style))
                    for idx in range(self.col, end_col):
                        line[idx] = (" ", est)
                elif final == "P":  # DCH: delete characters
                    n = params[0] if params and params[0] > 0 else 1
                    self._ensure_row(self.row)
                    del self.grid[self.row][self.col : self.col + n]
                elif final == "@":  # ICH: insert blank characters
                    n = params[0] if params and params[0] > 0 else 1
                    self._ensure_row(self.row)
                    est = self._erase_style()
                    line = self.grid[self.row]
                    while len(line) < self.col:
                        line.append((" ", self.default_style))
                    for _ in range(min(n, self.cols)):
                        line.insert(self.col, (" ", est))
                    if self.in_alt_screen and len(line) > self.cols:
                        del line[self.cols :]
                elif final == "L":  # IL: insert lines in scroll region
                    n = params[0] if params and params[0] > 0 else 1
                    if self.scroll_top <= self.row <= self.scroll_bottom:
                        self._ensure_row(self.scroll_bottom)
                        for _ in range(min(n, self.rows)):
                            if self.scroll_bottom < len(self.grid):
                                del self.grid[self.scroll_bottom]
                            self.grid.insert(self.row, [])
                elif final == "M":  # DL: delete lines in scroll region
                    n = params[0] if params and params[0] > 0 else 1
                    if self.scroll_top <= self.row <= self.scroll_bottom:
                        self._ensure_row(self.scroll_bottom)
                        for _ in range(min(n, self.rows)):
                            if self.row < len(self.grid):
                                del self.grid[self.row]
                                self.grid.insert(self.scroll_bottom, [])
                elif final == "S":  # SU: scroll up
                    n = params[0] if params and params[0] > 0 else 1
                    self._scroll_region_up(n)
                elif final == "T":  # SD: scroll down
                    n = params[0] if params and params[0] > 0 else 1
                    self._scroll_region_down(n)
                elif final == "K":  # EL: erase in line (with BCE)
                    mode = params[0] if params else 0
                    self._ensure_row(self.row)
                    line = self.grid[self.row]
                    est = self._erase_style()
                    if mode == 0:
                        if est.bg is not None:
                            while len(line) < self.cols:
                                line.append((" ", self.default_style))
                            for idx in range(self.col, self.cols):
                                line[idx] = (" ", est)
                        else:
                            del line[self.col :]
                    elif mode == 1:
                        end_idx = (
                            min(self.cols, self.col + 1)
                            if self.in_alt_screen
                            else (self.col + 1)
                        )
                        while len(line) < end_idx:
                            line.append((" ", self.default_style))
                        for idx in range(end_idx):
                            line[idx] = (" ", est)
                    elif mode == 2:
                        if est.bg is not None:
                            self.grid[self.row] = [(" ", est) for _ in range(self.cols)]
                        else:
                            line.clear()
                elif final == "J":  # ED: erase in display (with BCE)
                    mode = params[0] if params else 0
                    est = self._erase_style()
                    if mode in (2, 3):
                        if self.in_alt_screen:
                            if est.bg is not None:
                                self.grid = [
                                    [(" ", est) for _ in range(self.cols)]
                                    for _ in range(self.rows)
                                ]
                            else:
                                self.grid = [[] for _ in range(self.rows)]
                        else:
                            self.grid = [[]]
                            self.row = 0
                            self.col = 0
                    elif mode == 0:
                        self._ensure_row(self.row)
                        if est.bg is not None:
                            line = self.grid[self.row]
                            while len(line) < self.cols:
                                line.append((" ", self.default_style))
                            for idx in range(self.col, self.cols):
                                line[idx] = (" ", est)
                            for r_idx in range(self.row + 1, len(self.grid)):
                                self.grid[r_idx] = [
                                    (" ", est) for _ in range(self.cols)
                                ]
                        else:
                            del self.grid[self.row][self.col :]
                            if self.in_alt_screen:
                                for r_idx in range(self.row + 1, len(self.grid)):
                                    self.grid[r_idx] = []
                            else:
                                del self.grid[self.row + 1 :]
                    elif mode == 1:
                        self._ensure_row(self.row)
                        for r_idx in range(self.row):
                            self.grid[r_idx] = (
                                [(" ", est) for _ in range(self.cols)]
                                if est.bg is not None
                                else []
                            )
                        line = self.grid[self.row]
                        end_idx = min(self.cols, self.col + 1)
                        while len(line) < end_idx:
                            line.append((" ", self.default_style))
                        for idx in range(end_idx):
                            line[idx] = (" ", est)
            elif kind == "osc":
                continue

    def render(self) -> Tuple[str, str, str]:
        """Return (rich_html, rich_body_html, plain_text) from current screen buffer."""
        source_rows = self.grid[: self.rows] if self.in_alt_screen else self.grid

        trimmed_rows: List[List[Tuple[str, CellStyle]]] = []
        for line in source_rows:
            end = len(line)
            while end > 0:
                ch, st = line[end - 1]
                has_visible_bg = (
                    not self.monochrome and st.bg is not None
                ) or st.inverse
                if ch == " " and not has_visible_bg and not st.underline:
                    end -= 1
                else:
                    break
            trimmed_rows.append(line[:end])

        if not self.in_alt_screen:
            while trimmed_rows and not trimmed_rows[0]:
                trimmed_rows.pop(0)
            while trimmed_rows and not trimmed_rows[-1]:
                trimmed_rows.pop()

            # If an inline image was extracted and text was shifted right to make room for it,
            # strip the shared left blank gutter (>= 4 spaces) so text sits cleanly next to Image.
            if self.has_image and trimmed_rows:
                min_indent: Optional[int] = None
                for line in trimmed_rows:
                    if not line:
                        continue
                    indent = 0
                    while indent < len(line):
                        ch, st = line[indent]
                        has_visible_bg = (
                            not self.monochrome and st.bg is not None
                        ) or st.inverse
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
        else:
            # In alt-screen (TUI) mode, only trim trailing completely empty bottom rows
            while trimmed_rows and not trimmed_rows[-1]:
                trimmed_rows.pop()

        palette = self.palette
        bold_intense = self.bold_intense
        monochrome = self.monochrome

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
        rich_html = (
            '<div style="margin:0; white-space:pre;">' + rich_body_html + "</div>"
        )
        plain_text = "\n".join(plain_lines)
        return rich_html, rich_body_html, plain_text


def build_profile_summary(
    profile: Dict[str, object], palette: Dict[str, str]
) -> Dict[str, object]:
    return {
        "id": profile["id"],
        "name": profile["name"],
        "fontFamily": profile["fontFamily"],
        "fontSize": profile["fontSize"],
        "colorScheme": profile["colorScheme"],
        "opacity": profile["opacity"],
        "foreground": palette["foreground"],
        "background": palette["background"],
    }


def parse_run_config(
    args: argparse.Namespace,
) -> Tuple[str, str, str, str, str, int, int]:
    cmd = args.cmd
    profile_name = args.profile
    color_mode = args.color_mode
    mono_fg = args.mono_fg
    mono_bg = args.mono_bg
    cols = args.cols
    rows = args.rows

    if args.payload_b64:
        payload = json.loads(base64.b64decode(args.payload_b64).decode("utf-8"))
        cmd = str(payload.get("cmd", cmd))
        profile_name = str(payload.get("profile", profile_name))
        color_mode = str(payload.get("colorMode", color_mode))
        mono_fg = str(payload.get("monoFg", mono_fg))
        mono_bg = str(payload.get("monoBg", mono_bg))
        cols = int(payload.get("cols", cols))
        rows = int(payload.get("rows", rows))

    cmd = cmd.strip() or "fastfetch"
    cols = max(20, min(400, cols))
    rows = max(5, min(200, rows))
    return cmd, profile_name, color_mode, mono_fg, mono_bg, cols, rows


def run_stream_daemon(args: argparse.Namespace) -> int:
    """
    Persistent PTY + localhost HTTP long-poll daemon for continuous TUI and
    streaming CLI apps (htop, btop, top, watch, tail -f, ping, etc.).
    """
    try:
        cmd, profile_name, color_mode, mono_fg, mono_bg, cols, rows = parse_run_config(
            args
        )
    except Exception as exc:
        if args.port_fd >= 0:
            os.write(
                args.port_fd, (json.dumps({"error": str(exc)}) + "\n").encode("utf-8")
            )
            os.close(args.port_fd)
        return 1

    is_monochrome = color_mode.strip().lower() == "monochrome"
    profile = resolve_profile(profile_name)
    palette = dict(profile["palette"])
    if is_monochrome:
        palette["foreground"] = normalize_hex_color(mono_fg, "#fcfcfc")
        palette["background"] = normalize_hex_color(mono_bg, "#1e1e1e")

    profile_summary = build_profile_summary(profile, palette)
    token = secrets.token_hex(16)

    term = VirtualTerminal(
        cols=cols,
        rows=rows,
        palette=palette,
        bold_intense=bool(profile.get("boldIntense", True)),
        monochrome=is_monochrome,
        stream_viewport=True,
    )

    state_lock = threading.Lock()
    state_cond = threading.Condition(state_lock)
    state: Dict[str, object] = {
        "seq": 0,
        "exited": False,
        "exitCode": 0,
        "stopping": False,
        "error": "",
        "richHtml": "",
        "richBodyHtml": "",
        "plainText": "",
        "imageDataUri": "",
        "lastClientTime": time.monotonic(),
        "finalServed": False,
        "exitedAt": 0.0,
        "cols": cols,
        "rows": rows,
    }

    master_fd: Optional[int] = None
    proc: Optional[subprocess.Popen[bytes]] = None

    try:
        master_fd, proc = spawn_pty_process(cmd, cols=cols, rows=rows)
    except Exception as exc:
        with state_cond:
            state["error"] = str(exc)
            state["exited"] = True
            state["exitCode"] = -1
            state["exitedAt"] = time.monotonic()
            state["seq"] = 1
            state_cond.notify_all()

    server_ref: List[http.server.ThreadingHTTPServer] = []

    def request_shutdown() -> None:
        with state_cond:
            if state["stopping"]:
                return
            state["stopping"] = True
            state_cond.notify_all()
        if proc is not None:
            terminate_process_group(proc)
        if server_ref:
            threading.Thread(target=server_ref[0].shutdown, daemon=True).start()

    def pty_reader_loop() -> None:
        nonlocal master_fd
        if master_fd is None or proc is None:
            return
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        dirty = False
        first_dirty_time = 0.0
        last_data_time = 0.0
        coalesce_sec = 0.04  # coalesce partial TUI frame writes (40ms)
        max_delay_sec = 0.07  # cap latency (~15 FPS) during nonstop streaming

        def flush_frame() -> None:
            nonlocal dirty
            with state_cond:
                rich_html, rich_body_html, plain_text = term.render()
                # Skip initial blank screen-clear frames (e.g. htop entering alt-screen
                # before its first render) so the widget doesn't flash empty on startup.
                if (
                    int(state["seq"]) == 0
                    and not plain_text.strip()
                    and not term.image_data_uri
                ):
                    dirty = False
                    return
                state["richHtml"] = rich_html
                state["richBodyHtml"] = rich_body_html
                state["plainText"] = plain_text
                state["imageDataUri"] = term.image_data_uri
                state["seq"] = int(state["seq"]) + 1
                state_cond.notify_all()
            dirty = False

        try:
            while True:
                with state_lock:
                    if state["stopping"]:
                        break
                    cur_cols = int(state["cols"])
                    cur_rows = int(state["rows"])

                wait_timeout = 0.03 if dirty else 0.15
                readable, _, _ = select.select([master_fd], [], [], wait_timeout)

                if readable:
                    try:
                        raw = os.read(master_fd, 65536)
                    except OSError:
                        raw = b""

                    if not raw:
                        break

                    reply_terminal_queries(master_fd, raw, cur_cols, cur_rows)
                    decoded = decoder.decode(raw, final=False)
                    if decoded:
                        with state_lock:
                            term.feed(decoded)
                        now = time.monotonic()
                        if not dirty:
                            dirty = True
                            first_dirty_time = now
                        last_data_time = now
                        if now - first_dirty_time >= max_delay_sec:
                            flush_frame()
                        continue

                now = time.monotonic()
                if dirty and (now - last_data_time >= coalesce_sec):
                    flush_frame()

                if not readable and proc.poll() is not None:
                    # Drain any remaining buffered bytes before finishing
                    while True:
                        r2, _, _ = select.select([master_fd], [], [], 0.02)
                        if not r2:
                            break
                        try:
                            raw2 = os.read(master_fd, 65536)
                        except OSError:
                            break
                        if not raw2:
                            break
                        decoded2 = decoder.decode(raw2, final=False)
                        if decoded2:
                            with state_lock:
                                term.feed(decoded2)
                    break
        finally:
            tail = decoder.decode(b"", final=True)
            if tail:
                with state_lock:
                    term.feed(tail)
            if master_fd is not None:
                try:
                    os.close(master_fd)
                except OSError:
                    pass
                master_fd = None

            rc = proc.poll()
            if rc is None:
                try:
                    rc = proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    terminate_process_group(proc)
                    rc = -1

            with state_cond:
                rich_html, rich_body_html, plain_text = term.render()
                state["richHtml"] = rich_html
                state["richBodyHtml"] = rich_body_html
                state["plainText"] = plain_text
                state["imageDataUri"] = term.image_data_uri
                state["exited"] = True
                state["exitCode"] = int(rc)
                state["exitedAt"] = time.monotonic()
                state["seq"] = int(state["seq"]) + 1
                state_cond.notify_all()

    def watchdog_loop() -> None:
        while True:
            time.sleep(1.0)
            with state_lock:
                if state["stopping"]:
                    return
                now = time.monotonic()
                idle_sec = now - float(state["lastClientTime"])
                exited = bool(state["exited"])
                final_served = bool(state["finalServed"])
                exited_at = float(state["exitedAt"])

            # Shut down if client hasn't polled in 15s (e.g. plasmashell closed/crashed)
            if idle_sec > 15.0:
                request_shutdown()
                return
            # Shut down cleanly shortly after one-shot command exits and client reads final frame
            if exited and (final_served or (exited_at > 0 and now - exited_at > 10.0)):
                time.sleep(0.25)
                request_shutdown()
                return

    class StreamHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *log_args: object) -> None:
            return

        def _send_json(self, code: int, body: Dict[str, object]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            try:
                self.wfile.write(raw)
            except OSError:
                pass

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            req_token = qs.get("token", [""])[0]
            if not secrets.compare_digest(req_token, token):
                self._send_json(403, {"error": "forbidden"})
                return

            with state_lock:
                state["lastClientTime"] = time.monotonic()

            if parsed.path == "/stop":
                self._send_json(200, {"ok": True})
                threading.Thread(target=request_shutdown, daemon=True).start()
                return

            if parsed.path == "/resize":
                try:
                    new_cols = max(20, min(400, int(qs.get("cols", [str(cols)])[0])))
                    new_rows = max(5, min(200, int(qs.get("rows", [str(rows)])[0])))
                except ValueError:
                    self._send_json(400, {"error": "invalid dimensions"})
                    return

                with state_lock:
                    changed = (new_cols != int(state["cols"])) or (
                        new_rows != int(state["rows"])
                    )
                    state["cols"] = new_cols
                    state["rows"] = new_rows
                    if changed:
                        term.resize(new_cols, new_rows)
                        if master_fd is not None:
                            try:
                                fcntl.ioctl(
                                    master_fd,
                                    termios.TIOCSWINSZ,
                                    struct.pack(
                                        "HHHH",
                                        new_rows,
                                        new_cols,
                                        new_cols * 8,
                                        new_rows * 18,
                                    ),
                                )
                            except OSError:
                                pass
                        if proc is not None and proc.poll() is None:
                            try:
                                os.killpg(os.getpgid(proc.pid), signal.SIGWINCH)
                            except OSError:
                                pass
                self._send_json(200, {"ok": True, "cols": new_cols, "rows": new_rows})
                return

            if parsed.path == "/frame":
                try:
                    after = int(qs.get("after", ["0"])[0])
                except ValueError:
                    after = 0
                try:
                    wait_sec = max(0.1, min(10.0, float(qs.get("timeout", ["4.0"])[0])))
                except ValueError:
                    wait_sec = 4.0

                deadline = time.monotonic() + wait_sec
                with state_cond:
                    while (
                        int(state["seq"]) <= after
                        and not bool(state["exited"])
                        and not bool(state["stopping"])
                    ):
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            break
                        state_cond.wait(timeout=rem)

                    state["lastClientTime"] = time.monotonic()
                    cur_seq = int(state["seq"])
                    exited = bool(state["exited"])
                    if cur_seq > after or (exited and after == 0):
                        if exited:
                            state["finalServed"] = True
                        payload = {
                            "changed": True,
                            "seq": cur_seq,
                            "exited": exited,
                            "exitCode": int(state["exitCode"]),
                            "profile": profile_summary,
                            "imageDataUri": state["imageDataUri"],
                            "richHtml": state["richHtml"],
                            "richBodyHtml": state["richBodyHtml"],
                            "plainText": state["plainText"],
                            "error": state["error"],
                        }
                    else:
                        if exited:
                            state["finalServed"] = True
                        payload = {
                            "changed": False,
                            "seq": cur_seq,
                            "exited": exited,
                            "exitCode": int(state["exitCode"]),
                        }

                self._send_json(200, payload)
                return

            self._send_json(404, {"error": "not found"})

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), StreamHandler)
    server.daemon_threads = True
    server_ref.append(server)
    port = server.server_address[1]

    signal.signal(signal.SIGTERM, lambda *_: request_shutdown())
    signal.signal(signal.SIGINT, lambda *_: request_shutdown())

    reader_thread = threading.Thread(target=pty_reader_loop, daemon=True)
    reader_thread.start()

    watchdog_thread = threading.Thread(target=watchdog_loop, daemon=True)
    watchdog_thread.start()

    if args.port_fd >= 0:
        ready_msg = (
            json.dumps({"port": port, "pid": os.getpid(), "token": token}) + "\n"
        )
        try:
            os.write(args.port_fd, ready_msg.encode("utf-8"))
        finally:
            try:
                os.close(args.port_fd)
            except OSError:
                pass

    try:
        server.serve_forever(poll_interval=0.1)
    finally:
        if proc is not None:
            terminate_process_group(proc)
        server.server_close()

    return 0


def start_stream_launcher(args: argparse.Namespace) -> int:
    """Spawn a detached --stream-daemon and return its ephemeral {port, pid, token} immediately."""
    r_fd, w_fd = os.pipe()
    os.set_inheritable(w_fd, True)

    child_cmd = [
        sys.executable,
        os.path.abspath(__file__),
        "--stream-daemon",
        "--port-fd",
        str(w_fd),
    ]
    if args.payload_b64:
        child_cmd.extend(["--payload-b64", args.payload_b64])
    else:
        child_cmd.extend(
            [
                "--cmd",
                args.cmd,
                "--profile",
                args.profile,
                "--color-mode",
                args.color_mode,
                "--mono-fg",
                args.mono_fg,
                "--mono-bg",
                args.mono_bg,
                "--cols",
                str(args.cols),
                "--rows",
                str(args.rows),
            ]
        )

    devnull = open(os.devnull, "rb+")
    try:
        subprocess.Popen(
            child_cmd,
            stdin=devnull,
            stdout=devnull,
            stderr=devnull,
            pass_fds=(w_fd,),
            start_new_session=True,
            close_fds=True,
        )
    finally:
        devnull.close()
        os.close(w_fd)

    ready_data = b""
    deadline = time.monotonic() + 5.0
    try:
        while time.monotonic() < deadline:
            readable, _, _ = select.select([r_fd], [], [], 0.2)
            if readable:
                chunk = os.read(r_fd, 4096)
                if not chunk:
                    break
                ready_data += chunk
                if b"\n" in ready_data:
                    break
    finally:
        os.close(r_fd)

    line = ready_data.decode("utf-8", errors="replace").strip()
    if not line:
        print(json.dumps({"error": "Failed to start live stream daemon."}))
        return 0
    print(line)
    return 0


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
        help="Run a one-shot shell command and return styled output JSON",
    )
    parser.add_argument(
        "--start-stream",
        action="store_true",
        help="Start a persistent live-streaming PTY daemon",
    )
    parser.add_argument(
        "--stream-daemon",
        action="store_true",
        help="Internal: run persistent PTY HTTP daemon",
    )
    parser.add_argument(
        "--port-fd",
        type=int,
        default=-1,
        help="Internal: pipe fd for reporting bound port",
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
        "--rows", type=int, default=40, help="Virtual terminal height in rows"
    )
    args = parser.parse_args()

    if args.list_profiles:
        profiles = discover_profiles()
        print(json.dumps({"profiles": profiles}, ensure_ascii=False))
        return 0

    if args.start_stream:
        return start_stream_launcher(args)

    if args.stream_daemon:
        return run_stream_daemon(args)

    if args.run:
        try:
            cmd, profile_name, color_mode, mono_fg, mono_bg, cols, rows = (
                parse_run_config(args)
            )
        except Exception as exc:
            print(json.dumps({"error": f"Invalid payload: {exc}"}))
            return 0

        is_monochrome = color_mode.strip().lower() == "monochrome"
        profile = resolve_profile(profile_name)
        palette = dict(profile["palette"])
        if is_monochrome:
            palette["foreground"] = normalize_hex_color(mono_fg, "#fcfcfc")
            palette["background"] = normalize_hex_color(mono_bg, "#1e1e1e")

        profile_summary = build_profile_summary(profile, palette)

        try:
            raw_output, returncode = run_command_pty(cmd, cols=cols, rows=rows)
        except Exception as exc:
            err_color = palette["foreground"] if is_monochrome else palette["color1"]
            print(
                json.dumps(
                    {
                        "profile": profile_summary,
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

        term = VirtualTerminal(
            cols=cols,
            rows=rows,
            palette=palette,
            bold_intense=bool(profile.get("boldIntense", True)),
            monochrome=is_monochrome,
            stream_viewport=False,
        )
        term.feed(raw_output)
        rich_html, rich_body_html, plain_text = term.render()

        result = {
            "profile": profile_summary,
            "imageDataUri": term.image_data_uri,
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
