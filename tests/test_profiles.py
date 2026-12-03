import unittest

import fakesys  # noqa: F401  (puts the repo on sys.path)
from k3power import profiles
from k3power.profiles import InvariantError, validate

CPU_OK = [(35, 64), (50, 90), (62, 140), (70, 205), (78, 255)]


class ValidateTest(unittest.TestCase):
    def assertInvariant(self, inv, role, points, source_c=None):
        with self.assertRaises(InvariantError) as cm:
            validate(role, points, source_c)
        self.assertEqual(cm.exception.invariant, inv, str(cm.exception))

    def test_all_profiles_pass(self):
        for name, spec in profiles.PROFILES.items():
            for role, pts in spec["curves"].items():
                with self.subTest(profile=name, role=role):
                    validate(role, pts, 64)

    def test_I1_needs_five_points(self):
        self.assertInvariant("I1", "cpu", CPU_OK[:4])

    def test_I1_temps_strictly_increasing(self):
        self.assertInvariant("I1", "cpu", [(35, 64), (50, 90), (50, 140), (70, 205), (78, 255)])

    def test_I1_pwm_non_decreasing(self):
        self.assertInvariant("I1", "cpu", [(35, 64), (50, 140), (62, 90), (70, 205), (78, 255)])

    def test_I1_pwm_range(self):
        self.assertInvariant("I1", "cpu", [(35, 64), (50, 90), (62, 140), (70, 205), (78, 256)])

    def test_I1_temp_range(self):
        self.assertInvariant("I1", "cpu", [(35, 64), (50, 90), (62, 140), (70, 205), (101, 255)])

    def test_I2_G5a_pump_pwm_0_at_30C(self):
        self.assertInvariant("I2", "pump", [(30, 0), (50, 0), (60, 0), (68, 0), (75, 0)])

    def test_I2_cpu_floor(self):
        self.assertInvariant("I2", "cpu", [(35, 63), (50, 90), (62, 140), (70, 205), (78, 255)])

    def test_I2_pump_flat_below_140(self):
        self.assertInvariant("I2", "pump", profiles.pump_curve(139))

    def test_I3_G5b_last_point_200(self):
        self.assertInvariant("I3", "cpu", [(35, 64), (50, 90), (62, 140), (70, 205), (78, 205)])
        self.assertInvariant("I3", "case", [(35, 51), (50, 64), (62, 102), (70, 165), (78, 200)])

    def test_I3_cpu_needs_204_from_70C(self):
        self.assertInvariant("I3", "cpu", [(35, 64), (50, 90), (62, 140), (72, 200), (78, 255)])

    def test_I3_reach_255_by_80C(self):
        self.assertInvariant("I3", "cpu", [(35, 64), (50, 90), (62, 140), (70, 205), (85, 255)])

    def test_I3_case_needs_150_from_75C(self):
        self.assertInvariant("I3", "case", [(35, 51), (50, 64), (62, 102), (76, 140), (79, 255)])

    def test_I3_unknown_role_is_strict(self):
        self.assertInvariant("I3", "mystery", [(35, 140), (50, 150), (62, 160), (72, 170), (78, 255)])

    def test_I3_pump_constant_passes(self):
        for pwm in (140, 153, 191, 255):
            validate("pump", profiles.pump_curve(pwm))

    def test_I3_pump_ramp_rejected(self):
        self.assertInvariant("I3", "pump", [(35, 140), (55, 153), (65, 190), (72, 230), (78, 255)])

    def test_I3_pump_must_hold_speed_to_85C(self):
        # the old "flat" shape with 255 at 75 C would make the pump ramp at a normal load
        self.assertInvariant("I3", "pump", [(35, 153), (50, 153), (60, 153), (68, 153), (75, 255)])

    def test_I3_pump_last_point_is_255(self):
        # the chip forces point 5 to 255 anyway; a profile that claims otherwise is wrong
        self.assertInvariant("I3", "pump", [(35, 153), (55, 153), (70, 153), (85, 153), (92, 200)])

    def test_I4_G5c_source_127C(self):
        self.assertInvariant("I4", "cpu", CPU_OK, 127)

    def test_I4_source_0C(self):
        self.assertInvariant("I4", "cpu", CPU_OK, 0)

    def test_I4_plausible_source_passes(self):
        validate("cpu", CPU_OK, 64)
        validate("pump", profiles.pump_curve(153), 64)


if __name__ == "__main__":
    unittest.main()
