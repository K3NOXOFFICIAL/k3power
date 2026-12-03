"""Tests for zenpower policy + learner (no hardware). Run: python3 -m unittest -v (in this dir)."""
import datetime as dt
import gzip
import os
import tempfile
import unittest
import zlib

import learn
import policy

MON_NOON = dt.datetime(2026, 11, 30, 12, 0)  # a Monday
GUARD_HOT = 82.0


def cfg(**over):
    return policy.sanitize(policy.merge({"mode": "live"}, over), GUARD_HOT)


def ctx(**over):
    c = {"now": 1000.0, "dt": MON_NOON, "temp_c": 60.0, "slope_c_per_10s": 0.0, "util": 2.0,
         "profile": "zenbook-eco", "fan_mode": "auto", "ac": True, "battery_pct": 80,
         "guard_engaged": False, "battery_guard": False, "guard_hot_c": GUARD_HOT,
         "gpu_busy": False, "boost_proc": False}
    c.update(over)
    return c


def cell(p90, n=600, trips=0):
    return {"n": n, "temp_p90": p90, "trips": trips}


class Priority(unittest.TestCase):
    def test_guard_engaged_is_hands_off(self):
        act, mem = policy.decide(ctx(util=90, guard_engaged=True), cfg(), {}, {"seen_real": "zenbook-eco"})
        self.assertIsNone(act["profile"])
        self.assertEqual(act["layer"], "guard")

    def test_battery_guard_is_hands_off(self):
        act, _ = policy.decide(ctx(ac=False, battery_guard=True, util=90), cfg(), {}, {})
        self.assertIsNone(act["profile"])
        self.assertEqual(act["layer"], "battery")

    def test_mode_off_does_nothing(self):
        act, _ = policy.decide(ctx(util=90, temp_c=85), cfg(mode="off"), {}, {})
        self.assertIsNone(act["profile"])
        self.assertIsNone(act["fan"])

    def test_guard_restore_is_not_manual(self):
        mem = {"seen_real": "zenbook-balanced", "applied": "zenbook-balanced", "last_switch": 0}
        _, mem = policy.decide(ctx(profile="zenbook-cool", guard_engaged=True), cfg(), {}, mem)
        act, mem = policy.decide(ctx(profile="zenbook-balanced", now=2000.0), cfg(), {}, mem)
        self.assertNotEqual(act["layer"], "manual")
        self.assertIsNone(act["feedback"])

    def test_decide_does_not_mutate_mem(self):
        mem = {"seen_real": "zenbook-eco"}
        policy.decide(ctx(util=90), cfg(), {}, mem)
        self.assertEqual(mem, {"seen_real": "zenbook-eco"})


