import unittest
from contextlib import contextmanager
from unittest.mock import Mock, call, patch

import load


class Clock:
    def __init__(self):
        self.now = 0
        self.sequence = 0
        self.callbacks = {}

    def after(self, delay, callback):
        self.sequence += 1
        self.callbacks[self.sequence] = (self.now + delay, callback)
        return self.sequence

    def after_cancel(self, timer):
        del self.callbacks[timer]

    def advance(self, delay):
        end = self.now + delay
        while self.callbacks:
            timer = min(self.callbacks, key=lambda key: self.callbacks[key][0])
            due, callback = self.callbacks[timer]
            if due > end:
                break
            self.now = due
            del self.callbacks[timer]
            callback()
        self.now = end


class Overlay:
    def __init__(self, clock):
        self.clock = clock
        self.payloads = {}
        self.cleared = []

    def send_raw(self, payload):
        if set(payload) == {"id"}:
            self.cleared.append(payload["id"])
            self.payloads.pop(payload["id"], None)
            return
        self.payloads[payload["id"]] = (payload, self.clock.now + payload["ttl"] * 1000)

    def send_message(self, msgid, text, color, x, y, ttl, size):
        self.send_raw(dict(id=msgid, text=text, color=color, x=x, y=y, ttl=ttl, size=size))

    def visible(self):
        return {
            key: payload for key, (payload, expiry) in self.payloads.items()
            if expiry > self.clock.now
        }


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.overlay = Overlay(self.clock)
        self.preview = load.Preview()
        connector = patch("load._connect_overlay", return_value=self.overlay)
        self.connect = connector.start()
        self.addCleanup(connector.stop)

    def test_concentric_octagons_retain_svg_center_and_have_no_fill(self):
        self.preview.set_size("Standard")
        self.preview.show(load.STATES[0], self.clock)
        self.assertEqual(len(set(load.FRAME_IDS)), 4)
        for inset, frame_id in enumerate(load.FRAME_IDS):
            frame = self.overlay.visible()[frame_id]
            self.assertEqual(frame["shape"], "vect")
            self.assertEqual(frame["color"], "#FFA500")
            self.assertNotIn("fill", frame)
            vertices = [(p["x"], p["y"]) for p in frame["vector"]]
            self.assertEqual(len(vertices), 9)
            self.assertEqual(vertices[0], vertices[-1])
            left, right = 485 + inset, 795 - inset
            top, bottom = 96 + inset, 160 - inset
            cut = 15 - inset
            self.assertEqual(vertices[:-1], [
                (left + cut, top), (right - cut, top),
                (right, top + cut), (right, bottom - cut),
                (right - cut, bottom), (left + cut, bottom),
                (left, bottom - cut), (left, top + cut),
            ])
        self.assertEqual((load.ORIGIN_X + load.PANEL_CENTER_X,
                          load.ORIGIN_Y + load.PANEL_CENTER_Y), (640, 128))

    def test_small_geometry_all_states_switching_renewal_and_cleanup(self):
        for state in load.STATES:
            self.preview.show(state, self.clock)
            for size, contours, bounds, styles in (
                ("Small", 3, (515, 765, 101, 155), ((110, "small"), (126, "large"))),
                ("Standard", 4, (485, 795, 96, 160), ((106, "normal"), (127, "huge"))),
                ("Small", 3, (515, 765, 101, 155), ((110, "small"), (126, "large"))),
            ):
                self.preview.set_size(size)
                for _ in range(2):
                    payloads = self.overlay.visible()
                    self.assertEqual(set(payloads), {*load.FRAME_IDS[:contours], load.TITLE_ID, load.MESSAGE_ID})
                    left, right, top, bottom = bounds
                    for inset, payload_id in enumerate(load.FRAME_IDS[:contours]):
                        frame = payloads[payload_id]
                        vertices = frame["vector"]
                        self.assertEqual(vertices[0], vertices[-1])
                        self.assertEqual((min(p["x"] for p in vertices), max(p["x"] for p in vertices)),
                                         (left + inset, right - inset))
                        self.assertEqual((min(p["y"] for p in vertices), max(p["y"] for p in vertices)),
                                         (top + inset, bottom - inset))
                        cut = (12 if size == "Small" else 15) - inset
                        self.assertEqual(vertices[0], {"x": left + inset + cut, "y": top + inset})
                        self.assertNotIn("fill", frame)
                    for payload_id, style in zip((load.TITLE_ID, load.MESSAGE_ID), styles):
                        text = payloads[payload_id]
                        self.assertEqual((text["x"], text["y"], text["size"]), (left, *style))
                    self.assertEqual(payloads[load.MESSAGE_ID]["text"], state[1])
                    self.assert_payload_colour(load.DEFAULT_COLOURS[state], (*load.FRAME_IDS[:contours], load.TITLE_ID, load.MESSAGE_ID))
                    self.clock.advance(load.REFRESH_MS)
        self.connect.assert_called_once()
        self.assertEqual(self.overlay.cleared, [load.FRAME_IDS[-1]] * 3)
        self.assertEqual(len(self.clock.callbacks), 1)
        self.preview.hide()
        self.assertEqual(self.overlay.cleared[-len(load.PAYLOAD_IDS):], list(load.PAYLOAD_IDS))
        self.assertFalse(self.clock.callbacks)
        self.assertEqual(self.overlay.visible(), {})

    def test_group_registration_enables_centering_and_no_background(self):
        with patch("load._connect_overlay", new=CONNECT_OVERLAY):
            with patch.dict("sys.modules", {
                "EDMCModernOverlay": Mock(edmcoverlay=Mock(Overlay=Mock(return_value=self.overlay))),
                "EDMCModernOverlay.overlay_plugin.overlay_api": Mock(),
            }):
                from EDMCModernOverlay.overlay_plugin.overlay_api import define_plugin_group

                self.assertIs(load._connect_overlay(), self.overlay)
                define_plugin_group.assert_called_once_with(
                    plugin_name=load.PLUGIN_NAME,
                    plugin_matching_prefixes=[load.ID_PREFIX],
                    plugin_group_name=load.GROUP_NAME,
                    plugin_group_prefixes=[load.ID_PREFIX],
                    plugin_group_anchor="ne",
                    plugin_group_offset_x=-300,
                    plugin_group_offset_y=770,
                    payload_justification="center",
                    plugin_group_background_color="none",
                    plugin_group_border_color="none",
                    plugin_group_border_width=0,
                )

    def test_states_reuse_geometry_and_symmetric_title_decoration(self):
        self.preview.set_size("Standard")
        self.assertEqual(load.STATES, (
            ("STATION APPROACH", "REQUEST DOCKING"),
            ("DOCKING GRANTED", "LANDING PAD 24"),
            ("DOCKING DENIED", "RETRY REQUEST"),
        ))
        self.preview.show(load.STATES[0], self.clock)
        geometry = {key: self.overlay.visible()[key]["vector"] for key in load.FRAME_IDS}
        for state in (*load.STATES, load.STATES[0]):
            self.preview.show(state, self.clock)
            visible = self.overlay.visible()
            self.assertEqual(set(visible), set(load.PAYLOAD_IDS))
            self.assertEqual({key: visible[key]["vector"] for key in load.FRAME_IDS}, geometry)
            title = visible[load.TITLE_ID]
            message = visible[load.MESSAGE_ID]
            left, text, right = title["text"].split(load.TITLE_GAP)
            self.assertEqual((left, text, right), ("—", state[0], "—"))
            self.assertEqual(title["x"], message["x"])
            self.assertEqual(title["x"], min(p["x"] for p in geometry[load.FRAME_ID]))
            self.assertEqual((title["y"], message["y"]), (106, 127))
            self.assertEqual(message["y"] - title["y"], 21)
            self.assertEqual((title["size"], message["size"]), ("normal", "huge"))
            self.assertEqual(message["text"], state[1])
            self.assertEqual(len(self.clock.callbacks), 1)
            self.assertEqual(self.overlay.cleared, [])
        self.connect.assert_called_once()

    def test_refresh_hide_and_plugin_stop(self):
        self.preview.show(load.STATES[1], self.clock)
        self.clock.advance(30_000)
        self.assertEqual(set(self.overlay.visible()), {*load.FRAME_IDS[:3], load.TITLE_ID, load.MESSAGE_ID})
        with patch("load._preview", self.preview):
            load.plugin_stop()
        self.assertEqual(self.overlay.cleared, list(load.PAYLOAD_IDS))
        self.clock.advance(30_000)
        self.assertEqual(self.overlay.visible(), {})
        self.assertFalse(self.clock.callbacks)
        self.preview.hide()
        self.assertEqual(self.overlay.cleared, list(load.PAYLOAD_IDS))

    def test_missing_overlay_retries_without_duplicate_timers(self):
        self.connect.side_effect = [ImportError(), ValueError(), self.overlay]
        with self.assertLogs(load.LOGGER, level="WARNING") as logs:
            self.preview.show(load.STATES[0], self.clock)
            self.clock.advance(load.REFRESH_MS)
        self.assertEqual(len(logs.records), 1)
        self.assertEqual(len(self.clock.callbacks), 1)
        self.clock.advance(load.REFRESH_MS)
        self.assertEqual(self.overlay.visible()[load.MESSAGE_ID]["text"], "REQUEST DOCKING")
        self.preview.hide()
        self.assertFalse(self.clock.callbacks)

    def test_partial_publish_failure_clears_and_retries(self):
        with patch.object(self.overlay, "send_message", side_effect=RuntimeError):
            with self.assertLogs(load.LOGGER, level="WARNING"):
                self.preview.show(load.STATES[2], self.clock)
        self.assertEqual(self.overlay.visible(), {})
        self.assertEqual(self.overlay.cleared, list(load.PAYLOAD_IDS))
        self.assertEqual(len(self.clock.callbacks), 1)
        self.clock.advance(load.REFRESH_MS)
        self.assertEqual(self.overlay.visible()[load.MESSAGE_ID]["text"], "RETRY REQUEST")

    def test_ttl_expires_when_clear_cannot_be_sent(self):
        self.preview.show(load.STATES[0], self.clock)
        with patch.object(self.overlay, "send_raw", side_effect=RuntimeError):
            self.preview.hide()
        self.clock.advance(load.TTL_SECONDS * 1000)
        self.assertEqual(self.overlay.visible(), {})

    @contextmanager
    def preferences(self, initial=None):
        self.clock.master = None
        parent = Mock(master=Mock(master=self.clock))
        widgets = Mock()
        config = Mock()
        storage = dict(initial or {})
        config.get.side_effect = lambda key, default=None: storage.get(key, default)
        config.set.side_effect = storage.__setitem__
        swatches = [Mock() for _ in load.STATES]
        with (
            patch.dict("sys.modules", {"myNotebook": widgets, "config": Mock(config=config)}),
            patch("load._preview", self.preview),
            patch("load._saved_colours", load.DEFAULT_COLOURS.copy()),
            patch("load._saved_size", load.DEFAULT_SIZE),
            patch("load.StringVar"),
            patch("load.BooleanVar"),
            patch("load._automatic", load.AutomaticReminder()),
            patch("load._saved_enabled", True),
            patch("load._pending_enabled", True),
            patch("load.Canvas", side_effect=swatches),
            patch("load.colorchooser.askcolor") as askcolor,
        ):
            self.assertEqual(load.plugin_start3("."), "ED Docking Reminder")
            frame = load.plugin_prefs(parent, None, False)
            calls = widgets.Button.call_args_list
            buttons = {call.kwargs["text"]: call.kwargs["command"] for call in calls[6:]}
            for index, state in enumerate(load.STATES):
                choose, reset = calls[index * 2:index * 2 + 2]
                self.assertEqual((choose.kwargs["text"], reset.kwargs["text"]), ("Choose…", "Reset"))
                buttons["Choose", state] = choose.kwargs["command"]
                buttons["Reset", state] = reset.kwargs["command"]
            self.assertEqual([call.kwargs.get("text") for call in widgets.Label.call_args_list][:5], [
                "Overlay size", "Overlay colours", "Station approach", "Docking granted", "Docking denied",
            ])
            yield buttons, frame, config, swatches, askcolor

    def test_preferences_buttons_use_the_edmc_root_and_hide(self):
        with self.preferences() as (buttons, _, _, _, _):
            self.assertEqual({key for key in buttons if isinstance(key, str)}, {
                *(state[0] for state in load.STATES), "Hide overlay",
            })
            for state in load.STATES:
                buttons[state[0]]()
                self.assertEqual(self.preview.state, state)
                self.assertIs(self.preview.root, self.clock)
                self.assertEqual(len(self.clock.callbacks), 1)
            buttons["Hide overlay"]()
        self.assertEqual(self.overlay.visible(), {})
        self.assertFalse(self.clock.callbacks)

    def assert_payload_colour(self, colour, ids=(*load.FRAME_IDS[:3], load.TITLE_ID, load.MESSAGE_ID)):
        self.assertEqual({
            key: value["color"] for key, value in self.overlay.visible().items()
        }, {key: "#CC" + colour[1:] if key == load.TITLE_ID else colour for key in ids})

    def test_default_and_invalid_configuration(self):
        approach, granted, denied = load.STATES
        granted_key = load.STATE_COLOURS[granted][0]
        denied_key = load.STATE_COLOURS[denied][0]
        for invalid in ("", 42, "#CCB9C9D2", "#XYZ123"):
            with self.subTest(invalid=invalid):
                initial = {granted_key: invalid, denied_key: "#123abc"}
                with self.preferences(initial) as (buttons, _, config, swatches, _):
                    for index, (state, expected) in enumerate(zip((approach, granted, denied), ("#FFA500", "#00DCFF", "#123ABC"))):
                        buttons[state[0]]()
                        self.assert_payload_colour(expected)
                        self.assertEqual(swatches[index].create_rectangle.call_args.kwargs["fill"], expected)
                    config.set.assert_not_called()

    def test_colour_selection_refreshes_active_payloads_and_apply_persists(self):
        granted = load.STATES[1]
        with self.preferences() as (buttons, frame, config, swatches, askcolor):
            buttons["DOCKING GRANTED"]()
            before = self.overlay.visible()
            askcolor.return_value = ((18, 52, 171), "#1234ab")
            buttons["Choose", granted]()
            askcolor.assert_called_once_with(color="#00DCFF", parent=frame, title="Docking granted")
            self.assert_payload_colour("#1234AB")
            for key, payload in self.overlay.visible().items():
                self.assertEqual(payload, {**before[key], "color": payload["color"]})
            swatch = swatches[1]
            swatch.itemconfigure.assert_called_with(swatch.create_rectangle.return_value, fill="#1234AB")
            self.assertEqual(len(self.clock.callbacks), 1)
            self.clock.advance(load.REFRESH_MS)
            self.assert_payload_colour("#1234AB")
            config.set.assert_not_called()
            load.prefs_changed(None, False)
            config.set.assert_called_once_with(load.STATE_COLOURS[granted][0], "#1234AB")
            frame.bind.call_args.args[1](Mock(widget=frame))
            self.assert_payload_colour("#1234AB")
            with patch("load._preview", load.Preview()):
                load.plugin_start3(".")
                self.assertEqual(load._preview.colours, {**load.DEFAULT_COLOURS, granted: "#1234AB"})

    def test_reset_picker_cancel_and_preferences_cancel(self):
        approach, granted, denied = load.STATES
        denied_key = load.STATE_COLOURS[denied][0]
        with self.preferences({denied_key: "#123456"}) as (buttons, frame, config, swatches, askcolor):
            buttons["DOCKING DENIED"]()
            askcolor.return_value = (None, None)
            before = self.overlay.visible()
            buttons["Choose", denied]()
            self.assertEqual(self.overlay.visible(), before)
            swatches[2].itemconfigure.assert_not_called()
            askcolor.return_value = ((18, 52, 86), "#123456")
            timer = self.preview.timer
            buttons["Choose", approach]()
            self.assertEqual(self.preview.timer, timer)
            buttons["Reset", denied]()
            self.assert_payload_colour("#FF0000")
            self.assertEqual(self.preview.colours[approach], "#123456")
            self.assertEqual(self.preview.colours[granted], "#00DCFF")
            rollback = frame.bind.call_args.args[1]
            rollback(Mock(widget=swatches[2]))
            self.assert_payload_colour("#FF0000")
            rollback(Mock(widget=frame))
            self.assert_payload_colour("#123456")
            self.assertEqual(self.preview.colours[approach], "#FFA500")
            config.set.assert_not_called()
            buttons["Reset", denied]()
            load.prefs_changed(None, False)
            config.set.assert_called_once_with(denied_key, "#FF0000")

    def test_migrates_shared_colour_once_only_for_missing_keys(self):
        approach, granted, denied = load.STATES
        keys = [load.STATE_COLOURS[state][0] for state in load.STATES]
        for initial, expected, missing_indices in (
            ({}, ("#AABBCC", "#AABBCC", "#AABBCC"), (0, 1, 2)),
            ({keys[1]: "#123456", keys[2]: "invalid"}, ("#AABBCC", "#123456", "#FF0000"), (0,)),
        ):
            with self.subTest(initial=initial):
                with self.preferences({load.LEGACY_COLOUR_KEY: "#aabbcc", **initial}) as (buttons, _, config, _, _):
                    self.assertEqual(config.set.call_args_list, [
                        call(keys[i], "#AABBCC") for i in missing_indices
                    ])
                    load.plugin_start3(".")
                    self.assertEqual(config.set.call_count, len(missing_indices))
                    for state, colour in zip((approach, granted, denied), expected):
                        buttons[state[0]]()
                        self.assert_payload_colour(colour)

    def test_invalid_legacy_is_ignored_and_equal_colours_can_be_saved(self):
        with self.preferences({load.LEGACY_COLOUR_KEY: "#4321"}) as (buttons, _, config, _, askcolor):
            self.assertEqual(self.preview.colours, load.DEFAULT_COLOURS)
            config.set.assert_not_called()
            askcolor.return_value = ((18, 52, 86), "#123456")
            for state in load.STATES:
                buttons["Choose", state]()
            load.prefs_changed(None, False)
            self.assertEqual(config.set.call_args_list, [
                call(key, "#123456") for key, _ in load.STATE_COLOURS.values()
            ])


CONNECT_OVERLAY = load._connect_overlay
