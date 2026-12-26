#!/usr/bin/env python3
"""Lightweight live RAM/CPU widget for Linux.

Reads system counters from /proc and /sys. The window is drawn with GTK 3 and
Cairo; `--once` needs only the Python standard library.
"""

import argparse
import glob
import json
import math
import os
import signal
import sys
import time
from collections import defaultdict, deque

# --- System readings ---------------------------------------------------------


def read_meminfo():
    meminfo = {}
    with open("/proc/meminfo", "r", encoding="utf-8") as handle:
        for line in handle:
            key, value = line.split(":", 1)
            meminfo[key] = int(value.strip().split()[0])  # kB
    return meminfo


def get_ram_usage():
    """Return (used_kb, total_kb, percent)."""
    meminfo = read_meminfo()
    total = meminfo.get("MemTotal", 1)
    used = max(total - meminfo.get("MemAvailable", 0), 0)
    return used, total, (used / total) * 100.0


def read_cpu_counters():
    try:
        with open("/proc/stat", "r", encoding="utf-8") as handle:
            first = handle.readline().split()
    except OSError:
        return None

    if len(first) < 8 or first[0] != "cpu":
        return None

    # Guest time (fields 9 and 10) is already included in user time.
    nums = [int(x) for x in first[1:9]]
    return sum(nums), nums[3] + nums[4]  # total, idle + iowait


def cpu_percent_between(prev, now):
    if prev is None or now is None:
        return 0.0
    total_delta = max(now[0] - prev[0], 1)
    idle_delta = max(now[1] - prev[1], 0)
    return max(total_delta - idle_delta, 0) / total_delta * 100.0


def get_cpu_temp_c():
    best = None
    for zone in glob.glob("/sys/class/thermal/thermal_zone*"):
        try:
            with open(f"{zone}/type", "r", encoding="utf-8") as handle:
                zone_type = handle.read().strip().lower()
            with open(f"{zone}/temp", "r", encoding="utf-8") as handle:
                raw = int(handle.read().strip())
        except (OSError, ValueError):
            continue

        if raw <= 0:
            continue
        temp_c = raw / 1000.0
        if "x86_pkg_temp" in zone_type:
            return temp_c
        if "cpu" in zone_type or "pkg" in zone_type:
            best = temp_c if best is None else max(best, temp_c)
    return best


def get_zram_stats():
    """Return (used_kb, total_kb, percent), or None when zram is not active."""
    used = total = 0
    try:
        with open("/proc/swaps", "r", encoding="utf-8") as handle:
            next(handle, None)
            for line in handle:
                parts = line.split()
                if len(parts) >= 5 and "/zram" in parts[0]:
                    total += int(parts[2])
                    used += int(parts[3])
    except OSError:
        return None
    if not total:
        return None
    return used, total, (used / total) * 100.0


def kb_to_gib(kb):
    return kb / (1024 * 1024)


class ProcessSampler:
    """Finds the apps using the most memory and CPU, grouped by program name."""

    PAGE_KB = os.sysconf("SC_PAGE_SIZE") // 1024

    def __init__(self):
        self.prev_ticks = {}
        self.prev_total = None

    def reset(self):
        self.prev_ticks = {}
        self.prev_total = None

    @staticmethod
    def _name(pid, comm):
        try:
            exe = os.readlink(f"/proc/{pid}/exe")
        except OSError:  # another user's process, or a kernel thread
            return comm.split("/")[0]
        return os.path.basename(exe.replace(" (deleted)", ""))

    def sample(self, count=3):
        """Return (top_memory, top_cpu); top_cpu is None on the first sample."""
        memory = defaultdict(int)
        cpu = defaultdict(int)
        ticks_now = {}
        counters = read_cpu_counters()

        for pid in filter(str.isdigit, os.listdir("/proc")):
            try:
                with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as handle:
                    head, tail = handle.read().rsplit(")", 1)
                with open(f"/proc/{pid}/statm", "r", encoding="utf-8") as handle:
                    statm = handle.read().split()
            except (OSError, ValueError):
                continue  # exited while we were reading
            fields = tail.split()
            name = self._name(pid, head.split("(", 1)[1])
            # Leaving out shared pages stops multi-process apps being overcounted.
            memory[name] += max(int(statm[1]) - int(statm[2]), 0) * self.PAGE_KB
            ticks = int(fields[11]) + int(fields[12])
            ticks_now[pid] = ticks
            if pid in self.prev_ticks:
                cpu[name] += max(ticks - self.prev_ticks[pid], 0)

        def top(values):
            return sorted(values.items(), key=lambda item: item[1], reverse=True)[:count]

        top_cpu = None
        if self.prev_total is not None and counters is not None:
            elapsed = max(counters[0] - self.prev_total, 1)
            top_cpu = [(name, used / elapsed * 100.0) for name, used in top(cpu)]
        self.prev_ticks = ticks_now
        self.prev_total = counters[0] if counters else None
        return top(memory), top_cpu


