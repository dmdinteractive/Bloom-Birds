"""Playback engine: turns the show (a looping move) into a synchronized 50 Hz stream of
motor positions, and manages the motors (discovery, config, homing, safety).

Flow every tick:
    move/hold source -> heights (0..1) -> crossfade -> millimetres -> Limiter
    -> microsteps -> one broadcast FRAME for all motors.
"""
from __future__ import annotations

import asyncio
import copy
import datetime as dt
import json
import logging
import re
import threading
import time
from collections import deque
from pathlib import Path

from . import motion as M
from . import protocol as P
from .config import KINDS, Config, default_motors, is_preset_layout, relayout_motors, write_atomic

log = logging.getLogger("kinetic.engine")


def starter_show() -> dict:
    """What the sculpture does on first boot: one gentle flap."""
    return {"name": "default", "moves": [M.default_move("flap")]}


class MoveSource:
    """Plays the show's move on a loop. Keeps its own count of flaps, so changing the
    seconds-per-flap while it runs changes the pace without making the birds jump."""

    def __init__(self, engine: "Engine", t0: float):
        self.engine, self.last, self.phase = engine, t0, 0.0

    def eval(self, now: float) -> list[float]:
        e = self.engine
        move = e.move()
        self.phase += max(0.0, now - self.last) / max(1e-3, move["period"])
        self.last = now
        return M.eval_move(move, self.phase, e.cfg.motor_count, e.bird_order())


class HoldSource:
    def __init__(self, values: list[float]):
        self.values = list(values)

    def eval(self, now: float) -> list[float]:
        return self.values


