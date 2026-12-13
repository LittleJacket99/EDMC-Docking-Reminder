"""EDMC entry point for ED Docking Reminder."""

import logging
import re
from dataclasses import dataclass
from math import ceil
from time import time
from tkinter import BooleanVar, Canvas, StringVar, colorchooser

if __package__:
    from .docking import DockingState, Phase, event_time
else:
    from docking import DockingState, Phase, event_time


__version__ = "1.1.0"

PLUGIN_NAME = "ED Docking Reminder"
GROUP_NAME = PLUGIN_NAME
DEFAULT_GROUP_ANCHOR = "ne"
DEFAULT_GROUP_OFFSET_X, DEFAULT_GROUP_OFFSET_Y = -300, 770
# Keep the overlay payload identities used by existing installations.
ID_PREFIX = "edmc-docking-assistant-preview-"
FRAME_ID = ID_PREFIX + "frame"
INNER_FRAME_ID = ID_PREFIX + "frame-inner"
FRAME_IDS = (FRAME_ID, INNER_FRAME_ID, ID_PREFIX + "frame-inset-2", ID_PREFIX + "frame-inset-3")
TITLE_ID = ID_PREFIX + "title"
MESSAGE_ID = ID_PREFIX + "message"
PAYLOAD_IDS = (*FRAME_IDS, TITLE_ID, MESSAGE_ID)

ENABLE_KEY = "edmc_docking_reminder_enabled"
SHOW_GRANTED_KEY = "edmc_docking_reminder_show_granted"
SIZE_KEY = "edmc_docking_reminder_overlay_size"
LEGACY_COLOUR_KEY = "edmc_docking_reminder_overlay_colour"
TTL_SECONDS = 6
REFRESH_MS = 2000

# Compact frame centred on the original SVG panel's midpoint (260, 64).
ORIGIN_X, ORIGIN_Y = 380, 64
PANEL_CENTER_X, PANEL_CENTER_Y = 260, 64


@dataclass(frozen=True)
class OverlaySize:
    width: int
    height: int
    contours: int
    corner_cut: int
    title_top: int
    message_top: int
    title_preset: str
    message_preset: str

    @property
    def left(self):
        return PANEL_CENTER_X - self.width // 2

    def frame_vertices(self, inset):
        left, right = self.left + inset, self.left + self.width - inset
        top = PANEL_CENTER_Y - self.height // 2 + inset
        bottom = top + self.height - 2 * inset
        cut = self.corner_cut - inset
        return (
            (left + cut, top), (right - cut, top),
            (right, top + cut), (right, bottom - cut),
            (right - cut, bottom), (left + cut, bottom),
            (left, bottom - cut), (left, top + cut), (left + cut, top),
        )


DEFAULT_SIZE = "Small"
OVERLAY_SIZES = {
    "Small": OverlaySize(250, 54, 3, 12, 46, 62, "small", "large"),
    "Standard": OverlaySize(310, 64, 4, 15, 42, 63, "normal", "huge"),
}
TITLE_GAP = "\u2002\u2009"
STATE_COLOURS = {
    ("STATION APPROACH", "REQUEST DOCKING"): ("edmc_docking_reminder_approach_colour", "#FFA500"),
    ("DOCKING GRANTED", "LANDING PAD 24"): ("edmc_docking_reminder_granted_colour", "#00DCFF"),
    ("DOCKING DENIED", "RETRY REQUEST"): ("edmc_docking_reminder_denied_colour", "#FF0000"),
}
STATES = tuple(STATE_COLOURS)
OPERATIONAL_DISPLAY = dict(zip((Phase.APPROACH, Phase.GRANTED, Phase.DENIED), STATES))
DEFAULT_COLOURS = {state: default for state, (_, default) in STATE_COLOURS.items()}

LOGGER = logging.getLogger(PLUGIN_NAME)


def _connect_overlay():
    # Use the package instance loaded by EDMC, sharing its grouping store.
    from EDMCModernOverlay import edmcoverlay
    from EDMCModernOverlay.overlay_plugin.overlay_api import define_plugin_group

    define_plugin_group(
        plugin_name=PLUGIN_NAME,
        plugin_matching_prefixes=[ID_PREFIX],
        plugin_group_name=GROUP_NAME,
        plugin_group_prefixes=[ID_PREFIX],
        plugin_group_anchor=DEFAULT_GROUP_ANCHOR,
        plugin_group_offset_x=DEFAULT_GROUP_OFFSET_X,
        plugin_group_offset_y=DEFAULT_GROUP_OFFSET_Y,
        payload_justification="center",
        plugin_group_background_color="none",
        plugin_group_border_color="none",
        plugin_group_border_width=0,
    )
    return edmcoverlay.Overlay()


