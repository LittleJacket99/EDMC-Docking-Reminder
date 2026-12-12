import json
import unittest

import load
from docking import DockingState, Phase
import test_docking as harness
from test_docking import entry, record, start


class TrialReplays(unittest.TestCase):
    def play(self, fixture):
        # Reuse the EDMC runtime harness with the simulated broadcaster.
        runtime_test = harness.IntegrationTests()
        self.addCleanup(runtime_test.doCleanups)
        runtime_test.setUp()
        overlay = runtime_test.overlay
        transitions = []
        for line in (harness.FIXTURES / "trial" / (fixture + ".jsonl")).read_text(encoding="utf-8").splitlines():
            sample = json.loads(line)
            event = sample.pop("event")
            offset = sample.pop("offset_s")
            runtime_test.clock.advance(offset * 1000 - runtime_test.clock.now)
            if event == "Status":
                load.dashboard_entry("Pilot", False, record(event, offset, **sample))
            else:
                runtime_test.journal(event, offset, **sample)
            message = overlay.visible().get(load.MESSAGE_ID, {}).get("text")
            transitions.append((event, sample, message))
        return transitions

    def test_three_planetary_arrivals_have_no_premature_payloads(self):
        for label in ("odyssey", "port", "depot"):
            with self.subTest(label=label):
                transitions = self.play("trial-glide-" + label)
                self.assertTrue(any(sample.get("Flags2", 0) & 4096 for _, sample, _ in transitions))
                self.assertEqual([msg for _, _, msg in transitions[:-1]], [None] * (len(transitions)-1))
                self.assertEqual(transitions[-1][2], "REQUEST DOCKING")
                self.doCleanups()

    def test_distance_after_undock_and_relog_without_an_approach(self):
        for label in ("undocked", "relog"):
            with self.subTest(label=label):
                transitions = self.play("trial-distance-" + label)
                self.assertFalse(any(msg == "REQUEST DOCKING" for _, _, msg in transitions))
                self.assertFalse(any(ev == "DockingRequested" for ev, _, _ in transitions))
                denied = [msg for ev, _, msg in transitions if ev == "DockingDenied"]
                self.assertEqual(denied, ["RETRY REQUEST"])
                self.doCleanups()


class RegressionTests(unittest.TestCase):
    def settlement(self):
        machine = DockingState()
        entry(machine, "ApproachSettlement", 1, MarketID=101, SystemAddress=123, BodyID=4)
        entry(machine, "SupercruiseExit", 2, BodyType="Planet", SystemAddress=123, BodyID=4)
        return machine

    def test_no_glide_needs_a_normal_snapshot_after_stabilisation(self):
        machine = self.settlement()
        self.assertEqual(machine.phase, Phase.APPROACH)
        for seconds in (1, 2, 4):
            machine.dashboard(record("Status", seconds, Flags=1 << 24))
            self.assertFalse(machine.visible)
        machine.dashboard(record("Status", 5, Flags=0))
        self.assertFalse(machine.visible)
        machine.dashboard(record("Status", 6, Flags=1 << 24))
        self.assertTrue(machine.visible)

    def test_planetary_carrier_is_immediate_and_explicit_events_bypass_gate(self):
        machine = DockingState()
        start(machine, body="Planet")
        self.assertTrue(machine.visible)
        machine = self.settlement()
        entry(machine, "DockingRequested", 3, MarketID=101)
        entry(machine, "DockingGranted", 4, MarketID=101, LandingPad=17)
        self.assertEqual((machine.phase, machine.pad, machine.visible), (Phase.GRANTED, 17, True))
        machine = self.settlement()
        entry(machine, "DockingDenied", 3, MarketID=101, Reason="Distance")
        self.assertEqual((machine.phase, machine.visible), (Phase.DENIED, True))

    def test_distance_does_not_override_active_other_market_or_known_bad_flight(self):
        machine = DockingState()
        entry(machine, "DockingRequested", 1, MarketID=202)
        entry(machine, "DockingDenied", 2, MarketID=101, Reason="Distance")
        self.assertEqual(machine.phase, Phase.PENDING)
        for flags, flags2 in ((0, 0), (1, 0), (2, 0), (16, 0), (1 << 24, 4096),
                             (1 << 24, 1), (1 << 24, 2), (1 << 24, 4)):
            with self.subTest(flags=flags, flags2=flags2):
                machine = DockingState()
                machine.dashboard(record("Status", 1, Flags=flags, Flags2=flags2))
                entry(machine, "DockingDenied", 2, MarketID=101, Reason="Distance")
                self.assertEqual(machine.phase, Phase.IDLE)

    def test_other_denials_stale_and_duplicate_distance_are_ignored(self):
        machine = DockingState()
        entry(machine, "Undocked", 2, MarketID=101)
        entry(machine, "DockingDenied", 3, MarketID=101, Reason="NoSpace")
        entry(machine, "DockingDenied", 1, MarketID=101, Reason="Distance")
        self.assertEqual(machine.phase, Phase.IDLE)
        entry(machine, "DockingDenied", 4, MarketID=101, Reason="Distance")
        self.assertEqual(machine.phase, Phase.DENIED)
        entry(machine, "LoadGame", 4)
        entry(machine, "DockingDenied", 4, MarketID=101, Reason="Distance")
        self.assertEqual(machine.phase, Phase.IDLE)

    def test_distance_cannot_open_an_alert_after_session_end(self):
        for terminal in ("Music", "Shutdown"):
            with self.subTest(terminal=terminal):
                machine = DockingState()
                entry(machine, terminal, 2, MusicTrack="MainMenu")
                machine.dashboard(record("Status", 3, Flags=1 << 24))
                entry(machine, "DockingDenied", 4, MarketID=101, Reason="Distance")
                self.assertEqual(machine.phase, Phase.IDLE)
                entry(machine, "LoadGame", 5)
                machine.dashboard(record("Status", 6, Flags=1 << 24))
                entry(machine, "DockingDenied", 7, MarketID=101, Reason="Distance")
                self.assertEqual(machine.phase, Phase.DENIED)