# --- Settings ----------------------------------------------------------------

LAYOUTS = {"graphs": "Graphs", "rings": "Rings", "strip": "Strip"}
LEVELS = {"top": "Always on top", "desktop": "On the desktop, windows can cover it"}
SCALES = {1.0: "Normal", 1.25: "Large", 1.5: "Extra large"}
OPACITIES = {1.0: "Solid", 0.85: "Slightly see-through", 0.65: "See-through"}
INTERVALS = {500: "Every 0.5 seconds", 1000: "Every second", 2000: "Every 2 seconds", 5000: "Every 5 seconds"}

# Colour pairs for "getting high" and "very high".
WARNINGS = {
    "amber-red": ("Amber and red", "#ffb84d", "#ff6b5e"),
    "yellow-pink": ("Yellow and pink", "#ffe066", "#ff6fb0"),
    "off": ("Off", None, None),
}
THRESHOLDS = {"cpu": (70, 90), "ram": (75, 90), "temp": (80, 90)}

DEFAULTS = {
    "layout": "graphs",
    "level": "top",
    "scale": 1.0,
    "opacity": 1.0,
    "interval_ms": 1000,
    "warning": "amber-red",
    "x": 24,
    "y": 52,
}
MIN_INTERVAL_MS = 250


def config_path():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "ram-cpu-widget", "config.json")


def load_config():
    """Read saved settings, ignoring anything missing or invalid."""
    try:
        with open(config_path(), "r", encoding="utf-8") as handle:
            stored = json.load(handle)
    except (OSError, ValueError):
        return dict(DEFAULTS)
    if not isinstance(stored, dict):
        return dict(DEFAULTS)

    choices = {"layout": LAYOUTS, "level": LEVELS, "scale": SCALES, "opacity": OPACITIES, "warning": WARNINGS}
    config = dict(DEFAULTS)
    for key in DEFAULTS:
        value = stored.get(key)
        if key in choices:
            if isinstance(value, (str, int, float)) and value in choices[key]:
                config[key] = value
        elif isinstance(value, int) and not isinstance(value, bool):
            config[key] = value
    config["interval_ms"] = max(config["interval_ms"], MIN_INTERVAL_MS)
    return config


def save_config(config):
    path = config_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8") as handle:
            json.dump(config, handle, indent=2)
        os.replace(path + ".tmp", path)
    except OSError as error:
        print(f"Could not save settings: {error}", file=sys.stderr)


# --- Window ------------------------------------------------------------------

BACKGROUND = "#17181b"
TRACK = "#2b2d32"
DIVIDER = "#383a40"
TEXT = "#f1f1f2"
MUTED = "#9b9da4"
CPU_COLOR = "#83cfff"
RAM_COLOR = "#77e67d"

PAD = 16
CARD_WIDTH = 240
HOVER_OPEN_MS = 350
HOVER_CLOSE_MS = 300


