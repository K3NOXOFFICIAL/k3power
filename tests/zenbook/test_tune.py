"""Tests for the self-tuner and the false-manual fixes. Run: python3 -I -m unittest -q (in this dir)."""
import unittest

import policy
import tune
from test_policy import GUARD_HOT, cfg, ctx

HOT = 80.0  # live guard hot on kenos-laptop (2026-12-01)


def ucfg(**over):
    return policy.sanitize(policy.merge({"mode": "live"}, over), HOT)


def seeded(**over):
    p, _ = tune.reseed({}, ucfg(**over))
    return p


def obs(**over):
    o = {"now": 10_000.0, "dt_s": 5.0, "owned": True, "temp_f": 60.0, "cls": "medium", "power": "ac",
         "guard_hot": HOT, "guard_trip": False, "fan_full_ours": False, "starved": False,
         "pred_cur": None, "pred_next": None, "switched": False, "pl_ok": True, "pl1_writable": False}
    o.update(over)
    return o


def eff(p, **over):
    return tune.effective(policy.merge({"mode": "live"}, over), p, HOT)


class FalseManual(unittest.TestCase):
    def test_timed_out_own_switch_that_lands_late_is_not_manual(self):
        mem = {"seen_real": "zenbook-cool", "applied": None, "pending": ("zenbook-eco", 1000.0),
               "last_switch": 1000.0}
        act, mem = policy.decide(ctx(profile="zenbook-eco", now=1040.0), cfg(), {}, mem)
        self.assertNotEqual(act["layer"], "manual")
        self.assertNotIn("manual_until", mem)
        self.assertEqual(mem["applied"], "zenbook-eco")

    def test_real_manual_change_still_holds(self):
        mem = {"seen_real": "zenbook-cool", "applied": "zenbook-cool", "pending": ("zenbook-cool", 0.0)}
        act, _ = policy.decide(ctx(profile="zenbook-balanced", now=5000.0), cfg(), {}, mem)
        self.assertEqual(act["layer"], "manual")

    def test_guard_drop_seen_before_its_state_file_is_not_manual(self):
        mem = {"seen_real": "zenbook-balanced", "applied": "zenbook-balanced", "last_switch": 0.0}
        _, mem = policy.decide(ctx(profile="zenbook-balanced", temp_c=GUARD_HOT + 2, now=1000.0), cfg(), {}, mem)
        act, mem = policy.decide(ctx(profile="zenbook-cool", temp_c=58.0, now=1005.0), cfg(), {}, mem)
        self.assertNotEqual(act["layer"], "manual")
        self.assertNotIn("manual_until", mem)

    def test_guard_engaging_clears_a_hold_it_caused(self):
        mem = {"seen_real": "zenbook-cool", "manual_until": 9e9, "manual_since": 1000.0}
        _, mem = policy.decide(ctx(profile="zenbook-cool", guard_engaged=True, now=1030.0), cfg(), {}, mem)
        self.assertNotIn("manual_until", mem)

    def test_guard_fan_change_is_adopted_not_held(self):
        mem = {"fan_set": "auto", "guard_seen": 1000.0, "seen_real": "zenbook-eco"}
        _, mem = policy.decide(ctx(fan_mode="full", now=1020.0), cfg(), {}, mem)
        self.assertNotIn("fan_manual_until", mem)
        self.assertEqual(mem["fan_set"], "full")

    def test_no_fan_release_while_guard_engaged(self):
        mem = {"fan_set": "full", "fan_since": 0.0, "seen_real": "zenbook-cool"}
        act, _ = policy.decide(ctx(fan_mode="full", temp_c=50.0, guard_engaged=True, now=1000.0,
                                   profile="zenbook-cool"), cfg(), {}, mem)
        self.assertIsNone(act["fan"])