def _publish(overlay, state, colour, size, message_override=None):
    title, message = state
    if message_override is not None:
        message = message_override
    for inset, frame_id in enumerate(FRAME_IDS[:size.contours]):
        overlay.send_raw({
            "id": frame_id,
            "shape": "vect",
            "color": colour,
            "ttl": TTL_SECONDS,
            "vector": [
                {"x": ORIGIN_X + x, "y": ORIGIN_Y + y}
                for x, y in size.frame_vertices(inset)
            ],
        })
    # The Controller justifies every payload. Keeping the symmetric decorations
    # in the title preserves their relative position under that justification.
    decorated_title = f"—{TITLE_GAP}{title}{TITLE_GAP}—"
    overlay.send_message(
        TITLE_ID, decorated_title, "#CC" + colour[1:],
        ORIGIN_X + size.left, ORIGIN_Y + size.title_top, TTL_SECONDS, size.title_preset,
    )
    overlay.send_message(
        MESSAGE_ID, message, colour,
        ORIGIN_X + size.left, ORIGIN_Y + size.message_top, TTL_SECONDS, size.message_preset,
    )


class Preview:
    def __init__(self):
        self.overlay = None
        self.state = None
        self.root = None
        self.timer = None
        self.colours = DEFAULT_COLOURS.copy()
        self.size = DEFAULT_SIZE
        self.message = None
        self.status = "Preview hidden"
        self.failed = False
        self.pending_clear = set()

    def set_colours(self, colours):
        refresh = self.state is not None and self.colours[self.state] != colours[self.state]
        self.colours = colours.copy()
        if refresh:
            self.show(self.state, self.root, self.message)

    def set_size(self, size):
        if not isinstance(size, str) or size not in OVERLAY_SIZES:
            size = DEFAULT_SIZE
        if size == self.size:
            return
        previous = OVERLAY_SIZES[self.size]
        self.size = size
        if self.state is not None:
            current = OVERLAY_SIZES[size]
            self._cancel_refresh()
            self.pending_clear.update(FRAME_IDS[current.contours:previous.contours])
            self._refresh()

    def show(self, state, root, message=None):
        self._cancel_refresh()
        self.root = root
        self.state = state
        self.message = message
        self._refresh()

    def _refresh(self):
        self.timer = None
        try:
            if self.overlay is None:
                self.overlay = _connect_overlay()
            for payload_id in tuple(self.pending_clear):
                self.overlay.send_raw({"id": payload_id})
                self.pending_clear.remove(payload_id)
            _publish(self.overlay, self.state, self.colours[self.state],
                     OVERLAY_SIZES[self.size], self.message)
        except Exception:
            if not self.failed:
                LOGGER.warning("Overlay unavailable; retrying", exc_info=True)
            self.failed = True
            overlay, self.overlay = self.overlay, None
            if overlay is not None:
                for payload_id in PAYLOAD_IDS:
                    try:
                        overlay.send_raw({"id": payload_id})
                    except Exception:
                        pass
            self.pending_clear.update(FRAME_IDS[OVERLAY_SIZES[self.size].contours:])
            self.status = "ModernOverlay unavailable. Retrying."
        else:
            self.failed = False
            self.status = f"Preview requested · {self.state[0]}"
        # Schedule on the EDMC root so closing Preferences leaves the preview up.
        self.timer = self.root.after(REFRESH_MS, self._refresh)

    def _cancel_refresh(self):
        if self.timer is not None:
            self.root.after_cancel(self.timer)
            self.timer = None

    def hide(self):
        self._cancel_refresh()
        self.state = None
        self.root = None
        self.message = None
        self.failed = False
        self.pending_clear.clear()
        overlay, self.overlay = self.overlay, None
        self.status = "Preview hidden"
        if overlay is None:
            return
        for payload_id in PAYLOAD_IDS:
            try:
                overlay.send_raw({"id": payload_id})
            except Exception:
                LOGGER.debug("Could not clear %s. Its TTL will expire.", payload_id, exc_info=True)


_preview = Preview()
_saved_colours = DEFAULT_COLOURS.copy()
_saved_size = DEFAULT_SIZE


