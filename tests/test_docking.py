import json
import unittest
from types import SimpleNamespace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import load
from docking import DockingState, Phase
from test_preview import Clock, Overlay


EPOCH = 1780000000
FIXTURES = Path(__file__).with_name("fixtures")


def record(event, seconds, **fields):
    timestamp = datetime.fromtimestamp(EPOCH + seconds, timezone.utc).isoformat()
    return dict(timestamp=timestamp, event=event, **fields)


def entry(machine, event, seconds, **fields):
    machine.journal(record(event, seconds, **fields), "System A")


def start(machine, body="Station", seconds=2):
    entry(machine, "SupercruiseDestinationDrop", seconds - 1, MarketID=101, Type="Port A")
    entry(machine, "SupercruiseExit", seconds, BodyType=body, Body="Port A",
          SystemAddress=123, BodyID=4)


class JournalFixtures(unittest.TestCase):
    def test_anonymised_arrivals(self):
        for path in sorted(FIXTURES.glob("*.jsonl")):
            with self.subTest(fixture=path.stem):
                machine = DockingState()
                observed = []
                for line in path.read_text(encoding="utf-8").splitlines():
                    machine.journal(json.loads(line), "System A")
                    observed.append(machine.phase)
                self.assertEqual(observed[-4:], [
                    Phase.APPROACH, Phase.PENDING, Phase.GRANTED, Phase.IDLE,
                ])