class Bounds(unittest.TestCase):
    def test_invariant_holds_for_wild_values(self):
        for on, off, tgt in ((99, 98, 99), (40, 39, 40), (78, 77, 90), (72, 50, 79)):
            c = tune.bound(ucfg(temp_target_c=tgt, fan={"on_c": on, "off_c": off}), HOT)
            f = c["fan"]
            self.assertLessEqual(f["on_c"], HOT - 4)
            self.assertLessEqual(f["off_c"] + 4, f["on_c"])
            self.assertLessEqual(c["temp_target_c"], min(HOT - 5, f["on_c"] + 1))
            self.assertGreaterEqual(c["temp_target_c"], 70.0)

    def test_learned_values_apply_but_stay_bounded(self):
        p = seeded()
        p["values"]["fan.on_c"] = 95.0
        p["values"]["temp_target_c"] = 95.0
        c = eff(p)
        self.assertEqual(c["fan"]["on_c"], HOT - 4)
        self.assertEqual(c["temp_target_c"], HOT - 5)

    def test_learn_off_uses_config_as_set(self):
        p = seeded()
        p["values"]["temp_target_c"] = 71.0
        self.assertEqual(eff(p, learn=False, temp_target_c=74)["temp_target_c"], 74.0)

    def test_user_edit_reseeds_that_key_only(self):
        p = seeded(temp_target_c=75)
        p["values"]["temp_target_c"], p["values"]["fan.off_c"] = 72.0, 66.0
        p, ev = tune.reseed(p, ucfg(temp_target_c=73))
        self.assertEqual(p["values"]["temp_target_c"], 73.0)
        self.assertEqual(p["values"]["fan.off_c"], 66.0)
        self.assertEqual(len(ev), 1)

    def test_pl1_target_bounds(self):
        self.assertEqual(tune.pl1_target(12, 9, "ac", False), 15.0)
        self.assertEqual(tune.pl1_target(12, 9, "bat", False), 12.0)
        self.assertEqual(tune.pl1_target(12, 9, "ac", True), 21.0)
        self.assertEqual(tune.pl1_target(7, -5, "ac", False), 7.0)
        self.assertEqual(tune.pl1_target(10, 0.3, "ac", False), 10.5)