def load_gtk():
    """Import GTK only when a window is needed, so --once works without it."""
    global Gdk, GLib, Gtk, Pango, PangoCairo, cairo
    # Wayland gives apps no way to stay on top or place themselves; X11 does.
    os.environ.setdefault("GDK_BACKEND", "x11,wayland")
    try:
        import cairo
        import gi

        gi.require_version("Gtk", "3.0")
        gi.require_version("Gdk", "3.0")
        gi.require_version("PangoCairo", "1.0")
        from gi.repository import Gdk, GLib, Gtk, Pango, PangoCairo
    except (ImportError, ValueError):
        sys.exit(
            "The widget needs GTK 3 for Python. On Ubuntu or Debian:\n"
            "  sudo apt install python3-gi python3-gi-cairo gir1.2-gtk-3.0"
        )
    if Gdk.Display.get_default() is None:
        sys.exit("No graphical display found. Use --once for a text reading.")


def rgb(color):
    return tuple(int(color[i : i + 2], 16) / 255 for i in (1, 3, 5))


def rounded_rect(cr, x, y, w, h, radius):
    radius = min(radius, w / 2, h / 2)
    cr.new_sub_path()
    cr.arc(x + w - radius, y + radius, radius, -math.pi / 2, 0)
    cr.arc(x + w - radius, y + h - radius, radius, 0, math.pi / 2)
    cr.arc(x + radius, y + h - radius, radius, math.pi / 2, math.pi)
    cr.arc(x + radius, y + radius, radius, math.pi, 1.5 * math.pi)
    cr.close_path()