class Adaptive(unittest.TestCase):
    def test_heavy_on_ac_goes_balanced_not_performance(self):
        model = {"feedback": {"ac|heavy": 4}}  # user asked for more: bias +1
        act, _ = policy.decide(ctx(util=95), cfg(), model, {"seen_real": "zenbook-eco"})
        self.assertEqual(act["profile"], "zenbook-balanced")

    def test_performance_only_when_allowed(self):
        model = {"feedback": {"ac|heavy": 4}}
        act, _ = policy.decide(ctx(util=95), cfg(allow_performance=True), model, {"seen_real": "zenbook-eco"})
        self.assertEqual(act["profile"], "zenbook-performance")

    def test_never_performance_on_battery(self):
        model = {"feedback": {"bat|heavy": 4}}
        act, _ = policy.decide(ctx(util=95, ac=False), cfg(allow_performance=True), model,
                               {"seen_real": "zenbook-eco"})
        self.assertEqual(act["profile"], "zenbook-balanced-battery")

    def test_battery_low_caps_at_eco(self):
        act, _ = policy.decide(ctx(util=95, ac=False, battery_pct=10, profile="zenbook-powersave"), cfg(), {},
                               {"seen_real": "zenbook-powersave"})
        self.assertEqual(act["profile"], "zenbook-eco")

    def test_dwell_up_blocks_quick_second_step(self):
        mem = {"seen_real": "zenbook-eco", "applied": "zenbook-eco", "last_switch": 950.0}
        act, _ = policy.decide(ctx(util=95), cfg(), {}, mem)
        self.assertIsNone(act["profile"])
        self.assertIn("dwell", act["reason"])
        act, _ = policy.decide(ctx(util=95, now=1100.0), cfg(), {}, mem)
        self.assertEqual(act["profile"], "zenbook-balanced")

    def test_learned_prediction_steps_down(self):
        model = {"cells": {"ac|zenbook-balanced|heavy": cell(85.0), "ac|zenbook-balanced-battery|heavy": cell(76.0)}}
        act, _ = policy.decide(ctx(util=95), cfg(), model, {"seen_real": "zenbook-eco"})
        self.assertEqual(act["profile"], "zenbook-balanced-battery")

    def test_guard_trips_make_cell_hotter(self):
        model = {"cells": {"ac|zenbook-balanced|heavy": cell(75.0, trips=2)}}
        self.assertEqual(policy.predict_temp(model, "ac", "zenbook-balanced", "heavy"), 79.0)
        act, _ = policy.decide(ctx(util=95), cfg(), model, {"seen_real": "zenbook-eco"})
        self.assertEqual(act["profile"], "zenbook-balanced-battery")

    def test_young_cell_is_ignored(self):
        model = {"cells": {"ac|zenbook-balanced|heavy": cell(90.0, n=60)}}
        self.assertIsNone(policy.predict_temp(model, "ac", "zenbook-balanced", "heavy"))

    def test_live_temperature_steps_below_current(self):
        mem = {"seen_real": "zenbook-balanced", "applied": "zenbook-balanced", "last_switch": 0}
        act, _ = policy.decide(ctx(util=95, profile="zenbook-balanced", temp_c=79, slope_c_per_10s=0.5),
                               cfg(), {}, mem)
        self.assertEqual(act["profile"], "zenbook-balanced-battery")

    def test_classify_hysteresis(self):
        self.assertEqual(policy.classify(30, None), "light")
        self.assertEqual(policy.classify(33, None), "medium")
        self.assertEqual(policy.classify(28, "medium"), "medium")
        self.assertEqual(policy.classify(25, "medium"), "light")
        self.assertEqual(policy.classify(2, None, gpu_busy=True), "medium")
        self.assertEqual(policy.classify(30, None, boost_proc=True), "heavy")


class Manual(unittest.TestCase):
    def test_override_after_auto_switch_records_feedback_and_holds(self):
        mem = {"seen_real": "zenbook-cool", "applied": "zenbook-cool", "last_switch": 900.0}
        act, mem = policy.decide(ctx(util=20, profile="zenbook-balanced"), cfg(), {}, mem)
        self.assertEqual(act["layer"], "manual")
        self.assertEqual(act["feedback"], ("ac|light", 1))
        act, _ = policy.decide(ctx(util=95, profile="zenbook-balanced", now=1500.0), cfg(), {}, mem)
        self.assertEqual(act["layer"], "manual")
        self.assertIsNone(act["profile"])
        act, _ = policy.decide(ctx(util=2, profile="zenbook-balanced", now=1000.0 + 31 * 60), cfg(), {}, mem)
        self.assertEqual(act["layer"], "adaptive")

    def test_feedback_is_clamped_and_biases(self):
        model = {}
        for _ in range(10):
            model = policy.feedback_apply(model, "ac|light", -1)
        self.assertEqual(model["feedback"]["ac|light"], -policy.FEEDBACK_MAX)
        self.assertEqual(policy.model_bias(model, "ac", "light"), -2)


class Shadow(unittest.TestCase):
    def test_shadow_tracks_virtual_profile_without_repeating(self):
        c = cfg(mode="shadow")
        act, mem = policy.decide(ctx(util=95), c, {}, {"seen_real": "zenbook-eco"})
        self.assertEqual(act["profile"], "zenbook-balanced")
        self.assertEqual(mem["virtual"], "zenbook-balanced")
        self.assertIsNone(mem.get("applied"))
        act, _ = policy.decide(ctx(util=95, now=1300.0), c, {}, mem)
        self.assertIsNone(act["profile"])
        self.assertNotEqual(act["layer"], "manual")


