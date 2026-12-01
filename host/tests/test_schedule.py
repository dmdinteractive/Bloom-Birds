"""Nightly schedule: park before the exhibit power goes off, start again in the morning.

Runs against the simulated PD Steppers, with a fake wall clock so a whole night takes seconds.
The simulator follows the firmware's rules for the position record: "dirty" while a motor moves,
trusted ("clean") only after 2 s at rest outside the show.
"""
import asyncio
import datetime as dt
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from kinetic.config import Config, relayout_motors  # noqa: E402
from kinetic.engine import Engine  # noqa: E402
from kinetic.transport import SimTransport  # noqa: E402


@pytest.fixture
def rig(tmp_path):
    cfg = Config(tmp_path / "config.json")
    cfg.data["motors"] = relayout_motors(cfg.motors, 3, "line")
    travel_steps = int(cfg.mech["travel_mm"] * cfg.steps_per_mm)
    tx = SimTransport(cfg.motor_count, cfg.node_config_args(), unassigned=0,
                      state_path=tmp_path / "nodes.json", travel_steps=travel_steps)
    eng = Engine(cfg, tx, tmp_path / "shows")
    clock = {"now": dt.datetime(2026, 12, 1, 14, 0)}
    eng.clock = lambda: clock["now"]
    tx.start()
    yield cfg, tx, eng, clock
    tx.stop()


def at(clock, h, m, day=1):
    clock["now"] = dt.datetime(2026, 12, day, h, m)


def schedule(cfg, park="18:00", wake="09:00", on=True):
    cfg.data["schedule"] = {"enabled": on, "park": park, "wake": wake}


def test_night_window_including_across_midnight(rig):
    cfg, tx, eng, clock = rig
    schedule(cfg, "18:00", "09:00")
    night = lambda h, m: eng.is_night(dt.datetime(2026, 12, 1, h, m))  # noqa: E731
    assert night(18, 0) and night(23, 59) and night(0, 0) and night(8, 59)
    assert not night(9, 0) and not night(12, 0) and not night(17, 59)
    schedule(cfg, "01:00", "05:00")                 # a window inside one day
    assert night(1, 0) and night(4, 59) and not night(5, 0) and not night(0, 59)
    schedule(cfg, "09:00", "09:00")                 # same time twice = off
    assert not eng.sched_enabled()
    cfg.data["schedule"] = {"enabled": True, "park": "nonsense", "wake": "09:00"}
    assert not eng.sched_enabled()


def test_park_overnight_power_cut_and_morning_start(rig):
    cfg, tx, eng, clock = rig

    async def go():
        runner = asyncio.create_task(eng.run())
        at(clock, 17, 58)
        schedule(cfg)
        await asyncio.wait_for(eng.autostart(), 30)
        await asyncio.sleep(4)                          # the show is running, birds below the top
        assert eng.armed and eng.mode == "play"
        assert any((a or 0) > 5 for a in eng.actual_mm())

        eng.sched_check()                               # 17:58: day, nothing happens
        assert eng.sched_state == ""
        at(clock, 18, 0)
        eng.sched_check()                               # 18:00: park
        assert eng.sched_state == "parking"
        await asyncio.wait_for(eng._sched_task, 60)
        assert eng.sched_state == "parked"
        assert not eng.armed
        for i in range(cfg.motor_count):
            st = eng.node_by_id(i)["status"]
            assert st.has("rec_clean"), i
            assert abs(eng.actual_mm()[i]) < 2.0, (i, eng.actual_mm()[i])
        assert any("Parked for the night: 3/3" in e["msg"] for e in eng.events)

        # Exhibit power off at 18:30, with the worst case: the last-instant save fails.
        at(clock, 18, 30)
        tx.power_cut(save_works=False)
        await asyncio.sleep(1.5)
        eng.sched_check()
        for i in range(cfg.motor_count):
            st = eng.node_by_id(i)["status"]
            assert st.has("homed") and st.has("restored"), i
        assert not eng.armed                            # nothing moves overnight

        at(clock, 9, 0, day=2)
        eng.sched_check()                               # 09:00: start
        await asyncio.wait_for(eng._sched_task, 30)
        assert eng.armed and eng.mode == "play"
        runner.cancel()
    asyncio.run(go())


def test_controller_restart_at_night_stays_parked(rig):
    cfg, tx, eng, clock = rig

    async def go():
        runner = asyncio.create_task(eng.run())
        at(clock, 2, 0)
        schedule(cfg)
        await asyncio.wait_for(eng.autostart(), 30)
        assert eng.startup == "parked for the night"
        await asyncio.wait_for(eng._sched_task, 60)
        assert not eng.armed and eng.sched_state == "parked"
        runner.cancel()
    asyncio.run(go())


def test_manual_run_at_night_is_left_alone_until_the_next_change(rig):
    cfg, tx, eng, clock = rig

    async def go():
        runner = asyncio.create_task(eng.run())
        at(clock, 20, 0)
        schedule(cfg, on=False)
        await asyncio.wait_for(eng.autostart(), 30)     # schedule off: plays as before
        assert eng.armed and eng.mode == "play"
        schedule(cfg)                                    # switched on in the evening
        eng.sched_check()
        eng.sched_check()
        assert eng.armed and eng.mode == "play"          # does not park until the next 18:00
        assert eng.sched_next() == "start at 09:00"
        runner.cancel()
    asyncio.run(go())


def test_wake_waits_for_birds_that_are_still_unpowered(rig):
    cfg, tx, eng, clock = rig

    async def go():
        runner = asyncio.create_task(eng.run())
        at(clock, 17, 59)
        schedule(cfg)
        await asyncio.wait_for(eng.autostart(), 30)
        at(clock, 18, 0)
        eng.sched_check()
        await asyncio.wait_for(eng._sched_task, 60)
        assert eng.sched_state == "parked"

        with tx._lock:                                   # exhibit power still off at 09:00
            boards, tx.nodes = tx.nodes, []
        await asyncio.sleep(2.5)
        at(clock, 9, 0, day=2)
        eng.sched_check()
        await asyncio.sleep(3)
        assert eng.sched_state == "waking" and not eng.armed

        with tx._lock:                                   # 09:20: power comes on
            for nd in boards:
                nd.boot()
            tx.nodes = boards
        await asyncio.wait_for(eng._sched_task, 30)
        assert eng.armed and eng.mode == "play"
        runner.cancel()
    asyncio.run(go())