class Widget:
    def __init__(self, overrides=None, history=90):
        self.saved = load_config()
        # Command-line choices apply to this run and are not written to disk.
        self.config = {**self.saved, **(overrides or {})}
        self.history = history
        self.cpu_points = deque(maxlen=history)
        self.ram_points = deque(maxlen=history)
        self.prev_cpu = read_cpu_counters()
        self.processes = ProcessSampler()
        self.top_memory, self.top_cpu = [], None

        self.expanded = False
        self.pending_move = None  # applied once the new size takes effect
        self.lift = 0  # how far the open panel pushed the window up
        self.hover_timer = 0
        self.save_timer = 0
        self.tick_timer = 0
        self.buttons = []  # (x, y, w, h, (action, value)) in the hover panel
        self.hot_button = None

        font_name = Gtk.Settings.get_default().get_property("gtk-font-name") or "Sans"
        self.font_family = Pango.FontDescription(font_name).get_family() or "Sans"

        self.window = Gtk.Window(title="RAM CPU Widget")
        self.window.set_decorated(False)
        self.window.set_resizable(False)
        self.window.set_icon_name("utilities-system-monitor")
        self._apply_level()
        self.window.set_skip_taskbar_hint(True)
        self.window.set_skip_pager_hint(True)
        self.window.set_accept_focus(False)
        self.window.set_app_paintable(True)
        self.window.stick()
        visual = self.window.get_screen().get_rgba_visual()
        self.composited = visual is not None and self.window.get_screen().is_composited()
        if self.composited:
            self.window.set_visual(visual)

        self.area = Gtk.DrawingArea()
        self.window.add(self.area)
        self.window.add_events(
            Gdk.EventMask.BUTTON_PRESS_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK
            | Gdk.EventMask.ENTER_NOTIFY_MASK
            | Gdk.EventMask.LEAVE_NOTIFY_MASK
        )
        self.area.connect("draw", self._on_draw)
        self.window.connect("button-press-event", self._on_press)
        self.window.connect("motion-notify-event", self._on_motion)
        self.window.connect("enter-notify-event", self._on_enter)
        self.window.connect("leave-notify-event", self._on_leave)
        self.window.connect("configure-event", self._on_configure)
        self.window.connect("window-state-event", self._on_window_state)
        self.window.connect("destroy", lambda *_: Gtk.main_quit())

        self.menu = None
        self._sample()
        self._resize()
        self.window.move(*self._on_screen(self.config["x"], self.config["y"]))
        self.window.show_all()
        self._start_ticking()

    # Data

    def _start_ticking(self):
        if self.tick_timer:
            GLib.source_remove(self.tick_timer)
        self.tick_timer = GLib.timeout_add(self.config["interval_ms"], self._tick)

    def _tick(self):
        self._sample()
        self.area.queue_draw()
        return True

    def _sample(self):
        now = read_cpu_counters()
        self.cpu = cpu_percent_between(self.prev_cpu, now)
        self.prev_cpu = now
        self.ram_used, self.ram_total, self.ram = get_ram_usage()
        self.temp = get_cpu_temp_c()
        self.zram = get_zram_stats()
        self.cpu_points.append(self.cpu)
        self.ram_points.append(self.ram)
        if self.expanded:
            self.top_memory, self.top_cpu = self.processes.sample()
            self._resize()

    def _color(self, metric, normal):
        """Return the warning colour for a high reading, otherwise `normal`."""
        _, high_color, very_high_color = WARNINGS[self.config["warning"]]
        if high_color is None:
            return normal
        if metric == "cpu":  # average a few samples so brief spikes don't flash
            recent = list(self.cpu_points)[-4:]
            value = sum(recent) / len(recent)
        else:
            value = self.ram if metric == "ram" else (self.temp or 0)
        high, very_high = THRESHOLDS[metric]
        if value >= very_high:
            return very_high_color
        return high_color if value >= high else normal

    # Size and position

    def _strip_columns(self):
        """Fixed column widths, so the strip doesn't jitter as digits change."""
        measure = self._measure
        return {
            "cpu_label": measure("CPU", 12),
            "cpu_value": measure("100%", 14, True),
            "ram_label": measure("RAM", 12),
            "ram_value": measure(f"{kb_to_gib(self.ram_total):.1f} GB", 14, True),
            "temp": measure("100°C", 12) if self.temp is not None else 0,
        }

    def _body_size(self):
        layout = self.config["layout"]
        if layout == "graphs":
            return CARD_WIDTH, 210
        if layout == "rings":
            return CARD_WIDTH, 152
        cols = self._strip_columns()
        width = 2 * PAD + sum(cols.values()) + 2 * (8 + 8 + 48) + 21
        if self.temp is not None:
            width += 21
        return math.ceil(width), 36

    def _panel_height(self):
        return 236 + (26 if self._zram_in_panel() else 0)

    def _zram_in_panel(self):
        return self.config["layout"] != "graphs" and self._zram_in_use()

    def _zram_in_use(self):
        return self.zram is not None and self.zram[2] >= 1

    def _resize(self):
        width, height = self._body_size()
        if self.expanded:
            height += self._panel_height()
        scale = self.config["scale"]
        self.size = (math.ceil(width * scale), math.ceil(height * scale))
        self.area.set_size_request(*self.size)
        self.area.queue_draw()

    def _work_area(self, x, y):
        return Gdk.Display.get_default().get_monitor_at_point(x, y).get_workarea()

    def _on_screen(self, x, y):
        area = self._work_area(x, y)
        x = max(area.x, min(x, area.x + area.width - self.size[0]))
        height = math.ceil(self._body_size()[1] * self.config["scale"])
        y = max(area.y, min(y, area.y + area.height - height))
        return x, y

    def _home(self):
        """Window position with the hover panel closed."""
        x, y = self.pending_move or self.window.get_position()
        return x, y + self.lift

    def _place(self, x, y):
        """Move the closed position to (x, y), opening upwards if there's no room below."""
        self.lift = 0
        if self.expanded:
            area = self._work_area(x, y)
            self.lift = max(0, y + self.size[1] - (area.y + area.height))
        target = (x, y - self.lift)
        self.pending_move = None
        if target == tuple(self.window.get_position()):
            return
        # Moving before a resize lands lets the window manager clamp the old size.
        if tuple(self.window.get_size()) == self.size:
            self.window.move(*target)
        else:
            self.pending_move = target

    def _set_expanded(self, expanded):
        self.hover_timer = 0
        if expanded == self.expanded:
            return False
        home = self._home()
        self.expanded = expanded
        self.hot_button = None
        if expanded:
            self.processes.reset()
            self.top_memory, self.top_cpu = self.processes.sample()
        self._resize()
        self._place(*home)
        return False

    # Settings

    def set_option(self, key, value):
        self.config[key] = self.saved[key] = value
        if key in ("layout", "scale"):
            home = self._home()
            self._resize()
            self._place(*self._on_screen(*home))
        elif key == "level":
            self._apply_level()
        elif key == "interval_ms":
            self._start_ticking()
        self.area.queue_draw()
        self._save_soon()

    def _apply_level(self):
        # Don't use set_keep_below() for "desktop": on Ubuntu's Wayland session that
        # puts the widget under the desktop icons window, where the mouse can't reach it.
        self.window.set_keep_above(self.config["level"] == "top")

    def minimise(self):
        if self.hover_timer:
            GLib.source_remove(self.hover_timer)
        self._set_expanded(False)
        # The dock only lists the widget, so it can be reopened, while minimised.
        self.window.set_skip_taskbar_hint(False)
        self.window.iconify()

    def _on_window_state(self, _window, event):
        if event.changed_mask & Gdk.WindowState.ICONIFIED:
            minimised = bool(event.new_window_state & Gdk.WindowState.ICONIFIED)
            self.window.set_skip_taskbar_hint(not minimised)
        return False

    def _save_soon(self):
        if self.save_timer:
            GLib.source_remove(self.save_timer)
        self.save_timer = GLib.timeout_add(600, self._save_now)

    def _save_now(self):
        self.save_timer = 0
        self.saved["x"], self.saved["y"] = self._home()
        save_config(self.saved)
        return False

    def _build_menu(self):
        menu = Gtk.Menu()

        def add_choices(parent, key, options):
            group = None
            for value, label in options.items():
                item = Gtk.RadioMenuItem.new_with_label_from_widget(group, label)
                group = group or item
                item.set_active(self.config[key] == value)
                item.connect(
                    "toggled",
                    lambda it, k=key, v=value: it.get_active() and self.set_option(k, v),
                )
                parent.append(item)

        add_choices(menu, "layout", LAYOUTS)
        menu.append(Gtk.SeparatorMenuItem())
        add_choices(menu, "level", LEVELS)
        menu.append(Gtk.SeparatorMenuItem())
        for title, key, options in (
            ("Size", "scale", SCALES),
            ("Background", "opacity", OPACITIES),
            ("Refresh", "interval_ms", INTERVALS),
            ("Warning colours", "warning", {k: v[0] for k, v in WARNINGS.items()}),
        ):
            item = Gtk.MenuItem(label=title)
            submenu = Gtk.Menu()
            if self.config[key] not in options:  # e.g. --interval-ms 750
                options = {**options, self.config[key]: f"Custom ({self.config[key]})"}
            add_choices(submenu, key, options)
            item.set_submenu(submenu)
            menu.append(item)
        menu.append(Gtk.SeparatorMenuItem())
        minimise_item = Gtk.MenuItem(label="Minimise")
        minimise_item.connect("activate", lambda *_: self.minimise())
        menu.append(minimise_item)
        quit_item = Gtk.MenuItem(label="Quit")
        quit_item.connect("activate", lambda *_: self.quit())
        menu.append(quit_item)
        menu.attach_to_widget(self.area, None)
        menu.connect("deactivate", lambda *_: self._hover_later(False))
        menu.show_all()
        return menu

    def quit(self):
        if self.save_timer:
            GLib.source_remove(self.save_timer)
            self._save_now()
        Gtk.main_quit()

    # Pointer

    def _hover_later(self, expanded):
        if self.hover_timer:
            GLib.source_remove(self.hover_timer)
        delay = HOVER_OPEN_MS if expanded else HOVER_CLOSE_MS
        self.hover_timer = GLib.timeout_add(delay, self._set_expanded, expanded)

    def _on_enter(self, _window, _event):
        self._hover_later(True)

    def _on_leave(self, _window, event):
        if event.detail == Gdk.NotifyType.INFERIOR or event.mode == Gdk.CrossingMode.GRAB:
            return
        self._hover_later(False)

    def _button_at(self, event):
        scale = self.config["scale"]
        px, py = event.x / scale, event.y / scale
        for x, y, w, h, action in self.buttons:
            if x <= px <= x + w and y <= py <= y + h:
                return action
        return None

    def _on_motion(self, _window, event):
        hot = self._button_at(event)
        if hot != self.hot_button:
            self.hot_button = hot
            cursor = Gdk.Cursor.new_from_name(self.window.get_display(), "pointer") if hot else None
            self.window.get_window().set_cursor(cursor)
            self.area.queue_draw()

    def _on_press(self, _window, event):
        if event.type != Gdk.EventType.BUTTON_PRESS:
            return False
        if event.button == Gdk.BUTTON_SECONDARY:
            self.menu = self._build_menu()
            self.menu.popup_at_pointer(event)
        elif event.button == Gdk.BUTTON_PRIMARY:
            action = self._button_at(event)
            if action and action[0] == "minimise":
                self.minimise()
            elif action:
                self.set_option(*action)
            else:
                self.window.begin_move_drag(
                    event.button, int(event.x_root), int(event.y_root), event.time
                )
        return True

    def _on_configure(self, _window, event):
        if self.pending_move:
            if (event.width, event.height) == self.size:
                self.window.move(*self.pending_move)
                self.pending_move = None
            return False
        if self._home() != (self.saved["x"], self.saved["y"]):
            self._save_soon()
        return False

    # Drawing

    def _text_layout(self, text, size, bold=False):
        layout = self.area.create_pango_layout(text)
        font = Pango.FontDescription()
        font.set_family(self.font_family)
        font.set_absolute_size(size * Pango.SCALE)
        font.set_weight(Pango.Weight.MEDIUM if bold else Pango.Weight.NORMAL)
        layout.set_font_description(font)
        return layout

    def _measure(self, text, size, bold=False):
        return self._text_layout(text, size, bold).get_pixel_size()[0]

    def _text(self, cr, x, baseline, text, size=12, color=MUTED, bold=False, align="left", max_width=None):
        """Draw text on a baseline and return its width."""
        layout = self._text_layout(text, size, bold)
        if max_width is not None:
            layout.set_ellipsize(Pango.EllipsizeMode.END)
            layout.set_width(int(max_width * Pango.SCALE))
        width = layout.get_pixel_size()[0]
        x -= {"left": 0, "center": width / 2, "right": width}[align]
        cr.set_source_rgb(*rgb(color))
        cr.move_to(x, baseline - layout.get_baseline() / Pango.SCALE)
        PangoCairo.show_layout(cr, layout)
        return width

    def _graph(self, cr, points, x, y, w, h, color, fill=True):
        """Draw a 0-100% line with the newest sample at the right edge."""
        slots = self.history if fill else 30  # the strip only has room for a few
        points = list(points)[-slots:]
        step = w / (slots - 1)
        start = x + w - (len(points) - 1) * step
        coords = [
            (start + i * step, y + h - 1 - max(0.0, min(100.0, pct)) / 100.0 * (h - 2))
            for i, pct in enumerate(points)
        ]
        if fill:
            cr.set_source_rgb(*rgb(TRACK))
            cr.set_line_width(1)
            cr.move_to(x, y + h - 0.5)
            cr.line_to(x + w, y + h - 0.5)
            cr.stroke()
        if len(coords) < 2:
            return
        cr.new_path()
        for point in coords:
            cr.line_to(*point)
        if fill:
            line = cr.copy_path()
            cr.line_to(x + w, y + h)
            cr.line_to(start, y + h)
            cr.close_path()
            cr.set_source_rgba(*rgb(color), 0.16)
            cr.fill()
            cr.append_path(line)
        cr.set_source_rgb(*rgb(color))
        cr.set_line_width(1.75 if fill else 1.5)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        cr.stroke()

    def _on_draw(self, area, cr):
        scale = self.config["scale"]
        cr.scale(scale, scale)
        width, height = self._body_size()
        full_height = area.get_allocated_height() / scale

        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        if self.composited:
            cr.set_source_rgba(*rgb(BACKGROUND), self.config["opacity"])
            rounded_rect(cr, 0, 0, width, full_height, 14 if height > 40 or self.expanded else 18)
            cr.fill()
        else:
            cr.set_source_rgb(*rgb(BACKGROUND))
            cr.paint()

        getattr(self, f"_draw_{self.config['layout']}")(cr, width)
        self.buttons = []
        if self.expanded:
            self._draw_panel(cr, height, width)
        return False

    def _temp_text(self):
        return f"{self.temp:.0f}°C"

    def _draw_graphs(self, cr, width):
        right = width - PAD
        cpu_color = self._color("cpu", CPU_COLOR)
        ram_color = self._color("ram", RAM_COLOR)

        self._text(cr, PAD, 26, "CPU")
        if self.temp is not None:
            self._text(cr, right, 26, self._temp_text(), color=self._color("temp", MUTED), align="right")
        used = self._text(cr, PAD, 51, f"{self.cpu:.0f}", 24, self._color("cpu", TEXT), True)
        self._text(cr, PAD + used + 4, 51, "%", 14)
        self._graph(cr, self.cpu_points, PAD, 60, right - PAD, 38, cpu_color)

        self._text(cr, PAD, 122, "Memory")
        self._text(cr, right, 122, f"{self.ram:.0f}%", align="right")
        used = self._text(
            cr, PAD, 147, f"{kb_to_gib(self.ram_used):.1f}", 24, self._color("ram", TEXT), True
        )
        self._text(cr, PAD + used + 5, 147, f"of {kb_to_gib(self.ram_total):.1f} GB", 14)
        if self._zram_in_use():
            self._text(cr, right, 147, f"zram {self.zram[2]:.0f}%", align="right")
        self._graph(cr, self.ram_points, PAD, 156, right - PAD, 38, ram_color)

    def _draw_rings(self, cr, width):
        rings = (
            (width * 0.27, "CPU", self.cpu, "cpu", CPU_COLOR,
             self._temp_text() if self.temp is not None else "", self._color("temp", MUTED)),
            (width * 0.73, "Memory", self.ram, "ram", RAM_COLOR,
             f"{kb_to_gib(self.ram_used):.1f} GB", MUTED),
        )
        for cx, label, percent, metric, normal, detail, detail_color in rings:
            cr.set_line_width(7)
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            cr.set_source_rgb(*rgb(TRACK))
            cr.new_sub_path()
            cr.arc(cx, 57, 37, 0, 2 * math.pi)
            cr.stroke()
            cr.set_source_rgb(*rgb(self._color(metric, normal)))
            start = -math.pi / 2
            cr.arc(cx, 57, 37, start, start + min(percent, 100.0) / 100.0 * 2 * math.pi)
            cr.stroke()
            self._text(cr, cx, 64, f"{percent:.0f}%", 20, self._color(metric, TEXT), True, "center")
            self._text(cr, cx, 121, label, 13, TEXT, align="center")
            self._text(cr, cx, 138, detail, 12, detail_color, align="center")

    def _draw_strip(self, cr, _width):
        cols = self._strip_columns()
        x = PAD

        def divider():
            cr.set_source_rgb(*rgb(DIVIDER))
            cr.rectangle(x + 10, 10, 1, 16)
            cr.fill()

        for key, label, value, points, normal in (
            ("cpu", "CPU", f"{self.cpu:.0f}%", self.cpu_points, CPU_COLOR),
            ("ram", "RAM", f"{kb_to_gib(self.ram_used):.1f} GB", self.ram_points, RAM_COLOR),
        ):
            if key == "ram":
                divider()
                x += 21
            self._text(cr, x, 23, label)
            x += cols[f"{key}_label"] + 8 + cols[f"{key}_value"]
            self._text(cr, x, 23, value, 14, self._color(key, TEXT), True, "right")
            x += 8
            self._graph(cr, points, x, 9, 48, 18, self._color(key, normal), fill=False)
            x += 48
        if self.temp is not None:
            divider()
            x += 21 + cols["temp"]
            self._text(cr, x, 23, self._temp_text(), color=self._color("temp", MUTED), align="right")

    def _draw_panel(self, cr, top, width):
        """Hover panel: top apps, layout switcher and window buttons."""
        right = width - PAD
        cr.set_source_rgb(*rgb(DIVIDER))
        cr.rectangle(PAD, top, right - PAD, 1)
        cr.fill()
        y = top + 20

        if self._zram_in_panel():
            used, total, _ = self.zram
            self._text(cr, PAD, y, "zram")
            self._text(cr, right, y, f"{kb_to_gib(used):.1f} of {kb_to_gib(total):.1f} GB", color=TEXT, align="right")
            y += 26

        def memory_text(kb):
            return f"{kb_to_gib(kb):.1f} GB" if kb >= 1024 * 1024 else f"{kb / 1024:.0f} MB"

        for title, rows, show in (
            ("Top CPU", self.top_cpu, lambda value: f"{value:.1f}%"),
            ("Top memory", self.top_memory, memory_text),
        ):
            self._text(cr, PAD, y, title)
            if rows is None:
                self._text(cr, PAD, y + 18, "Measuring…", color=TEXT)
            for i, (name, value) in enumerate(rows or []):
                line = y + 18 + i * 17
                self._text(cr, right, line, show(value), color=TEXT, align="right")
                self._text(cr, PAD, line, name, color=TEXT, max_width=right - PAD - 64)
            y += 78

        layout, level = self.config["layout"], self.config["level"]
        self._button_row(
            cr, y, width, [(label, ("layout", key), key == layout) for key, label in LAYOUTS.items()]
        )
        switch = ("On desktop", "desktop") if level == "top" else ("Keep on top", "top")
        self._button_row(
            cr,
            y + 30,
            width,
            [(switch[0], ("level", switch[1]), False), ("Minimise", ("minimise", None), False)],
        )

    def _button_row(self, cr, baseline, width, items):
        gap = 4
        button_width = (width - 2 * PAD - (len(items) - 1) * gap) / len(items)
        for i, (label, action, selected) in enumerate(items):
            x = PAD + i * (button_width + gap)
            if selected or action == self.hot_button:
                cr.set_source_rgb(*rgb(DIVIDER if selected else TRACK))
                rounded_rect(cr, x, baseline - 14, button_width, 26, 7)
                cr.fill()
            color = TEXT if selected else MUTED
            self._text(cr, x + button_width / 2, baseline + 3, label, 12, color, align="center")
            self.buttons.append((x, baseline - 14, button_width, 26, action))

    def run(self):
        Gtk.main()