class AutomaticReminder:
    """Owns the operational state and the single correlation timer."""

    def __init__(self):
        self.machine = DockingState()
        self.root = None
        self.timer = None
        self.enabled = True
        self.show_granted = True
        self.live_since = int(time())
        self.display = None

    def _cancel_timer(self):
        if self.timer is not None:
            self.root.after_cancel(self.timer)
            self.timer = None

    def stop(self):
        self._cancel_timer()
        self.machine = DockingState()
        self.live_since = int(time())
        self.display = None

    def set_enabled(self, enabled):
        if self.enabled == enabled:
            return
        if self.display is not None:
            _preview.hide()
        self.stop()
        self.enabled = enabled

    def set_show_granted(self, enabled):
        if self.show_granted != enabled:
            self.show_granted = enabled
            self._sync()

    @property
    def owns_overlay(self):
        return (self.enabled and self.machine.phase != Phase.IDLE
                and (self.machine.phase != Phase.GRANTED or self.show_granted))

    def journal(self, entry, system):
        stamp = event_time(entry)
        if self.enabled and stamp is not None and stamp >= self.live_since:
            self.machine.journal(entry, system)
            self._sync()

    def dashboard(self, entry):
        stamp = event_time(entry)
        if self.enabled and stamp is not None and stamp >= self.live_since:
            self.machine.dashboard(entry)
            self._sync()

    def _on_deadline(self):
        self.timer = None
        self._sync()

    def _sync(self):
        if self.root is None:
            return
        self._cancel_timer()
        now = time()
        self.machine.advance(now)
        deadline = self.machine.deadline
        if deadline is not None:
            self.timer = self.root.after(max(1, ceil((deadline - now) * 1000)), self._on_deadline)
        phase = self.machine.phase
        visible = self.machine.visible and (phase != Phase.GRANTED or self.show_granted)
        display = None if phase == Phase.IDLE else (phase, self.machine.pad, visible)
        if display == self.display:
            return
        self.display = display
        if display is None or not visible:
            _preview.hide()
            return
        state = OPERATIONAL_DISPLAY[phase]
        message = f"LANDING PAD {self.machine.pad:02d}" if phase == Phase.GRANTED else None
        _preview.show(state, self.root, message)


_automatic = AutomaticReminder()
_saved_enabled = _pending_enabled = True
_saved_show_granted = True


def plugin_app(parent):
    # Capture EDMC's scheduler without adding a widget to its main window.
    root = parent
    while root.master is not None:
        root = root.master
    _automatic.root = root


def journal_entry(cmdr, is_beta, system, station, entry, state):
    _automatic.journal(entry, system)


def dashboard_entry(cmdr, is_beta, entry):
    _automatic.dashboard(entry)


