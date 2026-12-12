"""Journal and dashboard reducer. Times are UTC seconds; no I/O or rendering."""
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from enum import Enum, auto


class Phase(Enum):
    IDLE = auto()
    APPROACH = auto()
    PENDING = auto()
    GRANTED = auto()
    DENIED = auto()


DROP_WINDOW = 10
SETTLEMENT_WINDOW = 60
GLIDE_STABILISATION = 3
RESET_EVENTS = {
    "docked", "undocked", "supercruiseentry", "startjump", "fsdjump",
    "carrierjump", "died", "shutdown", "loadgame", "startup", "location", "disembark",
}
ARRIVAL_EVENTS = {"supercruisedestinationdrop", "supercruiseexit", "approachsettlement"}
DOCK_EVENTS = {
    "dockingrequested", "dockinggranted", "dockingdenied",
    "dockingcancelled", "dockingtimeout",
}
# Status bits: docked, landed, supercruise, fighter and SRV.
BLOCK_FLAGS = (1 << 0) | (1 << 1) | (1 << 4) | (1 << 25) | (1 << 26)
# On foot, taxi, multicrew, telepresence and physical multicrew.
BLOCK_FLAGS2 = (1 << 0) | (1 << 1) | (1 << 2) | (1 << 17) | (1 << 18)
MAIN_SHIP_FLAG = 1 << 24
GLIDE_FLAG = 1 << 12


def event_time(entry):
    value = entry.get("timestamp")
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if stamp.tzinfo is not None:
                return stamp.timestamp()
        except ValueError:
            pass
    return None


def positive_int(value):
    return value if type(value) is int and value > 0 else None


def normal_name(value):
    return value.strip().casefold() if isinstance(value, str) else ""


@dataclass(frozen=True)
class Destination:
    market: int | None
    names: frozenset
    system: int | str | None

    @classmethod
    def from_entry(cls, entry, system, *fields):
        names = frozenset(filter(None, (normal_name(entry.get(field)) for field in fields)))
        return cls(positive_int(entry.get("MarketID")), names, system)

    def matches(self, other):
        if self.system != other.system:
            return False
        if self.market is not None and other.market is not None:
            return self.market == other.market
        return self.system is not None and bool(self.names & other.names)

    def acquire(self, other):
        return Destination(self.market or other.market, self.names | other.names, self.system)