# --- Command line ------------------------------------------------------------


def run_once_snapshot():
    before = read_cpu_counters()
    time.sleep(0.2)
    cpu_pct = cpu_percent_between(before, read_cpu_counters())
    _, _, ram_pct = get_ram_usage()
    temp = get_cpu_temp_c()
    temp_text = "n/a" if temp is None else f"{temp:.1f}C"
    zram = get_zram_stats()
    if zram is None:
        zram_text = "not active"
    else:
        used, total, pct = zram
        zram_text = f"{kb_to_gib(used):.2f}/{kb_to_gib(total):.2f} GiB ({pct:.1f}%)"
    print(f"RAM: {ram_pct:.1f}% | CPU: {cpu_pct:.1f}% | TEMP: {temp_text} | ZRAM: {zram_text}")


def main():
    parser = argparse.ArgumentParser(description="Lightweight live RAM + CPU + zram widget")
    parser.add_argument("--layout", choices=LAYOUTS, help="Layout to use for this run")
    parser.add_argument("--interval-ms", type=int, help="Update interval in milliseconds for this run")
    parser.add_argument("--history", type=int, default=90, help="Data points in graph history")
    parser.add_argument("--once", action="store_true", help="Print one snapshot and exit")
    args = parser.parse_args()

    if args.once:
        run_once_snapshot()
        return

    overrides = {}
    if args.layout:
        overrides["layout"] = args.layout
    if args.interval_ms is not None:
        overrides["interval_ms"] = max(args.interval_ms, MIN_INTERVAL_MS)

    load_gtk()
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    GLib.set_prgname("ram-cpu-widget")
    Widget(overrides, history=max(args.history, 30)).run()


if __name__ == "__main__":
    main()