class Clamps(unittest.TestCase):
    def test_sanitize_never_loosens_guard(self):
        c = policy.sanitize({"temp_target_c": 95, "fan": {"on_c": 99, "off_c": 98, "min_hold_s": 1},
                             "dwell_up_s": 0, "mode": "bogus"}, GUARD_HOT)
        self.assertEqual(c["temp_target_c"], GUARD_HOT - 3)
        self.assertEqual(c["fan"]["on_c"], GUARD_HOT - 1)
        self.assertLessEqual(c["fan"]["off_c"], c["fan"]["on_c"] - 4)
        self.assertGreaterEqual(c["fan"]["min_hold_s"], 15)
        self.assertGreaterEqual(c["dwell_up_s"], 30)
        self.assertEqual(c["mode"], "shadow")

    def test_target_respects_ec_cut_even_with_high_guard(self):
        c = policy.sanitize({"temp_target_c": 99}, 99.0)
        self.assertLessEqual(c["temp_target_c"], policy.EC_CUT_C - 9)


class Fan(unittest.TestCase):
    def test_boost_on_hold_then_release(self):
        c = cfg()
        act, mem = policy.decide(ctx(temp_c=80), c, {}, {})
        self.assertEqual(act["fan"], "full")
        act, mem = policy.decide(ctx(temp_c=65, fan_mode="full", now=1030.0), c, {}, mem)
        self.assertIsNone(act["fan"])  # min hold 60 s
        act, mem = policy.decide(ctx(temp_c=65, fan_mode="full", now=1061.0), c, {}, mem)
        self.assertEqual(act["fan"], "auto")

    def test_no_release_while_between_thresholds(self):
        c = cfg()
        _, mem = policy.decide(ctx(temp_c=80), c, {}, {})
        act, _ = policy.decide(ctx(temp_c=75, fan_mode="full", now=2000.0), c, {}, mem)
        self.assertIsNone(act["fan"])

    def test_slope_pre_boost(self):
        act, _ = policy.decide(ctx(temp_c=75, slope_c_per_10s=4.0), cfg(), {}, {})
        self.assertEqual(act["fan"], "full")
        self.assertIn("pre-boost", act["fan_reason"])
        act, _ = policy.decide(ctx(temp_c=70, slope_c_per_10s=4.0), cfg(), {}, {})
        self.assertIsNone(act["fan"])

    def test_quiet_schedule_raises_threshold_but_keeps_safety(self):
        c = cfg(schedules=[{"name": "q", "enabled": True, "days": "", "from": "00:00", "to": "23:59",
                            "fan_boost": False}])
        act, _ = policy.decide(ctx(temp_c=80, slope_c_per_10s=5), c, {}, {})
        self.assertIsNone(act["fan"])
        act, _ = policy.decide(ctx(temp_c=81), c, {}, {})
        self.assertEqual(act["fan"], "full")

    def test_manual_fan_change_is_respected(self):
        c = cfg()
        _, mem = policy.decide(ctx(temp_c=80), c, {}, {})
        act, mem = policy.decide(ctx(temp_c=80, fan_mode="auto", now=1010.0), c, {}, mem)
        self.assertIsNone(act["fan"])
        act, _ = policy.decide(ctx(temp_c=80, fan_mode="auto", now=1100.0), c, {}, mem)
        self.assertIsNone(act["fan"])

    def test_full_set_by_someone_else_is_left_alone(self):
        act, _ = policy.decide(ctx(temp_c=50, fan_mode="full"), cfg(), {}, {})
        self.assertIsNone(act["fan"])


