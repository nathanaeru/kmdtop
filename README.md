# Konsole Desktop Widget (`org.naeru.kmdtop`)

![The plasmoid in action, with fastfetch, top -b -n 1, curl wttr.in, and date +%T | figlet -f katakana on screen](assets/screenshot.png)
*The plasmoid in action, with fastfetch, top -b -n 1, curl wttr.in, and date +%T | figlet -f katakana on screen. Yes, the image on the fastfetch terminal is real.*

A KDE Plasma 6 desktop widget (Plasmoid) that runs any shell command or pipeline and renders its terminal output directly on your desktop — styled with your Konsole profiles or a custom monochrome theme, complete with ANSI colors, custom fonts, adjustable transparency, and iTerm2 inline image support.

> Disclaimer: this software is written with AI agent (Gemini), with human testing and validation.

---

## Features

- **Works with any CLI command, pipeline, or live TUI app** — Run one-shot commands (`fastfetch`, `sensors`, `df -h`, `uptime`, `cal`, `ls --color=always`, `git status`, `curl -s wttr.in`) OR continuously running TUI/streaming apps (`htop`, `btop`, `top`, `nvtop`, `watch`, `tail -f`, `ping`) inside a real PTY with dynamic `SIGWINCH` resizing.
- **Konsole profile & color scheme integration** — Automatically discovers `.profile` and `.colorscheme` files in `~/.local/share/konsole/` (with fallback to `/usr/share/konsole/` and `Parent=` inheritance), applying the profile's font, foreground/background colors, 16-color ANSI palette, `BoldIntense`, and opacity.
- **Full ANSI & VT100 rendering** — Interprets alternate screen buffers (`?1049h`), BCE background fills, DEC box-drawing characters, 2D cursor positioning, carriage-return overwrites, 16-color, 256-color, and 24-bit truecolor SGR codes, plus bold, dim, italic, underline, strikethrough, and inverse styling.
- **iTerm2 inline images (OSC 1337)** — Detects and decodes `\x1b]1337;File=...:<base64>` payloads (supporting both BEL `\x07` and ST `\x1b\\` terminators) and renders the image alongside the text output without leaking raw Base64.
- **Custom font override** — Use the font from your selected Konsole profile or pick any custom typeface (via dropdown or native font dialog) and point size (`6`–`72 pt`).
- **Profile colors or Custom Monochrome theme** — Switch between full Konsole ANSI color schemes or a custom monochrome theme with native color pickers and `#RRGGBB` hex inputs for both text and background (preserving bold, dim, italic, underline, and inverse attributes).
- **Adjustable background opacity** — Smoothly tune widget transparency from `0%` (floating directly over your wallpaper) to `100%`, or inherit opacity from your Konsole color scheme.
- **Configurable polling rate & Live TUI mode** — Refresh one-shot commands automatically in milliseconds (default `1000 ms` / `1 s`), or set to `0` to enable **Live / App-managed streaming mode** where continuous TUI apps (`htop`, `btop`, `top`, `tail -f`) stay running and push screen updates whenever the app refreshes itself.
- **Copy & Refresh corner controls** — Hover near the top-right corner to reveal **Copy Output** (copies plain text to the clipboard with feedback) and **Refresh Output**, or use the right-click context menu. Output is also selectable and scrollable.

---

## Requirements

### Installation & Runtime Requirements

- **KDE Plasma 6** (`>= 6.0`, tested on Kubuntu 26.04 / Plasma 6.6)
- **`kpackagetool6`** (to install/upgrade the Plasma applet package)
- **Qt 6 / Plasma 6 QML runtime modules:**
  - `qml6-module-org-kde-plasma-plasma5support` (`Plasma5Support.DataSource` executable engine)
  - `qml6-module-qtquick-dialogs` (`FontDialog` and `ColorDialog`)
  - Standard Plasma 6 / Kirigami / KCMUtils QML modules (included with Plasma Desktop)
- **Python 3** (uses the Python standard library only — no `pip` dependencies)
- **Bash** (`/bin/bash`, falls back to `/bin/sh`)
- **Optional:**
  - Konsole profiles/color schemes in `~/.local/share/konsole/` or `/usr/share/konsole/` (falls back to Breeze Dark + `Monospace 10pt` if none exist)
  - Any CLI utilities you choose to run (e.g. `fastfetch`, `lm-sensors`, `curl`, etc.)

On Kubuntu / Debian-based distributions, ensure the runtime packages are installed:

```bash
sudo apt install python3 qml6-module-org-kde-plasma-plasma5support qml6-module-qtquick-dialogs
```

### Build & Development Requirements

This widget is a pure **QML + Python 3 KPackage** — **no compilation or C++ build step is required**.

If you plan to develop, preview, lint, or package `.plasmoid` archives locally, install:

- **`plasma-sdk`** — provides `plasmoidviewer` for live previewing without installing to your desktop
- **`qt6-declarative-dev-tools`** — provides `qmllint` and `qmltestrunner` for linting and QML testing
- **`git`** — for cloning and managing source code
- **`zip`** *(optional)* — for creating a distributable `.plasmoid` package archive