class Rules(unittest.TestCase):
    def run_steps(self, p, seq):
        evs = []
        for o in seq:
            p, ev = tune.step(p, o, eff(p))
            evs += ev
        return p, evs

    def test_guard_trip_lowers_target(self):
        p = seeded(temp_target_c=75)
        p, ev = self.run_steps(p, [obs(guard_trip=True)])
        self.assertEqual(p["values"]["temp_target_c"], 73.0)
        self.assertTrue(any(e["param"] == "temp_target_c" for e in ev))

    def test_danger_has_cooldown(self):
        p = seeded(temp_target_c=75)
        p, _ = self.run_steps(p, [obs(guard_trip=True, now=10_000.0), obs(guard_trip=True, now=10_060.0)])
        self.assertEqual(p["values"]["temp_target_c"], 73.0)

    def test_unowned_peak_teaches_nothing(self):
        p = seeded(temp_target_c=75)
        p, _ = self.run_steps(p, [obs(owned=False, temp_f=HOT)])
        self.assertEqual(p["values"]["temp_target_c"], 75.0)

    def test_clean_loaded_hour_near_target_raises_target(self):
        p = seeded(temp_target_c=74)
        seq = [obs(now=10_000.0 + 5 * i, temp_f=72.0) for i in range(721)]
        p, _ = self.run_steps(p, seq)
        self.assertEqual(p["values"]["temp_target_c"], 74.25)

    def test_cool_loaded_hour_far_below_target_does_not_raise(self):
        p = seeded(temp_target_c=74)
        p, _ = self.run_steps(p, [obs(now=10_000.0 + 5 * i, temp_f=55.0) for i in range(721)])
        self.assertEqual(p["values"]["temp_target_c"], 74.0)

    def boost(self, start, peak, secs=120, temp=70.0):
        seq = [obs(now=start + 5 * i, fan_full_ours=True, temp_f=peak if i == 3 else temp)
               for i in range(secs // 5)]
        return seq + [obs(now=start + secs, fan_full_ours=False, temp_f=temp)]

    def test_hot_boost_moves_boost_earlier(self):
        p = seeded(fan={"on_c": 76, "off_c": 70})
        p, _ = self.run_steps(p, self.boost(10_000.0, HOT - 2))
        self.assertEqual(p["values"]["fan.on_c"], 75.0)

    def test_five_clean_boosts_make_it_quieter(self):
        p = seeded(fan={"on_c": 74, "off_c": 68})
        seq = []
        for k in range(5):
            seq += self.boost(10_000.0 + 1000 * k, 75.0)
        p, _ = self.run_steps(p, seq)
        self.assertEqual(p["values"]["fan.on_c"], 74.25)

    def test_flapping_widens_hysteresis(self):
        p = seeded(fan={"on_c": 76, "off_c": 70, "min_hold_s": 60})
        p, _ = self.run_steps(p, self.boost(10_000.0, 75.0) + self.boost(10_150.0, 75.0))
        self.assertEqual(p["values"]["fan.off_c"], 69.5)
        self.assertEqual(p["values"]["fan.min_hold_s"], 75)

    def test_starved_with_headroom_votes_tier_up(self):
        p = seeded(temp_target_c=75)
        seq = [obs(now=10_000.0 + 600 * i, starved=True, pred_next=65.0) for i in range(3)]
        p, _ = self.run_steps(p, seq)
        self.assertEqual(p["tier_offset"]["ac|medium"], 1)
        self.assertEqual(policy.model_bias({"params": p}, "ac", "medium"), 1)

    def test_predicted_too_hot_votes_down(self):
        p = seeded(temp_target_c=75)
        seq = [obs(now=10_000.0 + 600 * i, pred_cur=78.0) for i in range(3)]
        p, _ = self.run_steps(p, seq)
        self.assertEqual(p["tier_offset"]["ac|medium"], -1)

    def test_votes_respect_cooldown(self):
        p = seeded()
        seq = [obs(now=10_000.0 + 5 * i, starved=True, pred_next=60.0) for i in range(10)]
        p, _ = self.run_steps(p, seq)
        self.assertEqual(p["votes"]["ac|medium"], 1)

    def test_many_switches_lengthen_dwell(self):
        p = seeded(dwell_up_s=60)
        seq = [obs(now=10_000.0 + 400 * i, switched=True) for i in range(10)]
        p, _ = self.run_steps(p, seq)
        self.assertEqual(p["values"]["dwell_up_s"], 90)

    def test_pl1_trim_only_with_write_access(self):
        p = seeded(temp_target_c=75)
        p, _ = self.run_steps(p, [obs(starved=True, temp_f=65.0)])
        self.assertNotIn("pl1_trim", p)
        p, _ = self.run_steps(p, [obs(now=20_000.0, starved=True, temp_f=65.0, pl1_writable=True),
                                  obs(now=20_060.0, starved=True, temp_f=65.0, pl1_writable=True),
                                  obs(now=20_120.0, temp_f=76.0, pl1_writable=True)])
        self.assertEqual(p["pl1_trim"]["ac|medium"], 0.0)

    def test_calm_hour_relaxes_toward_seed(self):
        p = seeded(temp_target_c=75)
        p["values"]["temp_target_c"] = 71.0
        p, _ = self.run_steps(p, [obs(now=10_000.0 + 5 * i, cls="light") for i in range(721)])
        self.assertEqual(p["values"]["temp_target_c"], 71.4)

    def test_calm_hours_relax_tier_offset(self):
        p = seeded()
        p["tier_offset"] = {"ac|light": -2}
        p, _ = self.run_steps(p, [obs(now=10_000.0 + 5 * i, cls="light") for i in range(3 * 721)])
        self.assertEqual(p["tier_offset"]["ac|light"], -1)

    def test_step_does_not_mutate_input(self):
        p = seeded()
        snap = repr(p)
        tune.step(p, obs(guard_trip=True), eff(p))
        self.assertEqual(repr(p), snap)


class Explore(unittest.TestCase):
    def test_explores_one_unknown_tier_up_when_cool_and_starved(self):
        mem = {"seen_real": "zenbook-cool", "last_switch": 0.0}
        act, mem = policy.decide(ctx(profile="zenbook-cool", util=20.0, temp_c=60.0, starved=True,
                                     now=5000.0), cfg(temp_target_c=75), {}, mem)
        self.assertEqual(act["profile"], "zenbook-balanced-battery")
        self.assertIn("explore", act["reason"])
        self.assertGreater(mem["explore_until"], 5000.0)

    def test_no_explore_when_not_starved(self):
        mem = {"seen_real": "zenbook-cool", "last_switch": 0.0}
        act, _ = policy.decide(ctx(profile="zenbook-cool", util=20.0, temp_c=60.0, now=5000.0),
                               cfg(temp_target_c=75), {}, mem)
        self.assertIsNone(act["profile"])


if __name__ == "__main__":
    unittest.main()