class Schedule(unittest.TestCase):
    RULE = {"name": "night", "enabled": True, "days": "mon", "from": "23:00", "to": "07:00",
            "max_profile": "zenbook-eco", "fan_boost": False}

    def test_window_crossing_midnight_belongs_to_start_day(self):
        c = {"schedules": [self.RULE]}
        self.assertIsNotNone(policy.active_schedule(dt.datetime(2026, 11, 30, 23, 30), c))  # Mon
        self.assertIsNotNone(policy.active_schedule(dt.datetime(2026, 12, 1, 6, 0), c))     # Tue early
        self.assertIsNone(policy.active_schedule(dt.datetime(2026, 12, 1, 8, 0), c))
        self.assertIsNone(policy.active_schedule(dt.datetime(2026, 12, 1, 23, 30), c))      # Tue night

    def test_schedule_caps_profile(self):
        c = cfg(schedules=[dict(self.RULE, days="")])
        act, _ = policy.decide(ctx(util=95, profile="zenbook-powersave", dt=dt.datetime(2026, 11, 30, 23, 30)), c, {},
                               {"seen_real": "zenbook-powersave"})
        self.assertEqual(act["profile"], "zenbook-eco")
        self.assertEqual(act["layer"], "schedule")

    def test_disabled_or_bad_rule_is_ignored(self):
        self.assertIsNone(policy.active_schedule(MON_NOON, {"schedules": [dict(self.RULE, enabled=False)]}))
        self.assertIsNone(policy.active_schedule(MON_NOON, {"schedules": [{"enabled": True, "from": "x"}]}))


class ReviewFixes(unittest.TestCase):
    def test_no_step_up_while_hot_even_if_cooling(self):  # H1
        mem = {"seen_real": "zenbook-cool", "applied": "zenbook-cool", "last_switch": 0}
        act, _ = policy.decide(ctx(util=95, profile="zenbook-cool", temp_c=79.5, slope_c_per_10s=-0.2),
                               cfg(), {}, mem)
        self.assertIsNone(act["profile"])

    def test_no_profile_write_near_guard_hot(self):  # H2
        mem = {"seen_real": "zenbook-balanced", "applied": "zenbook-balanced", "last_switch": 0}
        act, _ = policy.decide(ctx(util=95, profile="zenbook-balanced", temp_c=81, slope_c_per_10s=1),
                               cfg(), {}, mem)
        self.assertIsNone(act["profile"])
        self.assertIn("no write", act["reason"])

    def test_shadow_fan_never_invents_manual_override(self):  # M1
        c = cfg(mode="shadow")
        _, mem = policy.decide(ctx(temp_c=80), c, {}, {})
        act, mem = policy.decide(ctx(temp_c=80, now=1010.0), c, {}, mem)
        self.assertNotIn("fan_manual_until", mem)
        act, mem = policy.decide(ctx(temp_c=65, now=1100.0), c, {}, mem)
        self.assertEqual(act["fan"], "auto")

    def test_late_manual_change_is_not_feedback(self):  # M3
        mem = {"seen_real": "zenbook-cool", "applied": "zenbook-cool", "last_switch": 0}
        act, _ = policy.decide(ctx(util=20, profile="zenbook-balanced", now=5000.0), cfg(), {}, mem)
        self.assertEqual(act["layer"], "manual")
        self.assertIsNone(act["feedback"])

    def test_unreadable_profile_is_not_manual(self):  # M4
        mem = {"seen_real": "zenbook-cool", "applied": "zenbook-cool", "last_switch": 0}
        act, mem = policy.decide(ctx(profile=None), cfg(), {}, mem)
        self.assertEqual(act["layer"], "unknown")
        self.assertNotIn("manual_until", mem)

    def test_malformed_config_falls_back(self):
        import daemon
        orig = daemon.CONFIG
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            f.write('{"fan": null, "class_map": 3}')
        try:
            daemon.CONFIG = f.name
            self.assertEqual(daemon.load_config(82.0)["mode"], "shadow")
        finally:
            daemon.CONFIG = orig
            os.unlink(f.name)


HEADER = "ts,ac,platform,pl1_w,z_acpitz,util_pct,fan_rpm,pkg_w,bat_w\n"


