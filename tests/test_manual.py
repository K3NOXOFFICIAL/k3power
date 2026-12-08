"""Manual fan controls (Keno's yes 2026-12-04): floors, thermal override, release, mode, curve edits."""
import unittest

from fakesys import RecordingIO, SandboxTest
from k3power import core, hwmon, profiles
from k3power.backends.pc_nct6798 import DEFAULT_CONFIG, PcNct6798, config_path, state_path
from k3power.core import Failed, Refused


class ManualControls(SandboxTest):
    def backend(self, io=None):
        return PcNct6798(str(self.sys.root), io=io or self.io, gpu_reader=list, out=lambda *_: None)

    def source_temp(self, celsius, label="PECI Agent 0"):
        b = self.backend()
        n = hwmon.temp_labels(b.io, b.chip)[label]
        self.sys.set(f"temp{n}_input", int(celsius * 1000))

    def test_manual_writes_enable_then_pwm(self):
        self.source_temp(40)
        self.assertEqual(self.backend().set_manual(4, 150), 150)
        self.assertEqual(self.io.names(), ["pwm4_enable", "pwm4"])
        self.assertEqual((self.sys.get("pwm4_enable"), self.sys.get("pwm4")), (1, 150))

    def test_radiator_fan_never_goes_below_its_floor(self):
        self.source_temp(40)
        self.assertEqual(self.backend().set_manual(4, 0), profiles.ROLE_FLOORS["cpu"])

    def test_case_fan_off_only_when_cool(self):
        self.source_temp(40)
        b = self.backend()
        self.assertEqual(b.set_manual(2, 0), 0)
        self.source_temp(70)
        self.assertEqual(b.set_manual(2, 0), profiles.ROLE_FLOORS["case"])

    def test_hot_forces_full_speed(self):
        self.source_temp(85)
        self.assertEqual(self.backend().set_manual(4, 100), 255)

    def test_no_trustworthy_sensor_counts_as_hot(self):
        self.source_temp(127, "PECI Agent 0")
        self.source_temp(127, "CPUTIN")
        self.assertEqual(self.backend().set_manual(4, 100), 255)

    def test_pump_and_unmanaged_headers_are_refused_without_writes(self):
        # "aux": [] takes headers 1/3/5/6 out of reach again (the behaviour before 2026-12-08)
        core.save_json(config_path(), {**DEFAULT_CONFIG, "aux": []})
        b = self.backend()
        for call in (lambda: b.set_manual(7, 100), lambda: b.set_manual(3, 100),
                     lambda: b.set_mode(7, 1), lambda: b.set_mode(3, 1),
                     lambda: b.set_curve(3, [(20, 100)] * 5), lambda: b.set_auto(3)):
            with self.assertRaises(Refused):
                call()
        self.assertEqual(self.io.writes, [])

    def test_base_pwm_is_only_written_in_manual_mode(self):
        with self.assertRaises(Refused):
            self.backend()._write(4, "", 100)
        self.assertEqual(self.io.writes, [])

    def test_set_auto_goes_full_speed_then_back_to_the_hardware_curve(self):
        self.source_temp(40)
        self.backend().set_manual(4, 100)
        io2 = RecordingIO()
        self.backend(io2).set_auto(4)
        self.assertEqual(io2.names(), ["pwm4", "pwm4_enable"])
        self.assertEqual([v for _, v in io2.writes], [255, 5])
        io3 = RecordingIO()
        self.backend(io3).set_auto(4)
        self.assertEqual(io3.writes, [])

    def test_release_all_returns_every_manual_fan(self):
        self.source_temp(40)
        b = self.backend()
        b.set_manual(2, 120)
        b.set_manual(4, 120)
        self.assertEqual(b.manual_headers(), [2, 4])
        b.release_all()
        self.assertEqual(b.manual_headers(), [])
        self.assertEqual((self.sys.get("pwm2_enable"), self.sys.get("pwm4_enable")), (5, 5))

    def test_guard_forces_full_speed_only_when_hot_and_manual(self):
        self.source_temp(40)
        b = self.backend()
        self.assertEqual(b.guard(), [])
        b.set_manual(4, 100)
        self.assertEqual(b.guard(), [])
        self.source_temp(85)
        self.assertEqual(b.guard(), [4])
        self.assertEqual(self.sys.get("pwm4"), 255)
        self.assertEqual(b.guard(), [])  # already at full speed

    def test_set_mode_writes_only_the_mode(self):
        b = self.backend()
        b.set_mode(4, 0)
        self.assertEqual(self.io.names(), ["pwm4_mode"])
        self.assertEqual(self.sys.get("pwm4_mode"), 0)
        with self.assertRaises(Refused):
            b.set_mode(4, 5)

    def test_set_mode_reports_a_chip_refusal(self):
        with self.assertRaises(Failed) as ctx:
            self.backend(RecordingIO(fail_on_write=1)).set_mode(4, 0)
        self.assertIn("refused by the chip", str(ctx.exception))

    def test_set_curve_writes_only_curve_registers(self):
        self.backend().set_curve(2, profiles.curve("balanced", "case"))
        self.assertTrue(self.io.writes)
        self.assertTrue(all(n.startswith("pwm2_auto_point") for n in self.io.names()), self.io.names())

    def test_invalid_curve_is_refused_before_any_write(self):
        bad = [(20, 0), (40, 0), (60, 0), (70, 0), (80, 255)]
        with self.assertRaises(profiles.InvariantError):
            self.backend().set_curve(4, bad)
        self.assertEqual(self.io.writes, [])

    def test_aux_header_without_tach_switches_off_when_cool(self):
        self.source_temp(40)
        b = self.backend()
        self.assertEqual(self.sys.get("fan3_input"), 0)  # no rpm reading: still controllable
        self.assertEqual(b.set_manual(3, 0), 0)
        self.assertEqual(self.io.names(), ["pwm3_enable", "pwm3"])
        self.assertEqual((self.sys.get("pwm3_enable"), self.sys.get("pwm3")), (1, 0))
        self.assertEqual(b.manual_headers(), [3])
        self.assertFalse(state_path().exists())  # no curve, snapshot or managed flag for aux headers

    def test_aux_off_is_clamped_when_warm_and_full_when_hot(self):
        b = self.backend()
        self.source_temp(70)
        self.assertEqual(b.set_manual(3, 0), profiles.ROLE_FLOORS["aux"])
        self.source_temp(85)
        self.assertEqual(b.set_manual(3, 0), 255)

    def test_aux_header_takes_only_enable_and_duty(self):
        b = self.backend()
        for call in (lambda: b.set_mode(3, 1), lambda: b.set_curve(3, [(20, 100)] * 5),
                     lambda: b.target(60, 70, headers=[3]), lambda: b._write(3, "temp_sel", 8),
                     lambda: b._write(3, "auto_point1_pwm", 100), lambda: b._write(3, "step_up_time", 400)):
            with self.assertRaises(Refused):
                call()
        self.assertEqual(self.io.writes, [])

    def test_aux_header_follows_guard_and_release(self):
        self.source_temp(40)
        b = self.backend()
        b.set_manual(3, 0)
        self.source_temp(85)
        self.assertEqual(b.guard(), [3])
        self.assertEqual(self.sys.get("pwm3"), 255)
        b.release_all()
        self.assertEqual((self.sys.get("pwm3_enable"), self.sys.get("pwm3")), (5, 255))
        self.assertEqual(b.manual_headers(), [])

    def test_guard_lifts_an_off_fan_once_the_cpu_is_no_longer_cool(self):
        self.source_temp(50)
        b = self.backend()
        b.set_manual(3, 0)
        self.assertEqual(b.guard(), [])
        self.source_temp(70)  # above the 55 C off limit, below the 80 C override
        self.assertEqual(b.guard(), [3])
        self.assertEqual(self.sys.get("pwm3"), profiles.ROLE_FLOORS["aux"])
        self.assertEqual(b.guard(), [])

    def test_switch_off_refuses_without_any_write_when_it_cannot_be_honoured(self):
        self.source_temp(60)
        b = self.backend()
        for n in (2, 3, 4, 7):
            with self.assertRaises(Refused):
                b.switch_off(n)
        self.source_temp(40)
        for n in (4, 7):  # the radiator fan and the pump are never off, even when cool
            with self.assertRaises(Refused):
                b.switch_off(n)
        self.assertEqual(self.io.writes, [])
        self.assertEqual(self.sys.get("pwm3_enable"), 5)
        self.assertEqual((b.switch_off(3), b.switch_off(2)), (0, 0))

    def test_release_touches_only_aux_headers_k3power_took_manual(self):
        self.sys.set("pwm5_enable", 1)  # left in manual by something else
        self.sys.set("pwm5", 120)
        self.source_temp(40)
        b = self.backend()
        b.set_manual(3, 0)
        self.assertEqual(b.manual_headers(), [3])
        self.backend().release_all()  # a fresh process, like `k3power release` after a crash
        self.assertEqual((self.sys.get("pwm3_enable"), self.sys.get("pwm5_enable"), self.sys.get("pwm5")), (5, 1, 120))

    def test_aux_config_edge_cases(self):
        core.save_json(config_path(), {**DEFAULT_CONFIG, "aux": None})
        self.assertEqual(self.backend().aux, {1, 3, 5, 6})  # null = the ignore list
        core.save_json(config_path(), {**DEFAULT_CONFIG, "aux": [3, 9]})
        self.assertEqual(self.backend().aux, {3})  # outside the 7 headers is dropped

    def test_aux_header_outside_ignore_still_reports_no_tach(self):
        core.save_json(config_path(), {**DEFAULT_CONFIG, "ignore": [1, 5, 6], "aux": [3]})
        fans = {f["n"]: f for f in self.backend().status()["fans"]}
        self.assertEqual((fans[3]["rpm"], fans[3]["tach"], fans[3]["aux"]), (0, False, True))

    def test_cli_release(self):
        self.source_temp(40)
        self.backend().set_manual(4, 100)
        self.assertEqual(self.cli("release")[0], 0)
        self.assertEqual(self.sys.get("pwm4_enable"), 5)


if __name__ == "__main__":
    unittest.main()
