"""Spin latency: the debounce latch, its settings check, and the manual-fan follower (fake clock)."""
import unittest

from fakesys import SandboxTest
from k3power import hwmon, latency
from k3power.backends.pc_nct6798 import PcNct6798


class LatchTest(unittest.TestCase):
    def test_zero_latency_applies_at_once(self):
        self.assertEqual(latency.Latch(0, 0).step(136, 92, now=0), 92)

    def test_short_rise_burst_is_ignored(self):
        latch = latency.Latch(up_s=10, down_s=0)
        self.assertEqual(latch.step(136, 159, now=0), 136)
        self.assertEqual(latch.step(136, 159, now=3), 136)
        self.assertEqual(latch.step(136, 136, now=4), 136)  # back at the applied duty: wait restarts

    def test_sustained_rise_applies_after_up_seconds(self):
        latch = latency.Latch(up_s=10, down_s=0)
        self.assertEqual(latch.step(136, 159, now=0), 136)
        self.assertEqual(latch.step(136, 159, now=9.9), 136)
        self.assertEqual(latch.step(136, 159, now=10), 159)

    def test_fall_waits_down_seconds_not_up_seconds(self):
        latch = latency.Latch(up_s=0, down_s=5)
        self.assertEqual(latch.step(136, 92, now=0), 136)
        self.assertEqual(latch.step(136, 92, now=5), 92)

    def test_change_of_direction_restarts_the_wait(self):
        latch = latency.Latch(up_s=10, down_s=10)
        latch.step(136, 159, now=0)  # rising
        self.assertEqual(latch.step(136, 92, now=8), 136)  # now falling: the 8 s of rise do not count
        self.assertEqual(latch.step(136, 92, now=17), 136)
        self.assertEqual(latch.step(136, 92, now=18), 92)

    def test_check_seconds_accepts_range_and_rejects_the_rest(self):
        self.assertEqual(latency.check_seconds(0, "up_s"), 0.0)
        self.assertEqual(latency.check_seconds(120, "up_s"), 120.0)
        for bad in (-1, 121, True, "5", None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                latency.check_seconds(bad, "up_s")


class FollowerTest(SandboxTest):
    def backend(self):
        return PcNct6798(str(self.sys.root), io=self.io, gpu_reader=list, out=lambda *_: None)

    def source_temp(self, celsius):
        b = self.backend()
        n = hwmon.temp_labels(b.io, b.chip)["PECI Agent 0"]
        self.sys.set(f"temp{n}_input", int(celsius * 1000))

    def setUp(self):
        super().setUp()
        self.source_temp(40)
        b = self.backend()
        b.set_manual(4, 136)  # take header 4 (cpu) into manual at its current duty
        b.set_latency(up_s=10, down_s=0)
        self.b = self.backend()  # a new instance reads the saved latency, as a new process would

    def test_settings_are_saved_and_checked(self):
        self.assertEqual((self.b.spin_up_s, self.b.spin_down_s), (10.0, 0.0))
        with self.assertRaises(ValueError):
            self.b.set_latency(-1, 0)

    def test_short_temperature_burst_does_not_spike_the_fan(self):
        # header 4 curve at 60 C targets 159; the duty is 136. A 3 s burst must not move it.
        self.source_temp(60)
        self.assertEqual(self.b.follow(0), [])
        self.assertEqual(self.b.follow(3), [])
        self.assertEqual(self.b.follow(9.5), [])
        self.assertEqual(self.sys.get("pwm4"), 136)

    def test_sustained_rise_moves_the_fan_after_the_latency(self):
        self.source_temp(60)
        self.assertEqual(self.b.follow(0), [])
        self.assertEqual(self.b.follow(10), [4])
        self.assertEqual(self.sys.get("pwm4"), 159)

    def test_hot_skips_the_follower_and_guard_forces_full_speed(self):
        self.source_temp(85)
        self.assertEqual(self.b.follow(0), [])
        self.assertEqual(self.b.guard(), [4])
        self.assertEqual(self.sys.get("pwm4"), 255)

    def test_no_stepped_writes_ever(self):
        self.source_temp(60)
        self.b.follow(0)
        self.b.follow(10)
        self.assertFalse([n for n in self.io.names() if "step_" in n])


if __name__ == "__main__":
    unittest.main()