On Kubuntu / Debian-based distributions:

```bash
sudo apt install plasma-sdk qt6-declarative-dev-tools git zip
```

---

## Setup Guide

### 1. Get the Source

```bash
git clone https://github.com/nathanaeru/kmdtop org.naeru.kmdtop
cd org.naeru.kmdtop
```

### 2. Install the Widget

Install locally for your user with `kpackagetool6`:

```bash
kpackagetool6 -t Plasma/Applet -i .
```

To **upgrade** after pulling or making local changes:

```bash
kpackagetool6 -t Plasma/Applet -u .
```

*(If configuration schema fields in `contents/config/main.xml` changed, restart Plasma Shell or remove and re-add the widget so Plasma reloads the updated schema: `plasmashell --replace &`.)*

To **uninstall**:

```bash
kpackagetool6 -t Plasma/Applet -r org.naeru.kmdtop
```

*(Optional)* Package as a `.plasmoid` file for sharing or importing via **Add Widgets → Get New Widgets → Install Widget From Local File**:

```bash
zip -r org.naeru.kmdtop.plasmoid metadata.json LICENSE README.md assets/logo.png contents/ -x "*/__pycache__/*" "*.pyc"
```

### 3. Add to Your Desktop

1. Right-click on your KDE Plasma 6 desktop and select **Enter Edit Mode** (or **Add or Manage Widgets…**).
2. Click **Add Widgets** and search for **Konsole Desktop Widget**.
3. Drag it onto your desktop and resize it to fit your command output.

### 4. Configure the Widget

Right-click the widget and choose **Configure Konsole Desktop Widget…**:

| Setting | Description |
| :--- | :--- |
| **Shell command** | Any command or pipeline to run (default: `fastfetch`). |
| **Polling rate (ms)** | Auto-refresh interval in milliseconds (default: `1000` ms / `1 s`). Set to `0` for **Live / App-managed mode** (continuous TUI/streaming apps like `htop`, `btop`, `top`, `tail -f`, or one-shot commands refreshed manually). |
| **Konsole Profile** | Choose any profile from `~/.local/share/konsole/` (or `/usr/share/konsole/`), or leave on **Auto (Konsole Default)**. |
| **Font source / Typeface / Size** | Inherit the font from the Konsole profile or uncheck to choose a custom font family and size (`6`–`72 pt`). |
| **Color theme** | Choose **Use Konsole profile colors** (full ANSI palette) or **Custom monochrome theme** (pick custom text and background colors via color picker or hex input). |
| **Background opacity** | Adjust backdrop transparency (`0%`–`100%`), or inherit opacity from the Konsole color scheme in profile mode. |
| **Max inline image width (px)** | Maximum width reserved for iTerm2 OSC 1337 inline images (`64`–`1024 px`). |

#### Example Commands

```bash
# Default system summary (with optional iTerm2 inline image)
fastfetch
fastfetch --logo-type iterm --logo ~/Pictures/avatar.png

# System monitoring & utilities
sensors
df -h -x tmpfs -x devtmpfs
uptime && echo && free -h
cal
ls --color=always -la ~
top -b -n 1

# Time and weather
date +%T | figlet
curl wttr.in
```

---

## Development & Testing

Preview the widget directly from the repository directory without installing:

```bash
plasmoidviewer -a /path/to/org.naeru.kmdtop
```

Test the Python backend helper standalone:

```bash
# List discovered Konsole profiles
python3 contents/scripts/kmdtop_helper.py --list-profiles

# Run a command with Konsole profile styling
python3 contents/scripts/kmdtop_helper.py --run --cmd "fastfetch"

# Run a command in custom monochrome mode
python3 contents/scripts/kmdtop_helper.py --run --cmd "df -h" --color-mode monochrome --mono-fg "#00ff66" --mono-bg "#101010"
```

Lint QML files with Qt 6 `qmllint`:

```bash
/usr/lib/qt6/bin/qmllint -I /usr/lib/x86_64-linux-gnu/qt6/qml \
  contents/config/config.qml contents/ui/main.qml contents/ui/configGeneral.qml
```

---

## Project Structure

```text
org.naeru.kmdtop/
├── metadata.json                    # Plasma 6 Applet package metadata
├── LICENSE                          # MIT License
├── README.md                        # Documentation
└── contents/
    ├── config/
    │   ├── config.qml               # Registers the configuration page in Plasma
    │   └── main.xml                 # KConfigXT configuration schema and defaults
    ├── scripts/
    │   └── kmdtop_helper.py         # PTY runner, Konsole profile/colorscheme loader, ANSI & OSC 1337 parser
    └── ui/
        ├── main.qml                 # Main PlasmoidItem desktop widget UI
        └── configGeneral.qml        # Kirigami / KCM settings dialog
```

---

## License

Released under the [MIT License](LICENSE).