def _normalise_colour(value):
    if isinstance(value, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", value):
        return value.upper()
    return None


def plugin_start3(plugin_dir):
    from config import config

    global _saved_enabled, _pending_enabled, _saved_size, _saved_show_granted
    _automatic.stop()
    _saved_enabled = _pending_enabled = config.get(ENABLE_KEY, default=True) is not False
    _automatic.set_enabled(_saved_enabled)
    _saved_show_granted = config.get(SHOW_GRANTED_KEY, default=True) is not False
    _automatic.set_show_granted(_saved_show_granted)
    legacy = _normalise_colour(config.get(LEGACY_COLOUR_KEY, default=None))
    for state, (key, default) in STATE_COLOURS.items():
        value = config.get(key, default=None)
        if value is None and legacy is not None:
            config.set(key, legacy)
            value = legacy
        _saved_colours[state] = _normalise_colour(value) or default
    _preview.set_size(config.get(SIZE_KEY, default=DEFAULT_SIZE))
    _saved_size = _preview.size
    _preview.set_colours(_saved_colours)
    return PLUGIN_NAME


def prefs_changed(cmdr, is_beta):
    from config import config

    global _saved_enabled, _saved_size, _saved_show_granted
    if _automatic.show_granted != _saved_show_granted:
        config.set(SHOW_GRANTED_KEY, _automatic.show_granted)
        _saved_show_granted = _automatic.show_granted
    if _preview.size != _saved_size:
        config.set(SIZE_KEY, _preview.size)
        _saved_size = _preview.size
    if _pending_enabled != _saved_enabled:
        config.set(ENABLE_KEY, _pending_enabled)
        _saved_enabled = _pending_enabled
        _automatic.set_enabled(_saved_enabled)
    for state, (key, _) in STATE_COLOURS.items():
        colour = _preview.colours[state]
        if colour != _saved_colours[state]:
            config.set(key, colour)
            _saved_colours[state] = colour


def plugin_stop():
    _automatic.stop()
    _preview.hide()


def plugin_prefs(parent, cmdr, is_beta):
    from myNotebook import Button, Checkbutton, Frame, Label, OptionMenu

    frame = Frame(parent)
    root = parent
    while root.master is not None:
        root = root.master
    status = StringVar(master=frame, value=_preview.status)

    def show(state):
        if not _automatic.owns_overlay:
            _preview.show(state, root)
        status.set(_preview.status)

    def hide():
        if not _automatic.owns_overlay:
            _preview.hide()
        status.set(_preview.status)

    def rollback_preferences(event):
        global _pending_enabled
        if event.widget is frame:
            _pending_enabled = _saved_enabled
            _automatic.set_show_granted(_saved_show_granted)
            _preview.set_size(_saved_size)
            _preview.set_colours(_saved_colours)

    enabled = BooleanVar(master=frame, value=_saved_enabled)

    def change_enabled():
        global _pending_enabled
        _pending_enabled = enabled.get()

    Checkbutton(frame, text="Enable docking reminder", variable=enabled, command=change_enabled).grid(
        row=0, column=0, columnspan=4, sticky="w", padx=8, pady=4,
    )

    show_granted = BooleanVar(master=frame, value=_saved_show_granted)

    def change_show_granted():
        _automatic.set_show_granted(show_granted.get())
        status.set(_preview.status)

    Checkbutton(frame, text="Show docking granted overlay", variable=show_granted,
                command=change_show_granted).grid(
        row=1, column=0, columnspan=4, sticky="w", padx=8, pady=4,
    )

    def colour_row(row, state):
        label = state[0].capitalize()
        Label(frame, text=label).grid(row=row, column=0, sticky="w", padx=8, pady=3)
        swatch = Canvas(frame, width=28, height=16, highlightthickness=0, borderwidth=0)
        sample = swatch.create_rectangle(0, 0, 28, 16, fill=_preview.colours[state], outline="")
        swatch.grid(row=row, column=1, padx=4)

        def update_colour(colour):
            _preview.set_colours({**_preview.colours, state: colour})
            swatch.itemconfigure(sample, fill=colour)
            status.set(_preview.status)

        def choose_colour():
            _, selected = colorchooser.askcolor(
                color=_preview.colours[state], parent=frame, title=label,
            )
            colour = _normalise_colour(selected)
            if colour is not None:
                update_colour(colour)

        Button(frame, text="Choose…", command=choose_colour).grid(row=row, column=2, padx=4)
        Button(frame, text="Reset", command=lambda: update_colour(DEFAULT_COLOURS[state])).grid(
            row=row, column=3, padx=4,
        )

    size_value = StringVar(master=frame, value=_preview.size)

    def change_size(size):
        _preview.set_size(size)
        status.set(_preview.status)

    Label(frame, text="Overlay size").grid(row=2, column=0, sticky="w", padx=8, pady=4)
    OptionMenu(frame, size_value, _preview.size, *OVERLAY_SIZES, command=change_size).grid(
        row=2, column=1, columnspan=3, sticky="w", padx=4, pady=4,
    )
    Label(frame, text="Overlay colours").grid(row=3, column=0, columnspan=4, sticky="w", padx=8, pady=4)
    for row, state in enumerate(STATES, start=4):
        colour_row(row, state)
    preview_row = len(STATES) + 4
    for index, state in enumerate(STATES):
        row, column = divmod(index, 2)
        Button(frame, text=state[0], command=lambda state=state: show(state)).grid(
            row=preview_row + row, column=column * 2, columnspan=2, sticky="ew", padx=4, pady=3,
        )
    Button(frame, text="Hide overlay", command=hide).grid(
        row=preview_row + 1, column=2, columnspan=2, sticky="ew", padx=4, pady=3,
    )
    Label(frame, textvariable=status).grid(
        row=preview_row + 2, column=0, columnspan=4, sticky="w", padx=8, pady=6,
    )
    # EDMC calls prefs_changed before destroying the dialog only on Apply.
    frame.bind("<Destroy>", rollback_preferences, add="+")
    return frame