class Engine:
    def __init__(self, cfg: Config, transport, shows_dir: Path):
        self.cfg = cfg
        self.tx = transport
        self.shows_dir = Path(shows_dir)
        self.shows_dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.nodes: dict[str, dict] = {}
        self.bridge: dict | None = None
        self.events: deque = deque(maxlen=60)
        self.show: dict = {}
        self.load_show(cfg.data.get("active_show", "default"))

        n = cfg.motor_count
        self.limiter = self._new_limiter(n)
        self.last_norm = [0.0] * n
        self.out_mm = [0.0] * n
        self.out_v = [0.0] * n
        self.desired_mm = [0.0] * n
        self.armed = False
        self.mode = "idle"            # idle | play | hold | park
        self.source = HoldSource([0.0] * n)
        self.fade_from = None         # (source, start, duration)
        self.show_rev = 0             # bumps when the show is saved (other screens reload)
        self.seq = 0
        self.disarm_frames = 0
        self.startup = "waiting"
        self._started = time.monotonic()
        self.vclock = 0.0             # show clock, seconds
        # Position memory on the Pi side: last known good position of every node (by MAC),
        # so a node that reboots on its own (while the Pi keeps running) can be told where it was.
        self.last_known: dict[str, tuple[int, float]] = {}   # mac -> (microsteps, monotonic time)
        self._restore_sent: dict[str, float] = {}
        self._old_fw_warned: set[str] = set()
        # Motor Setup wizard state (one motor at a time), shared by the editor and the panel
        self.wizard: dict | None = None
        self._wiz_task: asyncio.Task | None = None
        # Nightly schedule (see scheduler()): "" | "parking" | "parked" | "waking"
        self.clock = dt.datetime.now          # local wall clock; tests swap in a fake one
        self.sched_state = ""
        self._sched_night: bool | None = None  # night/day as of the last check (None = not decided yet)
        self._sched_task: asyncio.Task | None = None

        transport.on_packet = self._on_packet
        transport.on_bridge = self._on_bridge

    # ================================================================ events
    def event(self, msg: str, level: str = "info"):
        self.events.append({"t": time.time(), "msg": msg, "level": level})
        getattr(log, "warning" if level == "warn" else "info")(msg)

    # ================================================================ nodes
    def _on_packet(self, mac: str, rssi: int, pkt: bytes):
        st = P.parse_status(pkt)
        if not st:
            if len(pkt) >= 4 and pkt[:2] == P.MAGIC and pkt[3] == P.T_STATUS and pkt[2] != P.VERSION \
                    and mac not in self._old_fw_warned:
                self._old_fw_warned.add(mac)
                self.event(f"Node {mac} runs firmware for protocol v{pkt[2]} (this controller needs v{P.VERSION}). "
                           "Re-flash it with the current node.ino.", "warn")
            return
        with self.lock:
            prev = self.nodes.get(mac)
            if prev and st.uptime_s + 2 < prev["status"].uptime_s:
                self.event(f"{self.mname(st.id)} ({mac}) rebooted", "warn")
            if prev and not prev["status"].has("slip") and st.has("slip"):
                self.event(f"{self.mname(st.id)} encoder disagrees with steps (slipping?)", "warn")
            if prev and not prev["status"].has("home_failed") and st.has("home_failed"):
                self.event(f"{self.mname(st.id)} homing failed", "warn")
            if prev is None:
                self.event(f"Found motor node {mac} (id {'unassigned' if st.id == P.ID_UNASSIGNED else st.id})")
            if prev and not prev["status"].has("pos_lost") and st.has("pos_lost") and st.id != P.ID_UNASSIGNED:
                self.event(f"{self.mname(st.id)} does not know its position (it was moving when power was lost)", "warn")
            if prev and not prev["status"].has("restored") and st.has("restored"):
                self.event(f"{self.mname(st.id)} recovered its position from memory")
            now = time.monotonic()
            self.nodes[mac] = {"mac": mac, "rssi": rssi, "status": st, "seen": now}
            if st.has("homed"):
                self.last_known[mac] = (st.enc if st.enc is not None else st.pos, now)
        self._maybe_restore(mac, st)

    # Only this node rebooted (the Pi kept running): give it its last known position. The node
    # snaps that to the exact spot with its encoder, so it only has to be within half a turn.
    RESTORE_MAX_AGE_S = 120.0

    def _maybe_restore(self, mac: str, st: P.Status):
        if st.has("homed") or st.has("homing") or not st.has("calibrated") or st.id == P.ID_UNASSIGNED:
            return
        if self.cfg.mech["home_mode"] != "memory" or (self.wizard and self.wizard.get("mac") == mac):
            return
        known = self.last_known.get(mac)
        now = time.monotonic()
        if not known or now - known[1] > self.RESTORE_MAX_AGE_S or now - self._restore_sent.get(mac, 0) < 2.0:
            return
        self._restore_sent[mac] = now
        self.send_cmd(P.C_RESTORE, mac=mac, args=[int(known[0])])
        self.event(f"{self.mname(st.id)} rebooted; restoring its position from the controller's memory")

    def _on_bridge(self, info: P.BridgeInfo):
        self.bridge = {"mac": info.mac, "channel": info.channel, "fw": info.fw, "tx_ok": info.tx_ok,
                       "tx_fail": info.tx_fail, "rx": info.rx_count, "seen": time.monotonic()}

    @staticmethod
    def mname(i: int) -> str:
        return "unassigned node" if i == P.ID_UNASSIGNED else f"M{i + 1}"

    def online_nodes(self) -> list[dict]:
        now = time.monotonic()
        with self.lock:
            return [n for n in self.nodes.values() if now - n["seen"] < 2.0]

    def node_by_id(self, i: int) -> dict | None:
        best = None
        for n in self.online_nodes():
            if n["status"].id == i and (best is None or n["seen"] > best["seen"]):
                best = n
        return best

    def actual_mm(self) -> list[float | None]:
        """Where each motor reports it is, in mm (None if its board isn't reporting)."""
        out = []
        for i in range(self.cfg.motor_count):
            n = self.node_by_id(i)
            out.append(n["status"].pos / self.cfg.spu(i) if n else None)
        return out

    def _new_limiter(self, n: int) -> M.Limiter:
        lim = M.Limiter(n, [self.cfg.vmax(i) for i in range(n)], [self.cfg.amax(i) for i in range(n)], tolerance=0.5)
        lim.tol_relative = True
        return lim

    # ---- node commands
    def send_cmd(self, cmd: int, target: int = P.TARGET_ALL, mac: str | None = None, args=None):
        self.tx.send(P.pack_cmd(cmd, target, P.mac_bytes(mac) if mac else None, args))

    def push_config(self, target: int = P.TARGET_ALL):
        """Send settings to one motor id, or to every configured motor id. Always addressed per
        motor, because direction settings can differ per motor (and a node that sees its
        direction settings change forgets its taught top)."""
        ids = range(self.cfg.motor_count) if target == P.TARGET_ALL else [target]
        for i in ids:
            self.send_cmd(P.C_CONFIG, i, args=self.cfg.node_config_args(i))
        self.event("Sent motor settings to " + ("all motors" if target == P.TARGET_ALL else f"M{target + 1}"))

    def push_limits(self, target: int = P.TARGET_ALL):
        """Re-send the taught limits (the nodes keep their own copy; this keeps them in step
        with the config, e.g. after microstepping changes)."""
        ids = range(self.cfg.motor_count) if target == P.TARGET_ALL else [target]
        for i in ids:
            if not self.cfg.motors[i].get("commissioned"):
                continue
            if self.cfg.motors[i].get("bottom_fs"):
                self.send_cmd(P.C_SET_LIMITS, i, args=[1, 0, self.cfg.bottom_usteps(i)])

    def home(self, target: int = P.TARGET_ALL):
        if self.armed:
            self.arm(False)
        self.send_cmd(P.C_HOME, target)
        self.event("Homing " + ("all motors" if target == P.TARGET_ALL else f"M{target + 1}"))

    def set_zero(self, target: int = P.TARGET_ALL):
        self.send_cmd(P.C_SET_ZERO, target, args=[0])
        self.event("Set current position as home (zero) on " + ("all motors" if target == P.TARGET_ALL else f"M{target + 1}"))

    def jog(self, target: int, dist: float, free: bool = False, speed: float | None = None):
        """Relative move in the motor's own units (mm, degrees, revolutions).
        free=True ignores the soft limits (only while teaching them)."""
        if self.armed:
            self.event("Disarm before jogging", "warn")
            return
        if target == P.TARGET_ALL:
            for i in range(self.cfg.motor_count):
                self.jog(i, dist, free, speed)
            return
        spu = self.cfg.spu(target)
        v = speed if speed else self.cfg.jog_speed(target)
        self.send_cmd(P.C_JOG, target, args=[int(dist * spu), int(v * spu), 1 if free else 0])

    def identify(self, mac: str):
        self.send_cmd(P.C_IDENTIFY, mac=mac)

    def assign(self, mac: str, new_id: int):
        self.send_cmd(P.C_SET_ID, mac=mac, args=[int(new_id)])
        self.event(f"Assigned node {mac} as {self.mname(new_id)}")
        if 0 <= new_id < self.cfg.motor_count and self.cfg.mech["home_mode"] == "memory" \
                and self.cfg.motors[new_id].get("node_mac") not in (None, mac) and not self.wizard:
            self.event(f"Run Motor Setup for {self.mname(new_id)}: this board has not been set up for that position", "warn")

    def enable(self, target: int, on: bool):
        self.send_cmd(P.C_ENABLE, target, args=[1 if on else 0])

    def stop_nodes(self):
        self.arm(False)
        self.send_cmd(P.C_STOP)

    # ================================================================ show
    def move(self) -> dict:
        """The move the show loops (one for now; the list leaves room for more)."""
        return self.show["moves"][0]

    def bird_order(self) -> list[int]:
        """Each motor's place in line for the delay between birds. Only motors that have been
        set up take a place, so one bird on the bench and five in the space run the same show."""
        setup = [bool(m.get("commissioned")) for m in self.cfg.motors]
        if not any(setup):
            return list(range(len(setup)))
        order, k = [], 0
        for on in setup:
            order.append(k)
            k += 1 if on else 0
        return order

    def fit(self) -> dict:
        """How the move sits against each bird's speed and acceleration limits."""
        n = self.cfg.motor_count
        active = [bool(m.get("commissioned")) for m in self.cfg.motors]
        if not any(active):
            active = [True] * n
        return M.move_fit(self.move(), [self.cfg.travel(i) for i in range(n)], [self.cfg.vmax(i) for i in range(n)],
                          [self.cfg.amax(i) for i in range(n)], active)

    def show_path(self, name: str) -> Path:
        safe = "".join(ch for ch in name if ch.isalnum() or ch in "-_ ").strip() or "show"
        return self.shows_dir / f"{safe}.json"

    def load_show(self, name: str = "default"):
        p = self.show_path(name)
        loaded = None
        if p.exists():
            try:
                loaded = json.loads(p.read_text())
            except (OSError, ValueError) as e:
                bad = p.with_suffix(".corrupt")
                p.replace(bad)
                self.event(f"Show file {p.name} was unreadable ({e}); moved to {bad.name}", "warn")
            if isinstance(loaded, dict) and "moves" not in loaded:
                # a show from the earlier clip-and-timeline software: keep the file, start fresh
                old = p.with_name(p.stem + ".old-format.json")
                p.replace(old)
                self.event(f"Show file {p.name} is from the earlier software; kept as {old.name}", "warn")
                loaded = None
        if isinstance(loaded, dict):
            self.show = {"name": name, "moves": [M.clean_move(m) for m in loaded.get("moves") or [] if isinstance(m, dict)]}
        else:
            self.show = starter_show()
            self.show["name"] = name
            write_atomic(p, json.dumps(self.show, indent=2))
        if not self.show["moves"]:
            self.show["moves"] = [M.default_move("flap")]
        self.cfg.data["active_show"] = name

    def save_show(self, show: dict):
        moves = [M.clean_move(m) for m in show.get("moves") or [] if isinstance(m, dict)] or [M.default_move("flap")]
        self.show = {"name": self.show.get("name", "default"), "moves": moves}
        write_atomic(self.show_path(self.show["name"]), json.dumps(self.show, indent=2))
        self.show_rev += 1

    def set_move(self, **knobs):
        """Change knobs of the move (from a screen): takes effect at once, saved to disk."""
        self.save_show({"moves": [{**self.move(), **knobs}] + self.show["moves"][1:]})

    # ================================================================ playback control
    def _switch(self, source, fade: float):
        now = self.vclock
        # keep the old motion running underneath a true crossfade; if a fade is already
        # in progress, freeze its current look instead of nesting fades
        current = HoldSource(self.last_norm) if self.fade_from else self.source
        self.fade_from = (current, now, max(0.0, fade)) if fade > 0 else None
        self.source = source

    def play(self):
        """Run the show: ease from wherever the birds are into the move, then loop it."""
        self.mode = "play"
        self._switch(MoveSource(self, self.vclock), 3.0)
        self.event(f"Playing \"{M.MOVES[self.move()['type']]['label']}\"")

    def hold(self):
        self.mode = "hold"
        self._switch(HoldSource(self.last_norm), 0)

    def hold_at(self, values: list[float], fade: float = 0.0):
        """Go to fixed heights (0..1 per motor) and stay there."""
        n = self.cfg.motor_count
        self.mode = "hold"
        self._switch(HoldSource((list(values) + [0.0] * n)[:n]), fade)

    def park(self):
        """Wind everything up to home, at the motors' max speed/accel."""
        self.mode = "park"
        self._switch(HoldSource([0.0] * self.cfg.motor_count), 0)
        self.event("Parking: moving all birds to the top")

    def arm(self, on: bool):
        if on and self.wizard:
            self.event("Finish or cancel Motor Setup before enabling the show", "warn")
            return
        if on and not self.armed:
            act = self.actual_mm()
            start = [a if a is not None else x for a, x in zip(act, self.out_mm)]
            self.limiter.reset(start)
            self.out_mm = list(start)
            self.last_norm = [self._mm_to_norm(i, v) for i, v in enumerate(start)]
            # blend from where the motors really are into whatever is playing
            self.fade_from = (HoldSource(self.last_norm), self.vclock, 3.0)
            self.armed = True
            self.event("ARMED: motors follow the show")
        elif not on and self.armed:
            self.armed = False
            self.disarm_frames = 25
            self.event("Disarmed: motors hold position")

    # ================================================================ tick
    def _mm_to_norm(self, i: int, mm: float) -> float:
        tr = self.cfg.travel(i)
        return M.clamp((mm - self.cfg.trim(i)) / tr) if tr > 0 else 0.0

    def _norm_to_mm(self, i: int, v: float) -> float:
        return min(max(v * self.cfg.travel(i) + self.cfg.trim(i), 0.0), self.cfg.travel(i))

    def resize(self):
        """Call after motor count / mechanics change."""
        n = self.cfg.motor_count
        self.limiter = self._new_limiter(n)
        self.limiter.reset([0.0] * n)
        self.last_norm = [0.0] * n
        self.out_mm = [0.0] * n
        self.out_v = [0.0] * n
        self.desired_mm = [0.0] * n
        self.fade_from = None
        if self.mode in ("hold", "park", "idle"):
            self.source = HoldSource([0.0] * n)

    def tick(self, dt: float):
        self.vclock += dt
        now = self.vclock
        n = self.cfg.motor_count
        self.limiter.vmax = [self.cfg.vmax(i) for i in range(n)]
        self.limiter.amax = [self.cfg.amax(i) for i in range(n)]

        norm = self.source.eval(now)
        if len(norm) != n:
            norm = (list(norm) + [0.0] * n)[:n]
        if self.fade_from:
            src, start, dur = self.fade_from
            w = (now - start) / dur if dur > 0 else 1.0
            if w >= 1.0:
                self.fade_from = None
            else:
                prev = src.eval(now)
                prev = (list(prev) + [0.0] * n)[:n]
                norm = M.blend(prev, norm, w)
        self.last_norm = norm
        self.desired_mm = [self._norm_to_mm(i, v) for i, v in enumerate(norm)]
        hi = [self.cfg.travel(i) for i in range(n)]
        out_x, out_v = self.limiter.step(self.desired_mm, dt, [0.0] * n, hi)
        self.out_mm, self.out_v = out_x, out_v

        if self.armed:
            self._send_frame(P.FF_ENABLE)
        elif self.disarm_frames > 0:
            self.disarm_frames -= 1
            self._send_frame(0)

    def _send_frame(self, flags: int):
        targets = []
        for i, (x, v) in enumerate(zip(self.out_mm, self.out_v)):
            spu = self.cfg.spu(i)
            targets.append((x * spu, v * spu))
        self.seq = (self.seq + 1) & 0xFFFF
        self.tx.send(P.pack_frame(self.seq, flags, targets))

    async def run(self):
        period = 1.0 / float(self.cfg.data.get("frame_rate", 50))
        nxt = time.monotonic()
        last = nxt
        while True:
            now = time.monotonic()
            try:
                self.tick(min(0.1, now - last) or period)
            except Exception:  # noqa: BLE001 - never let a bad show file kill the loop
                log.exception("tick failed")
                self.hold()
            last = now
            nxt += period
            delay = nxt - time.monotonic()
            if delay < -0.5:
                nxt = time.monotonic()
            await asyncio.sleep(max(0.0, delay))

    # ================================================================ startup
    async def autostart(self):
        cfg = self.cfg
        self.startup = "waiting for bridge"
        while not self.tx.connected:
            await asyncio.sleep(0.5)
        self.event(f"Bridge connected ({self.tx.port_name})")
        self.startup = "waiting for motors"
        # wait for the motors that have been set up; empty positions (no board yet) don't hold things up
        want = {i for i, m in enumerate(cfg.motors) if m.get("commissioned")} or set(range(cfg.motor_count))
        t0 = time.monotonic()
        while time.monotonic() - t0 < 15:
            have = {n["status"].id for n in self.online_nodes()}
            if want <= have:
                break
            await asyncio.sleep(0.5)
        have = {n["status"].id for n in self.online_nodes()}
        missing = sorted(want - have)
        if missing:
            self.event(f"Motors not found: {', '.join(str(m) for m in missing)}", "warn")
        self.push_config()
        await asyncio.sleep(0.8)

        mode = cfg.mech["home_mode"]
        if mode == "memory":
            # Nothing to drive into: each motor recovered its position at power-up.
            self.startup = "checking positions"
            self.push_limits()
            await asyncio.sleep(1.0)
            for i in sorted(have):
                if i == P.ID_UNASSIGNED:
                    continue
                n = self.node_by_id(i)
                if not n:
                    continue
                st = n["status"]
                setup_mac = cfg.motors[i].get("node_mac")
                if cfg.motors[i].get("commissioned") and setup_mac and setup_mac != n["mac"]:
                    self.event(f"M{i + 1} is now driven by a different board ({n['mac']}) than the one that was set up "
                               f"({setup_mac}). Run Motor Setup for M{i + 1}.", "warn")
                if st.has("homed"):
                    continue
                if not st.has("calibrated"):
                    self.event(f"M{i + 1} has not been set up yet: Setup > Motor Setup", "warn")
                else:
                    self.event(f"M{i + 1} position unknown: run Motor Setup > Find top", "warn")
        elif mode != "manual" and cfg.data.get("auto_home", True):
            self.startup = "homing"
            self.home()
            await asyncio.sleep(1.0)
            deadline = time.monotonic() + float(cfg.mech["home_timeout_s"]) + 10
            while time.monotonic() < deadline:
                sts = [self.node_by_id(i) for i in have]
                if all(s and (s["status"].has("homed") or s["status"].has("home_failed")) for s in sts):
                    break
                await asyncio.sleep(0.5)
        elif mode == "manual" and cfg.data.get("assume_home_at_boot"):
            self.set_zero()
            await asyncio.sleep(0.5)

        homed = [i for i in range(cfg.motor_count) if (s := self.node_by_id(i)) and s["status"].has("homed")]
        if len(homed) < len(want):
            self.event(f"Only {len(homed)}/{len(want)} set-up motors know their position; the rest will not move", "warn")
        if self.sched_enabled() and self.is_night():
            # The controller (re)started during the night: stay parked until the wake time.
            self._sched_night = True
            self.startup = "parked for the night"
            self._sched_start(self._sched_park(), "parking")
        elif cfg.data.get("autoplay", True) and homed:
            if self.sched_enabled():
                self._sched_night = False
            self.startup = "running"
            self.arm(True)
            self.play()
        else:
            self.startup = "ready (autoplay off)" if homed else "not homed"


    # ================================================================ nightly schedule
    #
    # The exhibit power goes off every night, usually while the show is running. A board only
    # saves a trusted position when it is at rest and NOT following the show (or in the last
    # instant before its power dies, which can fail). So before the power goes off:
    #   park time: wind every bird up to the top, then release the show. Each board sees its bird
    #              at rest for 2 s and saves a trusted position. The log confirms it per bird.
    #   overnight: the boards lose power and come back with that position; nothing moves.
    #   wake time: once the set-up birds are back online and know their position, run the show.
    # Only the change from day to night (or back) does anything, so a tech can still press Run
    # at night or Park during the day and it stays that way until the next scheduled time.

    SCHED_CHECK_S = 5.0
    WAKE_GRACE_S = 600.0     # at wake, wait this long for every bird before starting without the missing ones

    @staticmethod
    def parse_hhmm(v: str) -> dt.time:
        h, m = str(v).strip().split(":")
        return dt.time(int(h) % 24, int(m) % 60)

    def sched(self) -> dict:
        return {"enabled": False, "park": "18:00", "wake": "09:00", **(self.cfg.data.get("schedule") or {})}

    def sched_enabled(self) -> bool:
        s = self.sched()
        try:
            return bool(s["enabled"]) and self.parse_hhmm(s["park"]) != self.parse_hhmm(s["wake"])
        except (ValueError, KeyError):
            return False

    def is_night(self, now: dt.datetime | None = None) -> bool:
        """True between the park time and the wake time (the window may cross midnight)."""
        s = self.sched()
        t = (now or self.clock()).time().replace(second=0, microsecond=0)
        park, wake = self.parse_hhmm(s["park"]), self.parse_hhmm(s["wake"])
        return park <= t < wake if park < wake else (t >= park or t < wake)

    def sched_next(self) -> str:
        """What the schedule does next, for the screens (e.g. "park at 18:00")."""
        if not self.sched_enabled():
            return ""
        s = self.sched()
        return f"start at {s['wake']}" if self.is_night() else f"park at {s['park']}"

    async def scheduler(self):
        """Runs for as long as the controller does. Checks the clock every few seconds."""
        while True:
            try:
                self.sched_check()
            except Exception:  # noqa: BLE001 - a bad setting must never stop the controller
                log.exception("schedule check failed")
            await asyncio.sleep(self.SCHED_CHECK_S)

    def sched_check(self):
        if not self.sched_enabled():
            self._sched_night = None
            if self._sched_task and not self._sched_task.done():
                self._sched_task.cancel()
            self.sched_state = ""
            return
        night = self.is_night()
        if self._sched_night is None:          # just switched on (or just started): act at the next change
            self._sched_night = night
            return
        if night == self._sched_night:
            return
        self._sched_night = night
        if night:
            self._sched_start(self._sched_park(), "parking")
        else:
            self._sched_start(self._sched_wake(), "waking")

    def _sched_start(self, coro, state: str):
        if self._sched_task and not self._sched_task.done():
            self._sched_task.cancel()
        self.sched_state = state

        async def runner():
            try:
                await coro
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001
                log.exception("scheduled %s failed", state)
                self.event(f"Scheduled {state} failed (see the controller log)", "warn")
        self._sched_task = asyncio.get_running_loop().create_task(runner())

    def _ready_ids(self) -> list[int]:
        """Set-up birds that are online and know their position."""
        out = []
        for i in range(self.cfg.motor_count):
            n = self.node_by_id(i)
            if n and time.monotonic() - n["seen"] < 2.0 and n["status"].has("homed"):
                out.append(i)
        return out

    def _wanted_ids(self) -> list[int]:
        return [i for i, m in enumerate(self.cfg.motors) if m.get("commissioned")] or list(range(self.cfg.motor_count))

    async def _sched_park(self):
        s = self.sched()
        if self.wizard:
            self.event("Nightly park skipped: Motor Setup is open", "warn")
            self.sched_state = "parked"
            return
        ready = self._ready_ids()
        if not ready:
            self.event("Nightly park: no birds online; nothing to move", "warn")
            self.arm(False)
            self.sched_state = "parked"
            return
        self.event(f"Nightly park ({s['park']}): moving the birds to the top")
        self.arm(True)
        self.park()
        # time for the slowest bird to wind its whole travel, plus margin
        longest = max((self.cfg.travel(i) / max(1.0, self.cfg.vmax(i)) for i in ready), default=10.0)
        def at_top_now():
            act = self.actual_mm()
            return all(act[i] is not None and abs(act[i] - self.desired_mm[i]) < 2.0
                       and abs(self.out_mm[i] - self.desired_mm[i]) < 0.5 for i in self._ready_ids())
        at_top = await self._wait_for(lambda: self.mode != "park" or at_top_now(), longest * 2 + 30)
        if self.mode != "park":
            self.event("Nightly park interrupted: someone changed the show", "warn")
            self.sched_state = ""
            return
        if not at_top:
            self.event("Nightly park: not every bird reached the top in time", "warn")
        # Release the show so each board is at rest outside the show and saves a trusted position.
        self.arm(False)
        def clean(i):
            n = self.node_by_id(i)
            return bool(n and n["status"].has("rec_clean"))
        await self._wait_for(lambda: all(clean(i) for i in self._ready_ids()), 10)
        saved = [i for i in self._ready_ids() if clean(i)]
        unsaved = [self.mname(i) for i in ready if i not in saved]
        msg = f"Parked for the night: {len(saved)}/{len(ready)} birds saved their position. Show starts at {s['wake']}."
        if unsaved:
            msg += f" Not saved: {', '.join(unsaved)}."
        self.event(msg, "warn" if unsaved else "info")
        self.sched_state = "parked"

    async def _sched_wake(self):
        s = self.sched()
        want = set(self._wanted_ids())
        self.event(f"Scheduled start ({s['wake']}): waiting for the birds")
        first_ready = None
        while True:
            if self.armed and self.mode == "play":   # someone already started it
                break
            ready = set(self._ready_ids())
            if want <= ready:
                break
            if ready and first_ready is None:
                first_ready = time.monotonic()
            if first_ready is not None and time.monotonic() - first_ready > self.WAKE_GRACE_S:
                missing = ", ".join(self.mname(i) for i in sorted(want - ready))
                self.event(f"Starting without {missing}: not online or position unknown", "warn")
                break
            await asyncio.sleep(1.0)
        while self.wizard:                   # Motor Setup is open: start once it is closed
            await asyncio.sleep(1.0)
        if not (self.armed and self.mode == "play"):
            self.arm(True)
            self.play()
        self.sched_state = ""
        self.startup = "running"

    # ================================================================ adding / removing motors
    #
    # Motor numbers are positions in the radio frame (M1 = slot 0 ...), so removing a motor from
    # the middle renumbers the ones after it: their boards are told their new number over the
    # radio, and their setup data moves with them.

    def add_motor(self) -> int:
        n = self.cfg.motor_count
        if n >= P.MAX_MOTORS:
            raise ValueError(f"The radio frame holds at most {P.MAX_MOTORS} motors")
        self.arm(False)
        layout = self.cfg.data.get("layout", "line")
        if is_preset_layout(self.cfg.motors, layout):
            motors = relayout_motors(self.cfg.motors, n + 1, layout)
        else:                                   # hand-placed: keep them, put the new one in the middle
            motors = self.cfg.motors + [default_motors(1, layout)[0] | {"id": n, "name": f"M{n + 1}"}]
        self.cfg.data["motors"] = motors
        self.cfg.save()
        self.resize()
        self.event(f"Added motor M{n + 1}")
        return n

    def remove_motors(self, ids: list[int]):
        ids = sorted({int(i) for i in ids if 0 <= int(i) < self.cfg.motor_count}, reverse=True)
        if not ids:
            return
        if len(ids) >= self.cfg.motor_count:
            raise ValueError("Keep at least one motor")
        if self.wizard and self.wizard["motor"] in ids:
            self.wiz_cancel()
        self.arm(False)
        layout = self.cfg.data.get("layout", "line")
        preset = is_preset_layout(self.cfg.motors, layout)
        online = self.online_nodes()
        names = [m["name"] for m in self.cfg.motors]
        for i in ids:                           # highest first, so lower numbers stay valid
            for nd in online:
                sid = nd["status"].id
                if sid == i:
                    self.send_cmd(P.C_SET_ID, mac=nd["mac"], args=[P.ID_UNASSIGNED])
            self.cfg.motors.pop(i)
        # renumber the rest, and tell each remaining board its (possibly new) number
        old_ids = [m["id"] for m in self.cfg.motors]
        for new_id, m in enumerate(self.cfg.motors):
            old = m["id"]
            m["id"] = new_id
            if re.fullmatch(r"M\d+", m.get("name", "")):
                m["name"] = f"M{new_id + 1}"
            if old != new_id:
                for nd in online:
                    if nd["status"].id == old:
                        self.send_cmd(P.C_SET_ID, mac=nd["mac"], args=[new_id])
        if preset:
            self.cfg.data["motors"] = relayout_motors(self.cfg.motors, len(self.cfg.motors), layout)
        self.cfg.save()
        self.resize()
        removed = ", ".join(names[i] for i in sorted(ids))
        moved = sum(1 for o, m in zip(old_ids, self.cfg.motors) if o != m["id"])
        self.event(f"Removed {removed}" + (f"; {moved} motor(s) after it were renumbered" if moved else ""))

    def set_motor_count(self, n: int, force: bool = False):
        """Grow by adding empty slots at the end, or shrink by removing from the end.
        Removing a motor that is set up or has a board reporting needs force=True."""
        n = max(1, min(P.MAX_MOTORS, int(n)))
        cur = self.cfg.motor_count
        if n > cur:
            for _ in range(n - cur):
                self.add_motor()
        elif n < cur:
            drop = list(range(n, cur))
            seen = {nd["status"].id for nd in self.online_nodes()}
            busy = [self.cfg.motors[i]["name"] for i in drop if self.cfg.motors[i].get("commissioned") or i in seen]
            if busy and not force:
                raise ValueError(f"{', '.join(busy)} is set up or has a board; confirm to remove")
            self.remove_motors(drop)

    def remove_unused(self):
        """Remove every motor that hasn't been through Motor Setup and has no board reporting."""
        seen = {nd["status"].id for nd in self.online_nodes()}
        unused = [i for i, m in enumerate(self.cfg.motors) if not m.get("commissioned") and i not in seen]
        if len(unused) >= self.cfg.motor_count:
            unused = unused[1:]                 # always keep one
        self.remove_motors(unused)
        return len(unused)

    # ================================================================ Motor Setup wizard
    #
    # Steps (the UI walks through them; each step is a command below):
    #   start -> direction -> encoder -> top -> bottom -> test -> finish
    # "recover" mode is the short version for a motor that lost its position:
    #   start(recover) -> top -> finish   (keeps the taught bottom)
    #
    # The whole sculpture is disarmed while the wizard runs, so show frames never fight the jogs.

    def _wiz_node(self) -> dict | None:
        w = self.wizard
        if not w:
            return None
        with self.lock:
            n = self.nodes.get(w["mac"])
        return n if n and time.monotonic() - n["seen"] < 2.0 else None

    def _wiz_set(self, **kw):
        if self.wizard is not None:
            self.wizard.update(kw)

    # ---- distances are in mm of cable
    TEST_STEP = 10.0                       # direction test move
    JOG_STEPS = [50, 10, 1]
    SIZE_PRESETS = [20, 25, 30, 40, 50, 60, 80, 100]     # spool diameters offered as buttons

    def _wiz_steps(self, w: dict) -> list[str]:
        if w.get("speed_only"):
            return ["speed", "finish"]
        if w["recover"]:
            return ["top", "finish"]
        return ["spool", "direction", "encoder", "top", "bottom", "test", "speed", "finish"]

    def _wiz_next(self, after: str) -> str:
        steps = self._wiz_steps(self.wizard)
        return steps[min(steps.index(after) + 1, len(steps) - 1)] if after in steps else steps[-1]

    def wiz_start(self, mac: str, motor: int, recover: bool = False, speed_only: bool = False):
        added = False
        if motor == self.cfg.motor_count:       # "New motor" chosen in the wizard
            motor = self.add_motor()
            added = True
            recover = False
        if not 0 <= motor < self.cfg.motor_count:
            raise ValueError("motor out of range")
        with self.lock:
            n = self.nodes.get(mac)
        if not n:
            raise ValueError("node not found")
        self.arm(False)
        self.send_cmd(P.C_STOP)
        for other in self.online_nodes():          # one PD Stepper per motor position
            if other["mac"] != mac and other["status"].id == motor:
                self.send_cmd(P.C_SET_ID, mac=other["mac"], args=[P.ID_UNASSIGNED])
                self.event(f"Node {other['mac']} released from M{motor + 1}")
        if n["status"].id != motor:
            self.assign(mac, motor)
        m = self.cfg.motors[motor]
        recover = bool(recover and m.get("commissioned") and m.get("bottom_fs"))
        speed_only = bool(speed_only and m.get("commissioned") and not recover and not added)
        self.wizard = {"mac": mac, "motor": motor, "recover": recover, "speed_only": speed_only,
                       "step": "speed" if speed_only else "top" if recover else "spool",
                       "busy": False, "msg": "", "error": "", "speed": None,
                       "dir_tested": False, "encoder_ok": False, "top_set": False, "bottom_mm": None,
                       "test_done": False, "was_commissioned": bool(m.get("commissioned")), "added": added}
        self._wiz_later(self._wiz_prepare())
        self.event(("Motor Setup (find home)" if recover else "Speed test" if speed_only else "Motor Setup")
                   + f" started for M{motor + 1}")

    async def _wiz_prepare(self):
        w = self.wizard
        i = w["motor"]
        await self._wait_for(lambda: (n := self._wiz_node()) and n["status"].id == i, 5.0)
        self.push_config(i)
        await asyncio.sleep(0.3)
        if not w["recover"] and not w.get("speed_only"):
            self.send_cmd(P.C_SET_LIMITS, i, args=[0, 0, 0])   # free to move while teaching
        self.enable(i, True)

    def _wiz_later(self, coro):
        if self._wiz_task and not self._wiz_task.done():
            self._wiz_task.cancel()

        async def runner():
            self._wiz_set(busy=True, error="")
            try:
                await coro
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - report in the wizard instead of crashing
                log.exception("wizard step failed")
                self._wiz_set(error=str(e))
            finally:
                self._wiz_set(busy=False)
        try:
            self._wiz_task = asyncio.get_running_loop().create_task(runner())
        except RuntimeError:          # no loop (unit tests calling directly)
            asyncio.run(runner())

    async def _wait_for(self, cond, timeout: float) -> bool:
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            if cond():
                return True
            await asyncio.sleep(0.1)
        return False

    async def _wiz_move_and_wait(self, dist: float, free: bool, speed: float | None = None, timeout: float = 30):
        i = self.wizard["motor"]
        self.jog(i, dist, free=free, speed=speed)
        await asyncio.sleep(0.5)
        ok = await self._wait_for(lambda: (n := self._wiz_node()) and not n["status"].has("moving"), timeout)
        await asyncio.sleep(0.3)
        return ok

    def wiz_spool(self, size: float | None = None):
        """Step 1: the spool's diameter (how much cable one turn winds)."""
        w = self.wizard
        if not w or w["busy"]:
            return
        i = w["motor"]
        m = self.cfg.motors[i]
        if size:
            m["size"] = min(500.0, max(5.0, float(size)))
        self.cfg.save()
        self.push_config(i)
        self.enable(i, True)
        self._wiz_set(step=self._wiz_next("spool"), msg=f"Spool diameter {self.cfg.size(i):g} mm.", error="")
        self.event(f"M{i + 1}: spool diameter set to {self.cfg.size(i):g} mm")

    def wiz_jog(self, dist: float):
        w = self.wizard
        if not w or w["busy"]:
            return
        # While teaching, the limits are off; in recover mode only the home is re-taught, so
        # the motor may also need to go past the old (unknown) zero.
        self.jog(w["motor"], dist, free=True)

    def wiz_direction_test(self):
        w = self.wizard
        if not w:
            return
        i = w["motor"]
        d, unit, info = self.TEST_STEP, self.cfg.unit(i), self.cfg.kind_info(i)

        async def go():
            self._wiz_set(msg=f"Moving {d:g} {unit}. Watch which way it goes.")
            await self._wiz_move_and_wait(d, free=True)
            self._wiz_set(dir_tested=True, msg=f"Did it {info['positive']}?")
        self._wiz_later(go())

    def wiz_direction_answer(self, correct: bool):
        w = self.wizard
        if not w or not w["dir_tested"]:
            return
        i = w["motor"]
        d, unit = self.TEST_STEP, self.cfg.unit(i)

        async def go():
            if correct:
                self._wiz_set(msg=f"Direction is correct. Returning {d:g} {unit}.")
                await self._wiz_move_and_wait(-d, free=True)
            else:
                m = self.cfg.motors[i]
                # flipping the motor also flips how the encoder relates to steps
                m["invert_dir"] = not self.cfg.motor_flag(i, "invert_dir")
                m["invert_encoder"] = not self.cfg.motor_flag(i, "invert_encoder")
                self.cfg.save()
                self.push_config(i)
                await asyncio.sleep(0.5)
                self.enable(i, True)
                self.event(f"M{i + 1}: direction reversed")
                self._wiz_set(msg=f"Direction reversed. Returning {d:g} {unit}.")
                await self._wiz_move_and_wait(d, free=True)    # it went the other way: come back in the new sense
            self._wiz_set(step="encoder", msg="")
        self._wiz_later(go())

    def wiz_encoder_check(self):
        w = self.wizard
        if not w:
            return
        i = w["motor"]
        spu, unit = self.cfg.spu(i), self.cfg.unit(i)

        async def go():
            n = self._wiz_node()
            if not n:
                raise RuntimeError("Motor is not reporting. Check power and the radio link.")
            mag = n["status"].magnet_state
            if mag in ("none", "unknown"):
                raise RuntimeError("No encoder magnet detected. Check the magnet on the back of the motor shaft.")
            dist = 2 * self.TEST_STEP
            for attempt in range(2):
                self._wiz_set(msg=f"Checking the encoder: moving {dist:g} {unit} and back.")
                st0 = self._wiz_node()["status"]
                await self._wiz_move_and_wait(dist, free=True)
                st1 = self._wiz_node()["status"]
                dpos, denc = st1.pos - st0.pos, (st1.enc or 0) - (st0.enc or 0)
                await self._wiz_move_and_wait(-dist, free=True)
                if abs(dpos) < dist * spu * 0.5:
                    raise RuntimeError("The motor did not move. Check the motor wiring and supply voltage.")
                ratio = denc / dpos
                if abs(ratio - 1) < 0.15:
                    note = " (magnet is weak: move it closer)" if mag == "weak" else \
                           " (magnet is very strong: move it a little further)" if mag == "strong" else ""
                    self._wiz_set(encoder_ok=True, step=self._wiz_next("encoder"), msg="Encoder OK" + note)
                    return
                if abs(ratio + 1) < 0.15 and attempt == 0:
                    m = self.cfg.motors[i]
                    m["invert_encoder"] = not self.cfg.motor_flag(i, "invert_encoder")
                    self.cfg.save()
                    self.push_config(i)
                    await asyncio.sleep(0.5)
                    self.enable(i, True)
                    self.event(f"M{i + 1}: encoder direction reversed")
                    continue
                if abs(ratio) < 0.15:
                    raise RuntimeError("The encoder did not see the shaft turn. The magnet may be loose or missing.")
                raise RuntimeError(f"Encoder and motor disagree (ratio {ratio:.2f}). "
                                   "The motor may be slipping, or the magnet is off-center.")
            raise RuntimeError("Encoder check failed twice.")
        self._wiz_later(go())

    def wiz_set_top(self):
        """Teach the home end: top of a spool, home end of a slide, start angle of an arm."""
        w = self.wizard
        if not w:
            return
        i = w["motor"]
        home = self.cfg.kind_info(i)["home"]

        async def go():
            self.send_cmd(P.C_SET_ZERO, i, args=[0])
            ok = await self._wait_for(lambda: (n := self._wiz_node()) and n["status"].has("homed")
                                      and n["status"].has("calibrated") and abs(n["status"].pos) < 2, 3.0)
            if not ok:
                raise RuntimeError(f"The motor did not confirm the {home} (is the encoder magnet detected?).")
            if w["recover"]:
                self.push_limits(i)
                self._wiz_set(top_set=True, step="finish", msg=f"{home.capitalize()} set. Limits restored.")
            else:
                self._wiz_set(top_set=True, step="bottom", msg=f"{home.capitalize()} set. This is 0 {self.cfg.unit(i)}.")
            self.event(f"M{i + 1}: {home} taught")
        self._wiz_later(go())

    def wiz_set_bottom(self):
        """Teach the far end: bottom of a spool, far end of a slide, end angle of an arm."""
        w = self.wizard
        n = self._wiz_node()
        if not w or not n:
            return
        i = w["motor"]
        st = n["status"]
        ms = self.cfg.mech["microsteps"]
        unit, far, home = self.cfg.unit(i), self.cfg.kind_info(i)["far"], self.cfg.kind_info(i)["home"]
        pos = st.enc if st.enc is not None else st.pos
        dist = pos / self.cfg.spu(i)
        need = 2 * self.TEST_STEP
        if dist < need:
            self._wiz_set(error=f"The {far} must be at least {need:g} {unit} past the {home}.")
            return
        w["bottom_fs"] = pos / ms
        w["bottom_mm"] = round(dist, 1)
        self.send_cmd(P.C_SET_LIMITS, i, args=[1, 0, int(pos)])
        self._wiz_set(step="test", error="", msg=f"{far.capitalize()} set at {dist:.0f} {unit}. Limits are now active.")
        self.event(f"M{i + 1}: {far} taught at {dist:.0f} {unit}")

    def wiz_test(self):
        w = self.wizard
        if not w:
            return
        i = w["motor"]
        unit = self.cfg.unit(i)
        if not w.get("bottom_fs"):
            return
        bottom = w["bottom_mm"]
        info = self.cfg.kind_info(i)
        spd = max(self.cfg.vmax(i) / 6, min(self.cfg.vmax(i) / 3, self.cfg.vmax(i)))

        async def go():
            for label, goal in (("middle", bottom / 2), (info["far"], bottom), (info["home"], 0.0)):
                n = self._wiz_node()
                if not n:
                    raise RuntimeError("Motor stopped reporting during the test.")
                here = n["status"].pos / self.cfg.spu(i)
                self._wiz_set(msg=f"Test move: going to the {label} ({goal:.0f} {unit})")
                await self._wiz_move_and_wait(goal - here, free=False, speed=spd,
                                              timeout=abs(goal - here) / spd + 15)
            self._wiz_set(test_done=True, step=self._wiz_next("test"), msg="Test complete. Check it stopped at the right places.")
        self._wiz_later(go())

    # ---------------------------------------------------------------- speed test
    # Runs the motor (with its real load attached) back and forth over most of its travel at
    # rising speeds, then rising accelerations, until the encoder shows it missed steps. The
    # AS5600 sees where the shaft really is, so a stall shows up as a gap between where the
    # driver stepped to and where the encoder says the shaft went. Suggested limits keep a
    # margin below the last speed and acceleration that ran clean.
    SPEED_MARGIN = 0.7
    ACCEL_MARGIN = 0.6
    TEST_RPM_CAP = 1200          # never test above this motor speed
    TEST_STEP_RATE_CAP = 100000  # microsteps/s, well inside the ESP32-S3 step generator

    def wiz_speed_test(self):
        w = self.wizard
        if not w or w["busy"]:
            return
        i, mac = w["motor"], w["mac"]
        cfg = self.cfg
        spu = cfg.spu(i)
        upr = cfg.unit_per_rev(i)                       # units per motor revolution
        unit = cfg.unit(i)
        spr = cfg.mech["full_steps_per_rev"] * cfg.mech["microsteps"]
        v_cap = min(self.TEST_RPM_CAP / 60 * upr, self.TEST_STEP_RATE_CAP / spu)
        a_cap = 80 * upr                                # 80 motor rev/s²
        if not w.get("bottom_mm") and not cfg.motors[i].get("bottom_fs"):
            self._wiz_set(error="Teach both ends before the speed test.")
            return
        span = w.get("bottom_mm") or cfg.travel(i)
        stroke, start = 0.6 * span, 0.2 * span
        v_now, a_now = cfg.vmax(i), cfg.amax(i)
        base_args = cfg.node_config_args(i)
        mech = cfg.mech
        res = {"levels": [], "v_ok": None, "a_ok": None, "stopped": "", "unit": unit,
               "v_now": round(v_now, 3), "a_now": round(a_now, 3), "running": True,
               # what the test ran with, so a low result can be traced to a setting
               "settings": {"run_current_pct": mech["run_current_pct"], "pd_volts": mech["pd_volts"],
                            "driver_mode": mech.get("driver_mode", "auto"), "microsteps": mech["microsteps"]},
               "rpm_cap": self.TEST_RPM_CAP}
        w["speed"] = res

        def node():
            return self.node_by_id(i)

        def cfg_accel(a):                               # jog accel comes from the node config
            args = list(base_args)
            args[4] = int(a * spu)
            self.send_cmd(P.C_CONFIG, i, args=args)

        async def settle(timeout):
            await asyncio.sleep(0.4)
            ok = await self._wait_for(lambda: (n := node()) and not n["status"].has("moving"), timeout)
            await asyncio.sleep(0.5)                   # a fresh status after stopping
            return ok

        def slipped() -> float:
            n = node()
            if not n or n["status"].enc is None:
                raise RuntimeError("The motor stopped reporting its encoder during the test.")
            return abs(n["status"].enc - n["status"].pos) / spr     # in motor revolutions

        async def resync():
            # take the encoder's word for where the shaft is, so the soft limits stay true
            n = node()
            if n and n["status"].enc is not None:
                self.send_cmd(P.C_SET_ZERO, i, args=[int(n["status"].enc)])
                await asyncio.sleep(0.6)

        async def go_to(pos_units, v, a):
            n = node()
            here = n["status"].pos / spu
            cfg_accel(a)
            await asyncio.sleep(0.3)
            self.jog(i, pos_units - here, free=False, speed=v)
            return await settle(abs(pos_units - here) / max(v, 1e-6) + v / a + 10)

        async def trial(v, a) -> bool:
            """One there-and-back run. True = clean."""
            cfg_accel(a)
            await asyncio.sleep(0.3)
            for d in (stroke, -stroke):
                self.jog(i, d, free=False, speed=v)
                if not await settle(abs(d) / v + v / a + 8):
                    self.send_cmd(P.C_STOP, i)
                    return False
                if slipped() > 0.05:                   # ~18° behind: it missed steps
                    return False
            return True

        async def run():
            ok_v = ok_a = None
            stopped = False
            try:
                self._wiz_set(msg="Moving to the start of the test stroke")
                await go_to(start, v_now * 0.5, a_now)
                if slipped() > 0.05:
                    await resync()
                # 1. top speed. Ramp so the move reaches speed within the first quarter of the
                # stroke; if that fails, try the same speed once with the gentlest ramp the stroke
                # allows, so a too-steep ramp isn't mistaken for a too-high speed.
                async def recover():
                    if slipped() > 0.05:
                        await resync()
                    await go_to(start, v_now * 0.5, a_now)

                gentle = False
                a_clean = a_now
                v = v_now * 0.5
                while v <= v_cap * 1.0001:
                    a = min(a_cap, max(a_now, v * v / ((0.9 if gentle else 0.5) * stroke)))
                    self._wiz_set(msg=f"Speed {v:.0f} {unit}/s ({v / upr * 60:.0f} RPM)")
                    clean = await trial(v, a)
                    res["levels"].append({"phase": "speed", "v": round(v, 2), "a": round(a, 1), "ok": clean})
                    self._wiz_set(speed=res)
                    if not clean and not gentle and a > a_clean * 1.01:
                        await recover()
                        gentle = True
                        a = min(a_cap, max(a_now, v * v / (0.9 * stroke)))
                        self._wiz_set(msg=f"Speed {v:.0f} {unit}/s again with a gentler ramp")
                        clean = await trial(v, a)
                        res["levels"].append({"phase": "speed", "v": round(v, 2), "a": round(a, 1), "ok": clean})
                        self._wiz_set(speed=res)
                    if not clean:
                        res["stopped"] = ("missed steps; reaching a higher speed in this stroke needs more "
                                          "acceleration than the motor has" if a > a_clean * 1.01 else "missed steps")
                        break
                    ok_v = v
                    a_clean = max(a_clean, a)
                    if v >= v_cap * 0.9999:
                        res["stopped"] = "reached the test limit"
                        break
                    v = min(v * 1.3, v_cap)
                if not ok_v:
                    raise RuntimeError("The motor missed steps even at half its current speed limit. "
                                       "Check the load, run current (Setup) and supply voltage.")
                await recover()
                # 2. acceleration, at 80% of the top speed found
                v = ok_v * 0.8
                a = a_clean
                ok_a = a_clean
                while a < a_cap:
                    a = min(a * 1.5, a_cap)
                    self._wiz_set(msg=f"Acceleration {a:.0f} {unit}/s² at {v:.0f} {unit}/s")
                    clean = await trial(v, a)
                    res["levels"].append({"phase": "accel", "v": round(v, 2), "a": round(a, 1), "ok": clean})
                    self._wiz_set(speed=res)
                    if not clean:
                        break
                    ok_a = a
                res["v_ok"], res["a_ok"] = round(ok_v, 2), round(ok_a, 1)
                res["v_save"] = round(ok_v * self.SPEED_MARGIN, 1)
                res["a_save"] = round(ok_a * self.ACCEL_MARGIN, 1)
                res["rpm_save"] = round(res["v_save"] / upr * 60)
                res["rpm_ok"] = round(ok_v / upr * 60)
                # which limit this was: the motor itself, or the ceiling of the test
                res["limit"] = "test" if res["stopped"] == "reached the test limit" else "motor"
                self._wiz_set(msg=f"Clean up to {ok_v:.0f} {unit}/s and {ok_a:.0f} {unit}/s². "
                                  f"Suggested limits keep a margin below that.")
            except asyncio.CancelledError:
                stopped = True                         # the Stop button: don't move again
                res["stopped"] = "stopped by you"
                raise
            finally:
                res["running"] = False
                try:
                    if stopped:
                        await self._wait_for(lambda: (n := node()) and not n["status"].has("moving"), 10)
                        await asyncio.sleep(0.5)
                    if slipped() > 0.05:
                        await resync()
                    self.send_cmd(P.C_CONFIG, i, args=base_args)    # back to the saved limits
                    await asyncio.sleep(0.3)
                    if not stopped:
                        await go_to(start + stroke / 2, v_now * 0.5, a_now)   # park mid-travel
                        self.send_cmd(P.C_CONFIG, i, args=base_args)
                except Exception:  # noqa: BLE001 - never leave the test settings on the node
                    self.send_cmd(P.C_CONFIG, i, args=base_args)
                if self.wizard and self.wizard.get("mac") == mac:
                    self._wiz_set(speed=res)
        self._wiz_later(run())

    def wiz_speed_stop(self):
        w = self.wizard
        if w and w["step"] == "speed" and self._wiz_task and not self._wiz_task.done():
            self.send_cmd(P.C_STOP, w["motor"])
            self._wiz_task.cancel()
            self.event(f"Speed test stopped for M{w['motor'] + 1}")

    def wiz_speed_save(self, use: bool = True):
        """Keep the suggested limits (use=True) or the current ones, then go on."""
        w = self.wizard
        if not w:
            return
        i, r = w["motor"], w.get("speed") or {}
        m = self.cfg.motors[i]
        if use and r.get("v_save"):
            m["max_speed"], m["max_accel"] = r["v_save"], r["a_save"]
            m["speed_test"] = {"v_ok": r["v_ok"], "a_ok": r["a_ok"], "at": time.strftime("%Y-%m-%d %H:%M"),
                               "rpm_ok": r.get("rpm_ok"), "limit": r.get("limit"), "stopped": r.get("stopped"),
                               "settings": r.get("settings")}
            self.cfg.save()
            self.push_config(i)
            self.event(f"M{i + 1} limits set from the speed test: {r['v_save']} {r['unit']}/s, "
                       f"{r['a_save']} {r['unit']}/s²")
        self._wiz_set(step="finish", msg="")

    def wiz_goto(self, step: str):
        """Go back to an earlier step (e.g. re-teach the far end after the test)."""
        w = self.wizard
        if not w or w["busy"]:
            return
        steps = self._wiz_steps(w)
        if step not in steps:
            return
        if step in ("spool", "direction", "encoder", "top", "bottom") and not w["recover"]:
            self.send_cmd(P.C_SET_LIMITS, w["motor"], args=[0, 0, 0])   # free again while teaching
            w["test_done"] = False
        if step in ("spool", "direction"):
            w["dir_tested"] = False
        self._wiz_set(step=step, msg="", error="")

    def wiz_finish(self):
        w = self.wizard
        if not w:
            return
        i = w["motor"]
        m = self.cfg.motors[i]
        if w.get("speed_only"):
            self.cfg.save()
            self.push_config(i)
            self.push_limits(i)
            self.event(f"Speed test finished for M{i + 1}")
            self.wizard = None
            return
        if not w["recover"]:
            if not (w["top_set"] and w.get("bottom_fs")):
                self._wiz_set(error="Teach both ends first.")
                return
            m["bottom_fs"] = round(w["bottom_fs"], 2)
            m["travel_mm"] = None
        # pin this motor's directions so later edits to the Mechanics defaults can't flip it
        # (a node that sees its direction change forgets its taught top)
        m["invert_dir"] = self.cfg.motor_flag(i, "invert_dir")
        m["invert_encoder"] = self.cfg.motor_flag(i, "invert_encoder")
        m["commissioned"] = True
        m["node_mac"] = w["mac"]
        m["commissioned_at"] = time.strftime("%Y-%m-%d %H:%M")
        self.cfg.save()
        self.push_limits(i)
        unit = self.cfg.unit(i)
        self.event(f"M{i + 1} set up" + ("" if w["recover"] else f": travel {self.cfg.travel(i):.0f} {unit}"))
        self.wizard = None

    def wiz_cancel(self):
        w = self.wizard
        if not w:
            return
        if self._wiz_task and not self._wiz_task.done():
            self._wiz_task.cancel()
        i = w["motor"]
        self.send_cmd(P.C_STOP, i)
        if self.cfg.motors[i].get("commissioned"):
            self.push_limits(i)                    # put the previous limits back
        self.event(f"Motor Setup cancelled for M{i + 1}")
        self.wizard = None
        if w.get("added") and i == self.cfg.motor_count - 1 and self.cfg.motor_count > 1 \
                and not self.cfg.motors[i].get("commissioned"):
            self.remove_motors([i])                # the new slot was never set up: take it away again

    def wizard_snapshot(self) -> dict | None:
        w = self.wizard
        if not w:
            return None
        i = w["motor"]
        out = {k: v for k, v in w.items() if k != "bottom_fs"}
        kind, info = "spool", KINDS["spool"]
        spu = self.cfg.spu(i)
        out.update({"steps": self._wiz_steps(w), "kind": kind, "unit": info["unit"], "home": info["home"],
                    "far": info["far"], "positive": info["positive"], "jog_steps": self.JOG_STEPS,
                    "size": self.cfg.size(i), "test_step": self.TEST_STEP})
        n = self._wiz_node()
        if n:
            st = n["status"]
            out["node"] = {"online": True, "pos_mm": round(st.pos / spu, 1),
                           "enc_mm": None if st.enc is None else round(st.enc / spu, 1),
                           "moving": st.has("moving"), "homed": st.has("homed"),
                           "calibrated": st.has("calibrated"), "limits": st.has("limits"),
                           "magnet": st.magnet_state, "id": st.id}
        else:
            out["node"] = {"online": False}
        truth = getattr(self.tx, "truth", None)
        if truth:
            t = truth(w["mac"])
            if t is not None:
                out["sim_drop_mm"] = round(t / spu, 1)
        return out

    # ================================================================ UI snapshot
    def snapshot(self) -> dict:
        now = time.monotonic()
        vnow = self.vclock
        nodes = []
        with self.lock:
            items = list(self.nodes.values())
        for n in sorted(items, key=lambda n: (n["status"].id, n["mac"])):
            st = n["status"]
            # each board reports in microsteps; show it in its motor's units
            spm = self.cfg.spu(st.id) if 0 <= st.id < self.cfg.motor_count else self.cfg.steps_per_mm
            enc_mm = None if st.enc is None else st.enc / spm
            nodes.append({
                "mac": n["mac"], "id": None if st.id == P.ID_UNASSIGNED else st.id,
                "online": now - n["seen"] < 2.0, "rssi": n["rssi"], "flags": st.flag_names(),
                "pos_mm": round(st.pos / spm, 1), "target_mm": round(st.target / spm, 1),
                "enc_mm": None if enc_mm is None else round(enc_mm, 1),
                "err_mm": None if enc_mm is None else round(enc_mm - st.pos / spm, 1),
                "vbus": round(st.vbus_mv / 1000, 2), "sg": st.sg, "uptime": st.uptime_s, "fw": st.fw,
                "magnet": st.magnet_state,
                "lim_mm": [round(st.lim_min / spm, 1), round(st.lim_max / spm, 1)] if st.has("limits") else None,
            })
        src = self.source
        move = self.move()
        bridge = None
        if self.bridge:
            bridge = {**self.bridge, "online": now - self.bridge["seen"] < 3.0}
        return {
            "type": "tick",
            "mode": self.mode, "armed": self.armed, "startup": self.startup,
            "schedule": {**self.sched(), "active": self.sched_enabled(), "state": self.sched_state,
                         "next": self.sched_next(), "clock": self.clock().strftime("%H:%M")},
            "move": move, "phase": round(src.phase % 1.0, 4) if isinstance(src, MoveSource) else None,
            "fit": self.fit(),
            "norm": [round(v, 4) for v in self.last_norm],
            "out_mm": [round(v, 1) for v in self.out_mm],
            "desired_mm": [round(v, 1) for v in self.desired_mm],
            "limited": list(self.limiter.limited),
            "actual_mm": [None if a is None else round(a, 1) for a in self.actual_mm()],
            "nodes": nodes, "bridge": bridge, "link": self.tx.connected, "port": self.tx.port_name,
            "fading": self.fade_from is not None,
            "show_rev": self.show_rev,
            "travel": [round(self.cfg.travel(i), 1) for i in range(self.cfg.motor_count)],
            "commissioned": [bool(m.get("commissioned")) for m in self.cfg.motors],
            "setup_macs": [m.get("node_mac") for m in self.cfg.motors],
            "kinds": [self.cfg.kind(i) for i in range(self.cfg.motor_count)],
            "units": [self.cfg.unit(i) for i in range(self.cfg.motor_count)],
            "vmax": [round(self.cfg.vmax(i), 3) for i in range(self.cfg.motor_count)],
            "amax": [round(self.cfg.amax(i), 3) for i in range(self.cfg.motor_count)],
            "ends": [[self.cfg.kind_info(i)["home"], self.cfg.kind_info(i)["far"]] for i in range(self.cfg.motor_count)],
            "rpm_max": [round(self.cfg.vmax(i) / self.cfg.unit_per_rev(i) * 60) for i in range(self.cfg.motor_count)],
            "speed_test": [m.get("speed_test") for m in self.cfg.motors],
            "home_mode": self.cfg.mech["home_mode"],
            "wizard": self.wizard_snapshot(),
            "sim": bool(getattr(self.tx, "truth", None)),
        }