class StateTests(unittest.TestCase):
    def setUp(self):
        self.machine = DockingState()

    def send(self, event, seconds, **fields):
        entry(self.machine, event, seconds, **fields)

    def test_fallback_waits_and_contradiction_wins_in_either_order(self):
        for drop_at in (0, 10, 11):
            with self.subTest(drop_at=drop_at):
                self.machine = DockingState()
                conflict = dict(Type="Communication Beacon")
                if drop_at == 0:
                    self.send("SupercruiseDestinationDrop", drop_at, **conflict)
                self.send("SupercruiseExit", 1, BodyType="Station", Body="Port A", SystemAddress=123)
                self.machine.advance(EPOCH + 11)
                self.assertEqual(self.machine.phase, Phase.IDLE)
                if drop_at:
                    self.send("SupercruiseDestinationDrop", drop_at, **conflict)
                self.machine.advance(EPOCH + 12)
                self.assertFalse(self.machine.visible)
        self.machine = DockingState()
        self.send("SupercruiseExit", 1, BodyType="Station", Body="Port A", SystemAddress=123)
        self.machine.advance(EPOCH + 12)
        self.assertTrue(self.machine.visible)
        self.send("DockingDenied", 13, StationName="Port A", MarketID=101, Reason="FutureCode")
        self.assertEqual((self.machine.phase, self.machine.target.market, self.machine.reason),
                         (Phase.DENIED, 101, "FutureCode"))

    def test_drop_reverse_order_and_expired_pairs(self):
        for event, time, body, expected in (
            ("SupercruiseDestinationDrop", 12, 4, Phase.APPROACH),
            ("SupercruiseDestinationDrop", 13, 4, Phase.IDLE),
            ("ApproachSettlement", 62, 4, Phase.APPROACH),
            ("ApproachSettlement", 63, 4, Phase.IDLE),
            ("ApproachSettlement", 3, 5, Phase.IDLE),
        ):
            with self.subTest(event=event, time=time, body=body):
                self.machine = DockingState()
                self.send("SupercruiseExit", 2, SystemAddress=123, BodyID=4, BodyType="Planet")
                self.send(event, time, SystemAddress=123, BodyID=body, MarketID=101)
                self.assertEqual(self.machine.phase, expected)

    def test_negative_arrivals(self):
        for body in ("Planet", "Star", "PlanetaryRing", "Null"):
            with self.subTest(body=body):
                self.machine = DockingState()
                self.send("SupercruiseDestinationDrop", 0, Type="$USS_Type_Salvage;")
                self.send("SupercruiseExit", 1, BodyType=body, SystemAddress=123, BodyID=4)
                self.send("ApproachSettlement", 2, SystemAddress=123, BodyID=4)
                self.machine.advance(EPOCH + 120)
                self.assertFalse(self.machine.visible)

    def test_glide_and_old_status(self):
        self.send("ApproachSettlement", 1, SystemAddress=123, BodyID=4, MarketID=101)
        self.machine.dashboard(record("Status", 2, Flags=0, Flags2=1 << 12))
        self.send("SupercruiseExit", 3, SystemAddress=123, BodyID=4, BodyType="Planet")
        self.assertEqual(self.machine.phase, Phase.APPROACH)
        self.assertFalse(self.machine.visible)
        self.machine.dashboard(record("Status", 4, Flags=1 << 24))
        self.assertTrue(self.machine.visible)
        self.machine.dashboard(record("Status", 2, Flags=1))
        self.assertTrue(self.machine.visible)
        self.machine.dashboard(record("Status", 5, Flags=1))
        self.assertEqual(self.machine.phase, Phase.IDLE)

    def test_blocking_status_and_passengers(self):
        for flags, flags2 in ((2, 0), (16, 0), (0, 1), (0, 2), (0, 4), (0, 1 << 18)):
            with self.subTest(flags=flags, flags2=flags2):
                start(self.machine)
                self.machine.dashboard(record("Status", 3, Flags=flags, Flags2=flags2))
                self.assertFalse(self.machine.visible)
                self.send("LoadGame", 4)
                self.machine = DockingState()
        self.send("SupercruiseDestinationDrop", 1, MarketID=101)
        self.send("SupercruiseExit", 2, Taxi=True, BodyType="Station")
        self.assertFalse(self.machine.visible)

    def test_pre_request_denial_new_attempts_and_terminal_events(self):
        start(self.machine)
        self.send("DockingDenied", 3, MarketID=101, Reason="Unknown")
        self.assertEqual(self.machine.phase, Phase.DENIED)
        self.send("DockingRequested", 4, MarketID=101)
        self.assertEqual((self.machine.phase, self.machine.reason), (Phase.PENDING, None))
        self.send("DockingGranted", 5, MarketID=101, LandingPad=4)
        self.assertEqual((self.machine.phase, self.machine.pad), (Phase.GRANTED, 4))
        self.send("DockingCancelled", 6, MarketID=101)
        self.assertEqual((self.machine.phase, self.machine.pad), (Phase.APPROACH, None))
        self.send("DockingGranted", 7, MarketID=101, LandingPad=4)
        self.assertEqual(self.machine.phase, Phase.APPROACH)
        self.send("DockingRequested", 8, MarketID=101)
        self.send("DockingGranted", 9, MarketID=101, LandingPad=8)
        self.send("DockingTimeout", 10, MarketID=101)
        self.assertEqual((self.machine.phase, self.machine.pad), (Phase.APPROACH, None))

    def test_request_without_arrival_and_late_different_market(self):
        self.send("DockingRequested", 1, MarketID=101)
        self.send("DockingRequested", 2, MarketID=202)
        for event in ("DockingGranted", "DockingDenied", "DockingTimeout", "DockingCancelled"):
            self.send(event, 3, MarketID=101, LandingPad=4)
            self.assertEqual(self.machine.phase, Phase.PENDING)
        for i, bad in enumerate((None, 0, -1, True, 2.5, "12"), start=4):
            self.send("DockingGranted", i, MarketID=202, LandingPad=bad)
            self.assertIsNone(self.machine.pad)
        self.send("DockingGranted", 10, MarketID=202, LandingPad=147, StationType="Unrecognised")
        self.assertEqual((self.machine.phase, self.machine.pad), (Phase.GRANTED, 147))
        self.send("DockingTimeout", 11, MarketID=202)
        self.assertEqual(self.machine.phase, Phase.IDLE)

    def test_old_and_duplicate_events_and_session_resets(self):
        start(self.machine)
        self.send("DockingRequested", 3, MarketID=101)
        self.send("DockingGranted", 4, MarketID=101, LandingPad=7)
        self.send("DockingRequested", 3, MarketID=101)
        self.send("DockingGranted", 4, MarketID=101, LandingPad=7)
        self.assertEqual((self.machine.phase, self.machine.pad), (Phase.GRANTED, 7))
        self.send("Music", 5, MusicTrack="MainMenu")
        self.send("LoadGame", 6)
        self.send("DockingGranted", 4, MarketID=101, LandingPad=7)
        self.send("StartUp", 7, Docked=False, BodyType="Station")
        self.send("Location", 8, Docked=False, BodyType="Station")
        self.assertEqual(self.machine.phase, Phase.IDLE)
        self.send("Undocked", 9)
        self.send("DockingDenied", 10, MarketID=101)
        self.assertFalse(self.machine.visible)
        self.send("DockingRequested", 11, MarketID=101)
        self.send("DockingGranted", 12, MarketID=101, LandingPad=2)
        self.assertEqual(self.machine.phase, Phase.GRANTED)

    def test_player_touchdown_clears_approach_without_status(self):
        start(self.machine, "Planet")
        self.send("Touchdown", 3, PlayerControlled=False)
        self.assertTrue(self.machine.visible)
        self.send("Touchdown", 4, PlayerControlled=True)
        self.assertFalse(self.machine.visible)

    def test_delayed_same_second_supercruise_status_does_not_clear_exit(self):
        start(self.machine)
        self.machine.dashboard(record("Status", 2, Flags=16))
        self.assertTrue(self.machine.visible)

    def test_reset_events(self):
        for event in ("Docked", "Undocked", "SupercruiseEntry", "StartJump", "FSDJump",
                      "CarrierJump", "Died", "Shutdown", "ShutDown", "LoadGame"):
            with self.subTest(event=event):
                self.machine = DockingState()
                start(self.machine)
                self.send("DockingGranted", 3, MarketID=101, LandingPad=3)
                self.send(event, 4)
                self.assertEqual((self.machine.phase, self.machine.pad), (Phase.IDLE, None))


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.clock.master = None
        self.overlay = Overlay(self.clock)
        for context in (
            patch("load.time", side_effect=lambda: EPOCH + self.clock.now / 1000),
            patch("load._preview", load.Preview()),
            patch("load._connect_overlay", return_value=self.overlay),
        ):
            context.start()
            self.addCleanup(context.stop)
        self.runtime = load.AutomaticReminder()
        patch_runtime = patch("load._automatic", self.runtime)
        patch_runtime.start()
        self.addCleanup(patch_runtime.stop)
        self.assertIsNone(load.plugin_app(self.clock))

    def journal(self, event, seconds, **fields):
        load.journal_entry("Pilot", False, "System A", None, record(event, seconds, **fields), {})

    def test_demo_preemption_real_pad_and_complete_clear(self):
        load._preview.show(load.STATES[2], self.clock)
        self.journal("DockingRequested", 0, MarketID=101)
        self.assertTrue(self.runtime.owns_overlay)
        self.assertEqual(self.overlay.visible(), {})
        self.journal("DockingGranted", 1, MarketID=101, LandingPad=2)
        self.assertEqual(self.overlay.visible()[load.MESSAGE_ID]["text"], "LANDING PAD 02")
        load._preview.set_colours({**load.DEFAULT_COLOURS, load.STATES[1]: "#123456"})
        self.clock.advance(load.REFRESH_MS)
        self.assertEqual(self.overlay.visible()[load.MESSAGE_ID]["text"], "LANDING PAD 02")
        self.assertEqual(self.overlay.visible()[load.TITLE_ID]["color"], "#CC123456")
        self.journal("Docked", 3, MarketID=101)
        self.assertEqual(self.overlay.visible(), {})
        self.assertEqual(set(self.overlay.cleared), set(load.PAYLOAD_IDS))
        self.assertFalse(self.clock.callbacks)

    def test_fallback_timer_disable_reenable_and_no_replay(self):
        self.journal("SupercruiseExit", -1, BodyType="Station", Body="Port A", SystemAddress=123)
        self.assertFalse(self.clock.callbacks)
        self.journal("SupercruiseExit", 0, BodyType="Station", Body="Port A", SystemAddress=123)
        self.clock.advance(10999)
        self.assertEqual(self.overlay.visible(), {})
        self.clock.advance(1)
        self.assertEqual(self.overlay.visible()[load.MESSAGE_ID]["text"], "REQUEST DOCKING")
        self.runtime.set_enabled(False)
        self.assertEqual(self.overlay.visible(), {})
        load._preview.show(load.STATES[1], self.clock)
        self.journal("DockingRequested", 11, MarketID=101)
        self.assertEqual(self.overlay.visible()[load.MESSAGE_ID]["text"], "LANDING PAD 24")
        self.runtime.set_enabled(True)
        self.assertFalse(self.runtime.owns_overlay)
        self.journal("DockingRequested", 12, MarketID=101)
        self.journal("DockingGranted", 13, MarketID=101, LandingPad=14)
        self.assertEqual(self.overlay.visible()[load.MESSAGE_ID]["text"], "LANDING PAD 14")
        load.plugin_stop()
        self.assertEqual(self.overlay.visible(), {})
        self.assertFalse(self.clock.callbacks)

    def test_checkbox_apply_and_cancel_and_hide_preview(self):
        config = Mock()
        config.get.side_effect = lambda key, default=None: default
        widgets = Mock()
        with (
            patch.dict("sys.modules", {"config": SimpleNamespace(config=config), "myNotebook": widgets}),
            patch("load.Canvas"), patch("load.StringVar"),
            patch("load.BooleanVar") as var,
            patch("load._saved_enabled", True), patch("load._pending_enabled", True),
        ):
            load.plugin_start3(".")
            frame = load.plugin_prefs(self.clock, None, False)
            change = widgets.Checkbutton.call_args_list[0].kwargs["command"]
            hide = next(c.kwargs["command"] for c in widgets.Button.call_args_list
                        if c.kwargs["text"] == "Hide overlay")
            close = frame.bind.call_args.args[1]
            var.return_value.get.return_value = False
            change()
            close(Mock(widget=frame))
            load.prefs_changed(None, False)
            self.assertTrue(self.runtime.enabled)
            config.set.assert_not_called()
            self.journal("DockingRequested", 1, MarketID=101)
            self.journal("DockingGranted", 2, MarketID=101, LandingPad=9)
            hide()
            self.assertEqual(self.overlay.visible()[load.MESSAGE_ID]["text"], "LANDING PAD 09")
            change()
            load.prefs_changed(None, False)
            config.set.assert_called_once_with(load.ENABLE_KEY, False)
            self.assertEqual(self.overlay.visible(), {})

    def test_granted_setting_apply_cancel_and_restart(self):
        config = Mock()
        stored = {}
        config.get.side_effect = lambda key, default=None: stored.get(key, default)
        config.set.side_effect = stored.__setitem__
        widgets = Mock()
        enabled_var, granted_var = Mock(), Mock()
        with (
            patch.dict("sys.modules", {"config": SimpleNamespace(config=config), "myNotebook": widgets}),
            patch("load.Canvas"), patch("load.StringVar"),
            patch("load.BooleanVar", side_effect=[enabled_var, granted_var]),
            patch("load._saved_show_granted", True),
            patch("load._saved_enabled", True), patch("load._pending_enabled", True),
        ):
            load.plugin_start3(".")
            self.assertTrue(self.runtime.show_granted)
            self.journal("DockingRequested", 1, MarketID=101)
            self.journal("DockingGranted", 2, MarketID=101, LandingPad=17)
            frame = load.plugin_prefs(self.clock, None, False)
            calls = widgets.Checkbutton.call_args_list
            self.assertEqual([c.kwargs["text"] for c in calls],
                             ["Enable docking reminder", "Show docking granted overlay"])
            change = calls[1].kwargs["command"]
            rollback = frame.bind.call_args.args[1]
            granted_var.get.return_value = False
            change()
            self.assertEqual(self.overlay.visible(), {})
            self.assertEqual((self.runtime.machine.phase, self.runtime.machine.pad), (Phase.GRANTED, 17))
            self.assertFalse(self.clock.callbacks)
            rollback(Mock(widget=frame))
            self.assertEqual(self.overlay.visible()[load.MESSAGE_ID]["text"], "LANDING PAD 17")
            config.set.assert_not_called()
            change()
            load.prefs_changed(None, False)
            config.set.assert_called_once_with(load.SHOW_GRANTED_KEY, False)
            rollback(Mock(widget=frame))
            self.assertEqual(self.overlay.visible(), {})
            granted_var.get.return_value = True
            change()
            self.assertEqual(self.overlay.visible()[load.MESSAGE_ID]["text"], "LANDING PAD 17")
            self.assertEqual(len(self.clock.callbacks), 1)
            load.plugin_stop()
            load.plugin_start3(".")
            self.assertFalse(self.runtime.show_granted)

    def test_disabled_grant_preserves_manual_preview_and_denied(self):
        self.runtime.set_show_granted(False)
        self.journal("DockingRequested", 0, MarketID=101)
        self.journal("DockingGranted", 1, MarketID=101, LandingPad=6)
        self.assertEqual(self.overlay.visible(), {})
        self.assertFalse(self.runtime.owns_overlay)
        load._preview.show(load.STATES[1], self.clock)
        self.assertEqual(self.overlay.visible()[load.MESSAGE_ID]["text"], "LANDING PAD 24")
        self.journal("DockingDenied", 2, MarketID=101, Reason="Distance")
        self.assertEqual(self.overlay.visible()[load.MESSAGE_ID]["text"], "RETRY REQUEST")
        self.journal("Docked", 3, MarketID=101)
        self.assertEqual(self.overlay.visible(), {})

    def test_size_switch_during_grant_and_preference_lifecycle(self):
        config = Mock()
        stored = {}
        config.get.side_effect = lambda key, default=None: stored.get(key, default)
        config.set.side_effect = stored.__setitem__
        widgets = Mock()
        with (
            patch.dict("sys.modules", {"config": SimpleNamespace(config=config), "myNotebook": widgets}),
            patch("load.Canvas"), patch("load.StringVar"), patch("load.BooleanVar"),
            patch("load._saved_size", load.DEFAULT_SIZE),
        ):
            for value in (None, "Large", ["Small"]):
                stored[load.SIZE_KEY] = value
                load.plugin_start3(".")
                self.assertEqual(load._preview.size, "Small")
            stored.clear()
            load.plugin_start3(".")
            self.assertEqual(load._preview.size, "Small")
            stored[load.SIZE_KEY] = "Standard"
            load.plugin_start3(".")
            self.assertEqual(load._preview.size, "Standard")
            config.set.assert_not_called()
            self.journal("DockingRequested", 1, MarketID=101)
            self.journal("DockingGranted", 2, MarketID=101, LandingPad=17)
            frame = load.plugin_prefs(self.clock, None, False)
            menu = widgets.OptionMenu.call_args
            self.assertEqual(menu.args[2:], ("Standard", "Small", "Standard"))
            change = menu.kwargs["command"]
            rollback = frame.bind.call_args.args[1]
            change("Small")
            payloads = self.overlay.visible()
            self.assertEqual(payloads[load.MESSAGE_ID]["text"], "LANDING PAD 17")
            self.assertEqual(payloads[load.MESSAGE_ID]["size"], "large")
            self.assertNotIn(load.FRAME_IDS[-1], payloads)
            self.assertEqual((self.runtime.machine.phase, self.runtime.machine.pad), (Phase.GRANTED, 17))
            config.set.assert_not_called()
            rollback(Mock(widget=frame))
            self.assertEqual(self.overlay.visible()[load.MESSAGE_ID]["size"], "huge")
            self.assertIn(load.FRAME_IDS[-1], self.overlay.visible())
            config.set.assert_not_called()
            change("Small")
            load.prefs_changed(None, False)
            rollback(Mock(widget=frame))
            config.set.assert_called_once_with(load.SIZE_KEY, "Small")
            self.clock.advance(load.REFRESH_MS)
            self.assertNotIn(load.FRAME_IDS[-1], self.overlay.visible())
            self.journal("Docked", 4, MarketID=101)
            self.assertEqual(self.overlay.visible(), {})
            with patch("load._preview", load.Preview()):
                load.plugin_start3(".")
                self.assertEqual(load._preview.size, "Small")

    def test_automatic_overlay_unavailable(self):
        with patch("load._connect_overlay", side_effect=ImportError), self.assertLogs(load.LOGGER):
            self.journal("DockingRequested", 0, MarketID=101)
            self.journal("DockingGranted", 1, MarketID=101, LandingPad=2)
        self.assertEqual(self.runtime.machine.phase, Phase.GRANTED)
        self.assertEqual(self.overlay.visible(), {})
        self.assertEqual(len(self.clock.callbacks), 1)
        self.clock.advance(load.REFRESH_MS)
        self.assertEqual(self.overlay.visible()[load.MESSAGE_ID]["text"], "LANDING PAD 02")
        self.assertEqual(len(self.clock.callbacks), 1)

    def test_recovery_of_each_operational_state(self):
        for phase, expected in ((Phase.APPROACH, "REQUEST DOCKING"),
                                (Phase.GRANTED, "LANDING PAD 07"),
                                (Phase.DENIED, "RETRY REQUEST")):
            with self.subTest(phase=phase):
                self.runtime.machine.phase = phase
                self.runtime.machine.pad = 7
                self.runtime.display = None
                with patch("load._connect_overlay", side_effect=ImportError), self.assertLogs(load.LOGGER):
                    self.runtime._sync()
                self.assertEqual(len(self.clock.callbacks), 1)
                self.clock.advance(load.REFRESH_MS)
                self.assertEqual(self.overlay.visible()[load.MESSAGE_ID]["text"], expected)
                load._preview.hide()
                self.runtime.stop()
                self.assertFalse(self.clock.callbacks)

    def test_only_latest_state_is_published_after_outage(self):
        with patch("load._connect_overlay", side_effect=ImportError), self.assertLogs(load.LOGGER):
            self.journal("DockingRequested", 0, MarketID=101)
            self.journal("DockingGranted", 1, MarketID=101, LandingPad=2)
            self.journal("DockingDenied", 2, MarketID=101, Reason="Distance")
        self.assertEqual(len(self.clock.callbacks), 1)
        self.clock.advance(load.REFRESH_MS)
        self.assertEqual(self.overlay.visible()[load.MESSAGE_ID]["text"], "RETRY REQUEST")
        self.assertEqual(len(self.clock.callbacks), 1)

    def test_state_change_and_docking_during_outage(self):
        with patch("load._connect_overlay", side_effect=ImportError), self.assertLogs(load.LOGGER):
            self.journal("DockingRequested", 0, MarketID=101)
            self.journal("DockingGranted", 1, MarketID=101, LandingPad=2)
            self.journal("DockingDenied", 2, MarketID=101, Reason="Distance")
            self.journal("Docked", 3, MarketID=101)
        self.assertFalse(self.clock.callbacks)
        self.clock.advance(load.REFRESH_MS * 3)
        self.assertEqual(self.overlay.visible(), {})

    def test_disable_and_stop_cancel_retries(self):
        for stop in (lambda: self.runtime.set_enabled(False), load.plugin_stop):
            self.runtime.enabled = True
            with patch("load._connect_overlay", side_effect=ImportError), self.assertLogs(load.LOGGER):
                self.journal("DockingRequested", 0, MarketID=101)
                self.journal("DockingGranted", 1, MarketID=101, LandingPad=2)
            stop()
            self.assertFalse(self.clock.callbacks)
            self.clock.advance(load.REFRESH_MS)
            self.assertEqual(self.overlay.visible(), {})

    def test_failure_during_renewal_recovers(self):
        self.journal("DockingRequested", 0, MarketID=101)
        self.journal("DockingGranted", 1, MarketID=101, LandingPad=2)
        with patch.object(self.overlay, "send_message", side_effect=RuntimeError), self.assertLogs(load.LOGGER):
            self.clock.advance(load.REFRESH_MS)
        self.assertEqual(self.overlay.visible(), {})
        self.assertEqual(len(self.clock.callbacks), 1)
        self.clock.advance(load.REFRESH_MS)
        self.assertEqual(self.overlay.visible()[load.MESSAGE_ID]["text"], "LANDING PAD 02")
