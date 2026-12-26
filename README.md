# RAM CPU Widget

A lightweight Linux desktop widget that shows live RAM and CPU usage, with three layouts you can switch between on the widget itself.

This project is intentionally minimal:

- one Python file, drawn with GTK 3 and Cairo (already present on most GNOME desktops)
- readings come straight from `/proc` and `/sys`
- no background services

## Features

- three layouts: **Graphs** (large numbers with history), **Rings** and a slim **Strip**
- live CPU usage, RAM in use, and CPU temperature (when thermal zones expose CPU data)
- readings change colour when they get high, with a choice of warning colours
- hover to see the apps using the most CPU and memory
- zram usage, shown only when at least 1% is in use
- stays on top, or on the desktop where other windows can cover it
- can be minimised to the dock, dragged anywhere, and remembers its position and settings

## Using it

- **Drag** anywhere on the widget to move it.
- **Hover** to open the top apps list and the Graphs / Rings / Strip switcher.
- **On desktop** / **Keep on top** in the hover panel choose whether other windows can cover it. On desktop, a window covers it once you click that window.
- **Minimise** in the hover panel hides it; click its icon in the dock to bring it back.
- **Right-click** for the same options plus size, background opacity, refresh rate, warning colours and Quit.

Warnings start at 70% CPU, 75% RAM and 80°C, and step up at 90% or 90°C. CPU uses the average of the last four readings, so brief spikes don't trigger it.

App memory leaves out memory shared with other processes, so it can read lower than other tools.

Settings are saved in `~/.config/ram-cpu-widget/config.json`.

## Resource usage

Measured on Ubuntu GNOME (`1000ms` refresh), real values from `/proc/*/smaps_rollup`.

### Python (`ram_widget.py`)

- RSS: ~`50 MiB` (includes shared libraries)
- PSS: ~`21 MiB`
- Private memory: ~`18 MiB`
- CPU: ~`0.2%` of one core with the hover panel closed

### Conky (`conky/ram-cpu-widget.conkyrc`)

- RSS: ~`25-26 MiB` (includes shared libraries)
- PSS: ~`9-10 MiB`
- Private memory: ~`8-9 MiB`

Conky is usually lighter in practical per-process impact (`PSS`/`Private`) even when `RSS` appears similar or higher.
Actual usage varies by compositor, fonts, session type, and update interval.

## Requirements

- Linux
- Python 3.8+
- GTK 3 for Python (not needed for `--once`). On Ubuntu or Debian:

```bash
sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-3.0
```

## Run

```bash
python3 ram_widget.py
```

## CLI options

```bash
python3 ram_widget.py --layout rings --interval-ms 2000
```

Available flags:

- `--layout`: `graphs`, `rings` or `strip`, for this run only
- `--interval-ms`: refresh interval in milliseconds, for this run only (minimum enforced at 250)
- `--history`: number of historical samples retained
- `--once`: print one snapshot to terminal and exit

Example:

```bash
python3 ram_widget.py --once
```

## Autostart (GNOME and other desktop environments)

You can copy the desktop entry template:

```bash
mkdir -p ~/.config/autostart
cp packaging/ram-widget.desktop ~/.config/autostart/ram-widget.desktop
```

Then update the `Exec=` line in the copied file to your local project path.

## Conky low-RAM mock theme

If you want a much lower RAM baseline, this repo includes a Conky mock theme with a simpler, single-layout style:

- config: `conky/ram-cpu-widget.conkyrc`
- launcher: `scripts/run-conky-mock.sh`
- stopper: `scripts/stop-conky-mock.sh`

Run:

```bash
bash scripts/run-conky-mock.sh
```

Stop:

```bash
bash scripts/stop-conky-mock.sh
```

Notes:

- Conky is not bundled and may need installation (`sudo apt install conky-all`).
- The Conky version is designed as a lightweight alternative and may not be pixel-identical to the main widget.
- On GNOME, move the Conky window with your window-manager shortcut (commonly `Super` + drag or `Alt` + drag).

## Project structure

```text
ram-cpu-widget/
├── ram_widget.py
├── conky/
│   └── ram-cpu-widget.conkyrc
├── packaging/
│   └── ram-widget.desktop
├── scripts/
│   ├── conky-ram-pct.sh
│   ├── conky-temp.sh
│   ├── conky-zram.sh
│   ├── stop-conky-mock.sh
│   ├── run-conky-mock.sh
│   └── install-autostart.sh
├── LICENSE
├── README.md
└── .gitignore
```

## Notes

- This widget is Linux-specific due to `/proc` and `/sys` usage.
- On Wayland the widget runs through XWayland, because Wayland doesn't let apps stay on top or choose their position.
- On some systems, CPU temperature is hidden (`n/a` with `--once`) if no matching thermal zone exists.

## License

MIT License. See `LICENSE`.