def rows(n, temp=70, util=80, pl1=12, platform="balanced", start=0):
    return "".join(f"2026-11-30 10:{(start + i) // 60 % 60:02d}:{(start + i) % 60:02d},1,{platform},{pl1},"
                   f"{temp},{util},5400,11.5,0\n" for i in range(n))


class Learner(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, name, members):
        path = os.path.join(self.tmp.name, name)
        with open(path, "wb") as f:
            for m in members:
                f.write(m)
        return path

    def test_fit_maps_pl1_to_profile_and_skips_settling(self):
        path = self._write("a.csv.gz", [gzip.compress((HEADER + rows(400)).encode())])
        model, st = learn.fit([path])
        c = model["cells"]["ac|zenbook-balanced|heavy"]
        self.assertEqual(st["rows"], 400)
        self.assertEqual(c["n"], 400 - learn.SETTLE_S)
        self.assertEqual(c["temp_p90"], 70.0)
        self.assertEqual(c["pkg_w"], 11.5)

    def test_damaged_member_is_skipped_and_later_members_survive(self):
        good1 = gzip.compress((HEADER + rows(200)).encode())
        bad = gzip.compress(rows(300, temp=99).encode())
        bad = bad[:len(bad) // 2] + b"\x00" * 64  # power cut mid-write
        good2 = gzip.compress(rows(300, temp=71, start=500).encode())
        path = self._write("b.csv.gz", [good1, bad, good2])
        _, st = learn.fit([path])
        self.assertGreaterEqual(st["rows"], 500)
        self.assertTrue(st["last"].startswith("2026-11-30 10:"))

    def test_damaged_member_does_not_swallow_next_member(self):  # M2 (reviewer fuzz case)
        # small chunks make "decode runs on into the next member for more than one chunk" deterministic
        orig, learn.CHUNK = learn.CHUNK, 64
        try:
            bad = gzip.compress(rows(400, temp=99).encode())
            good = gzip.compress(rows(50, temp=71, start=600).encode())
            lost = 0
            for cut in range(len(bad) // 2, len(bad) - 8, 37):
                path = self._write("f.csv.gz", [gzip.compress(HEADER.encode()), bad[:cut], good])
                lost += ",71," not in "".join(learn._lines(path))
            self.assertEqual(lost, 0)
        finally:
            learn.CHUNK = orig

    def test_single_member_truncated_at_end_keeps_prefix(self):
        z = zlib.compressobj(wbits=31)
        data = z.compress((HEADER + rows(2000)).encode()) + z.flush(zlib.Z_SYNC_FLUSH)
        path = self._write("c.csv.gz", [data])  # no gzip trailer: still being written
        _, st = learn.fit([path])
        self.assertGreater(st["rows"], 1900)

    def test_implausible_watts_are_dropped(self):
        path = self._write("d.csv.gz", [gzip.compress(
            (HEADER + rows(300).replace(",11.5,", ",1135.0,")).encode())])
        model, _ = learn.fit([path])
        self.assertIsNone(model["cells"]["ac|zenbook-balanced|heavy"]["pkg_w"])

    def test_online_update_trip_and_merge_keep_feedback(self):
        m = learn.update(learn.empty(), "ac|zenbook-cool|light", 70.0)
        for _ in range(10):
            m = learn.update(m, "ac|zenbook-cool|light", 80.0)
        self.assertGreater(m["cells"]["ac|zenbook-cool|light"]["temp_p90"], 75.0)
        m = learn.trip(m, "ac|zenbook-cool|light")
        m = policy.feedback_apply(m, "ac|light", 1)
        fitted = {"version": 1, "cells": {"ac|zenbook-cool|light": {"n": 900, "temp_p90": 72.0}}, "feedback": {}}
        merged = learn.merge_fit(m, fitted)
        self.assertEqual(merged["cells"]["ac|zenbook-cool|light"]["trips"], 1)
        self.assertEqual(merged["cells"]["ac|zenbook-cool|light"]["temp_p90"], 72.0)
        self.assertEqual(merged["feedback"], {"ac|light": 1})


if __name__ == "__main__":
    unittest.main()