class DockingState:
    def __init__(self):
        self.system = None
        self.system_name = ""
        self.last_event = float("-inf")
        self.boundary = self.last_event
        self.snapshot = self.last_event
        self.blocked = self.gliding = self.in_main_ship = False
        self.session_open = True
        self.seen = deque(maxlen=64)
        self.reset()

    def reset(self, *, departing=False):
        self.phase = Phase.IDLE
        self.arrival = self.target = None
        self.pad = self.reason = None
        self.departing = departing
        self.closed_attempt = False
        self.exit = None
        self.drop = None
        self.settlement = None
        self.approach_after = None
        self.glide_ended = False
        self.deadline = None

    def _system(self, entry, system_name):
        name = normal_name(entry.get("StarSystem") or system_name)
        address = positive_int(entry.get("SystemAddress"))
        if address is not None:
            self.system = address
        elif name and name != self.system_name:
            self.system = name
        if name:
            self.system_name = name
        return self.system

    def journal(self, entry, system_name=None):
        event = str(entry.get("event", "")).casefold()
        stamp = event_time(entry)
        main_menu = event == "music" and entry.get("MusicTrack") == "MainMenu"
        landed = event == "touchdown" and entry.get("PlayerControlled") is True
        if stamp is None or stamp < self.boundary:
            return
        if not (event in RESET_EVENTS or ARRIVAL_EVENTS or DOCK_EVENTS or main_menu or landed):
            return
        if stamp < self.last_event and event not in ARRIVAL_EVENTS:
            return
        # Older arrival records are useful only as the second half of a live pair.
        if stamp < self.last_event and (event == "supercruiseexit" or self.exit is None):
            return
        fingerprint = (stamp, event, entry.get("MarketID"), entry.get("StationName"),
                       entry.get("SystemAddress"), entry.get("BodyID"), entry.get("Body"),
                       entry.get("Name"), entry.get("Type"), entry.get("LandingPad"),
                       entry.get("Reason"))
        if fingerprint in self.seen:
            return
        self.seen.append(fingerprint)
        self.last_event = max(self.last_event, stamp)
        system = self.system if stamp < self.last_event else self._system(entry, system_name)
        if event in RESET_EVENTS or main_menu or landed:
            departing = event in {"docked", "undocked"} or entry.get("Docked") is True
            self.reset(departing=departing)
            self.boundary = stamp
            self.gliding = False
            if main_menu or event == "shutdown":
                self.session_open = False
            elif event in {"loadgame", "startup"}:
                self.session_open = True
            if event in {"loadgame", "startup", "location"} or main_menu or event == "shutdown":
                self.blocked = self.gliding = False
            return
        if event in ARRIVAL_EVENTS:
            self._arrival_event(event, stamp, entry, system)
        else:
            self._attempt_event(event, entry, system, stamp)

    def _arrival_event(self, event, stamp, entry, system):
        if entry.get("Taxi") or entry.get("Multicrew"):
            self.reset()
            self.boundary = stamp
            return
        if event == "supercruiseexit":
            # Keep only precursors for this crossing, not the previous exit's evidence.
            previous_exit = self.exit[0] if self.exit else float("-inf")
            drop, settlement = self.drop, self.settlement
            self.reset()
            if drop and drop[0] > previous_exit:
                self.drop = drop
            if settlement and settlement[0] > previous_exit:
                self.settlement = settlement
            if self.snapshot <= stamp:
                self.blocked = False
            self.exit = (stamp, entry, system)
            if str(entry.get("BodyType", "")).casefold() == "station":
                # Journal timestamps have second precision. Wait until the inclusive
                # window has closed before showing a lower-confidence fallback.
                self.deadline = stamp + DROP_WINDOW + 1
        elif event == "supercruisedestinationdrop":
            self.drop = (stamp, entry, system)
        else:
            self.settlement = (stamp, entry, system)
        if not self.departing:
            self._recognise_arrival()

    def _recognise_arrival(self, *, fallback=False):
        if self.exit is None:
            return
        exit_time, exit_entry, system = self.exit
        target = None
        approach_after = None
        matching_drop = (
            self.drop and self.drop[2] in (system, self.system_name, None)
            and abs(self.drop[0] - exit_time) <= DROP_WINDOW
        )
        if matching_drop and positive_int(self.drop[1].get("MarketID")):
            target = Destination.from_entry(self.drop[1], system, "Type", "Type_Localised")
        elif self.settlement and self.settlement[2] == system:
            stamp, settlement, _ = self.settlement
            address = positive_int(exit_entry.get("SystemAddress"))
            body = exit_entry.get("BodyID")
            if (address is not None and address == settlement.get("SystemAddress")
                    and type(body) is int and body == settlement.get("BodyID")
                    and abs(stamp - exit_time) <= SETTLEMENT_WINDOW
                    and positive_int(settlement.get("MarketID"))):
                target = Destination.from_entry(settlement, system, "Name", "Name_Localised")
                approach_after = max(exit_time + GLIDE_STABILISATION, stamp)
        if target is None and fallback:
            station = Destination.from_entry(exit_entry, system, "Body")
            if not matching_drop or station.matches(
                Destination.from_entry(self.drop[1], system, "Type", "Type_Localised")
            ):
                if station.names and station.system is not None:
                    target = station
        if target is None:
            return
        self.deadline = None
        if self.closed_attempt:
            self.approach_after = approach_after
            self.arrival = self.target = target
            self.phase = Phase.APPROACH
            return
        if self.phase in (Phase.IDLE, Phase.APPROACH):
            self.approach_after = approach_after
            self.arrival = self.target = target
            self.phase = Phase.APPROACH
        elif self.target is not None and self.target.matches(target):
            self.approach_after = approach_after
            self.arrival = self.target.acquire(target)

    def advance(self, now):
        if self.deadline is not None and now >= self.deadline:
            self.deadline = None
            self._recognise_arrival(fallback=True)

    def _attempt_event(self, event, entry, system, stamp):
        target = Destination.from_entry(entry, system, "StationName", "StationName_Localised")
        if self.snapshot >= stamp and (self.blocked or self.gliding):
            return
        if event == "dockingrequested":
            if target.market is None and not (target.names and system is not None):
                return
            self.arrival = self.arrival if self.arrival and self.arrival.matches(target) else None
            self.target = target
            self.departing = self.closed_attempt = False
            self.phase = Phase.PENDING
            self.pad = self.reason = None
            self.deadline = None
            return
        if (event == "dockingdenied" and entry.get("Reason") == "Distance"
                and self.phase == Phase.IDLE and self.target is None and not self.closed_attempt
                and self.session_open and stamp > self.boundary and not (self.blocked or self.gliding)
                and (self.snapshot < self.boundary or self.in_main_ship)
                and not (entry.get("Taxi") or entry.get("Multicrew"))
                and (target.market is not None or (target.names and system is not None))):
            # Frontier can reject an out-of-range request without logging a request event.
            self.target = target
            self.departing = False
            self.deadline = None
        if self.departing or self.closed_attempt or self.target is None or not self.target.matches(target):
            return
        self.target = self.target.acquire(target)
        if self.arrival and self.arrival.matches(target):
            self.arrival = self.arrival.acquire(target)
        if event == "dockinggranted" and self.phase in (Phase.APPROACH, Phase.PENDING, Phase.GRANTED):
            self.pad = positive_int(entry.get("LandingPad"))
            self.phase = Phase.GRANTED if self.pad is not None else Phase.PENDING
            self.reason = None
        elif event == "dockingdenied":
            self.phase = Phase.DENIED
            self.pad = None
            self.reason = entry.get("Reason")
        elif event in ("dockingcancelled", "dockingtimeout") and self.phase in (
            Phase.PENDING, Phase.GRANTED, Phase.DENIED
        ):
            self.closed_attempt = True
            self.target = self.arrival
            self.phase = Phase.APPROACH if self.arrival else Phase.IDLE
            self.pad = self.reason = None

    def dashboard(self, entry):
        stamp = event_time(entry)
        flags, flags2 = entry.get("Flags"), entry.get("Flags2", 0)
        if (stamp is None or stamp < max(self.last_event, self.snapshot)
                or type(flags) is not int or type(flags2) is not int):
            return
        if self.exit is not None and stamp == self.exit[0]:
            flags &= ~(1 << 4)
        self.snapshot = stamp
        self.in_main_ship = bool(flags & MAIN_SHIP_FLAG)
        self.blocked = bool(flags & BLOCK_FLAGS or flags2 & BLOCK_FLAGS2)
        was_gliding = self.gliding
        self.gliding = bool(flags2 & GLIDE_FLAG)
        if self.exit is not None and was_gliding and self.in_main_ship and not (self.gliding or self.blocked):
            self.glide_ended = True
        if self.blocked:
            # A supercruise snapshot can precede the exit of a targeted drop.
            # Keep a not-yet-consumed precursor but remove any active approach.
            keep_precursors = bool(flags & (1 << 4)) and self.exit is None
            drop, settlement = self.drop, self.settlement
            self.reset(departing=self.departing or bool(flags & 1))
            self.boundary = max(self.boundary, stamp)
            if keep_precursors:
                self.drop, self.settlement = drop, settlement

    @property
    def visible(self):
        if self.phase == Phase.APPROACH:
            if self.gliding:
                return False
            if self.approach_after is not None and (
                self.blocked or not self.in_main_ship
                or (not self.glide_ended and self.snapshot < self.approach_after)
            ):
                return False
        if self.blocked and self.snapshot >= self.last_event:
            return False
        return self.phase in (Phase.APPROACH, Phase.GRANTED, Phase.DENIED)
