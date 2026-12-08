"""Header roles (fan / pump / aux), groups, and per-header or per-group profiles (Keno, 2026-12-08)."""
import unittest

from fakesys import RecordingIO, SandboxTest
from k3power import core, hwmon, profiles
from k3power.backends.pc_nct6798 import DEFAULT_CONFIG, PcNct6798, config_path, state_path
from k3power.core import Refused


def chip_points(curve):
    return [[t * 1000, p] for t, p in curve]


class GroupsBackend(SandboxTest):
    def backend(self, io=None):
        return PcNct6798(str(self.sys.root), io=io or self.io, gpu_reader=list, out=lambda *_: None)

    def source_temp(self, celsius):
        b = self.backend()
        n = hwmon.temp_labels(b.io, b.chip)["PECI Agent 0"]
        self.sys.set(f"temp{n}_input", int(celsius * 1000))

    # -- roles --

    def test_role_switch_is_saved_and_survives_a_reload(self):
        b = self.backend()
        self.assertTrue(b.set_role(3, "case"))
        self.assertEqual((b.role_of(3), 3 in b.aux), ("case", False))
        again = self.backend()
        self.assertEqual(again.roles[3], "case")
        self.assertTrue(again.set_role(3, "aux"))
        self.assertEqual((self.backend().role_of(3), 3 in self.backend().roles), ("aux", False))
        self.assertFalse(b.set_role(2, "case"))  # already case: nothing to do
        self.assertEqual(self.io.writes, [])  # a role change never writes a register

    def test_the_pump_needs_a_confirmation_to_become_a_fan(self):
        b = self.backend()
        with self.assertRaises(Refused):
            b.set_role(7, "case")
        self.assertEqual(b.role_of(7), "pump")
        self.assertTrue(b.set_role(7, "cpu", allow_unpump=True))
        self.assertTrue(b.set_role(5, "pump"))  # a fan to pump is the safe direction
        self.assertEqual(self.backend().role_of(5), "pump")

    def test_role_change_is_refused_while_managed_or_manual(self):
        self.source_temp(40)
        b = self.backend()
        b.set_manual(3, 100)
        with self.assertRaises(Refused):
            b.set_role(3, "case")  # in manual mode
        b.set_auto(3)
        b.apply("quiet")
        with self.assertRaises(Refused):
            b.set_role(3, "case")  # curves are managed
        b.restore()
        self.assertTrue(b.set_role(3, "case"))

    def test_bad_role_and_header_are_refused(self):
        b = self.backend()
        for call in (lambda: b.set_role(3, "turbo"), lambda: b.set_role(9, "case")):
            with self.assertRaises(Refused):
                call()
        self.assertFalse(config_path().exists())

    # -- groups --

    def test_one_group_per_header_and_empty_groups_vanish(self):
        b = self.backend()
        for n, name in ((2, "A"), (4, "A"), (3, "B")):
            b.set_group(n, name)
        self.assertEqual(b.groups, {"A": [2, 4], "B": [3]})
        b.set_group(4, "B")
        self.assertEqual(b.groups, {"A": [2], "B": [3, 4]})
        b.set_group(2, None)
        self.assertEqual(self.backend().groups, {"B": [3, 4]})
        self.assertEqual((self.backend().group_of(4), self.backend().group_of(2)), ("B", None))

    def test_bad_group_name_and_unreachable_header_are_refused(self):
        b = self.backend()
        with self.assertRaises(Refused):
            b.set_group(2, "has space")
        core.save_json(config_path(), {**DEFAULT_CONFIG, "aux": []})
        with self.assertRaises(Refused):
            self.backend().set_group(3, "A")  # header 3 is out of reach: not in roles or aux

    def test_removing_the_last_member_drops_the_group_profile(self):
        b = self.backend()
        b.set_group(2, "A")
        b.set_profile("A", "quiet")
        self.assertEqual(self.backend().assign, {"@A": "quiet"})
        b.set_group(2, None)
        self.assertEqual(self.backend().assign, {})

    # -- profiles --

    def test_own_profile_beats_group_profile_beats_default(self):
        b = self.backend()
        b.set_group(2, "A")
        b.set_group(4, "A")
        b.set_profile("A", "performance")
        b.set_profile(2, "quiet")
        self.assertEqual([b.profile_for(n, "balanced") for n in (2, 4, 7)], ["quiet", "performance", "balanced"])
        b.set_profile(2, None)
        self.assertEqual(b.profile_for(2, "balanced"), "performance")

    def test_assignments_are_validated(self):
        b = self.backend()
        for call in (lambda: b.set_profile(2, "nope"), lambda: b.set_profile(3, "quiet"),
                     lambda: b.set_profile("Z", "quiet")):
            with self.assertRaises(Refused):
                call()
        self.assertFalse(config_path().exists())

    def test_apply_gives_each_header_its_own_curve(self):
        b = self.backend()
        b.set_group(4, "A")
        b.set_profile("A", "performance")
        b.set_profile(2, "quiet")
        self.assertEqual(b.apply("balanced"), 0)
        self.assertEqual(self.sys.points(2), chip_points(profiles.curve("quiet", "case")))
        self.assertEqual(self.sys.points(4), chip_points(profiles.curve("performance", "cpu")))
        self.assertEqual(self.sys.points(7), chip_points(profiles.curve("balanced", "pump")))
        self.assertEqual(core.load_json(state_path())["profile"], "balanced")

    def test_apply_assigned_writes_only_the_asked_header_and_keeps_the_profile_name(self):
        self.backend().apply("balanced")
        b = self.backend(RecordingIO())
        b.set_profile(2, "quiet")
        self.assertEqual(b.apply_assigned([2]), 0)
        names = b.io.names()
        self.assertTrue(names and all(n.startswith("pwm2_") for n in names), names)
        self.assertEqual(core.load_json(state_path())["profile"], "balanced")

    def test_apply_assigned_from_stock_touches_only_assigned_headers(self):
        b = self.backend()
        b.set_profile(4, "quiet")
        self.assertEqual(b.apply_assigned(), 0)
        self.assertTrue(self.io.writes and all(n.startswith("pwm4_") for n in self.io.names()), self.io.names())
        self.assertEqual(core.load_json(state_path()), {"managed": True, "profile": "custom"})

    def test_partial_apply_refuses_a_manual_header(self):
        self.source_temp(40)
        b = self.backend()
        b.set_manual(2, 120)
        b.set_profile(2, "quiet")
        with self.assertRaises(Refused):
            b.apply_assigned([2])

    # -- group controls --

    def test_group_off_and_auto_for_headers_without_rpm(self):
        self.source_temp(40)
        b = self.backend()
        b.set_group(3, "A")
        b.set_group(5, "A")
        self.assertEqual(b.group_off("A"), {3: 0, 5: 0})
        self.assertEqual([(self.sys.get(f"pwm{n}_enable"), self.sys.get(f"pwm{n}")) for n in (3, 5)], [(1, 0), (1, 0)])
        b.group_auto("A")
        self.assertEqual([self.sys.get(f"pwm{n}_enable") for n in (3, 5)], [5, 5])

    def test_group_off_is_all_or_nothing(self):
        self.source_temp(40)
        b = self.backend()
        b.set_group(3, "A")
        b.set_group(4, "A")  # the radiator fan can never be off
        self.io.writes.clear()
        with self.assertRaises(Refused):
            b.group_off("A")
        self.assertEqual(self.io.writes, [])

    def test_group_manual_skips_the_pump(self):
        self.source_temp(40)
        b = self.backend()
        b.set_group(3, "A")
        b.set_group(7, "A")
        self.assertEqual(b.group_manual("A", 100), {3: 100})
        self.assertEqual(self.sys.get("pwm7_enable"), 5)

    # -- review findings 2026-12-08 --

    def test_a_config_change_made_elsewhere_is_not_undone_by_a_later_save(self):
        tui_a = self.backend()
        tui_a.set_role(7, "case", allow_unpump=True)
        other = self.backend()  # a second TUI, the CLI or a hand edit puts the pump back
        other.set_role(7, "pump")
        tui_a.set_group(2, "A")  # saves from a stale in-memory config
        fresh = self.backend()
        self.assertEqual((fresh.role_of(7), fresh.groups), ("pump", {"A": [2]}))

    def test_clearing_a_profile_gives_the_header_its_stock_curve_back(self):
        stock = self.sys.points(2)
        b = self.backend()
        b.assign_profile(2, "quiet")
        self.assertEqual(self.sys.points(2), chip_points(profiles.curve("quiet", "case")))
        b.assign_profile(2, None)
        self.assertEqual(self.sys.points(2), stock)
        self.assertEqual(self.backend().assign, {})

    def test_a_refused_profile_change_is_not_saved(self):
        self.source_temp(40)
        b = self.backend()
        b.set_manual(2, 120)
        with self.assertRaises(Refused):
            b.assign_profile(2, "quiet")
        self.assertEqual(self.backend().assign, {})
        b.set_group(2, "A")
        with self.assertRaises(Refused):
            b.assign_profile("A", "quiet")
        self.assertEqual(self.backend().assign, {})

    def test_group_step_moves_only_members_already_in_manual(self):
        self.source_temp(40)
        b = self.backend()
        b.set_group(3, "A")
        b.set_group(5, "A")
        b.set_manual(3, 100)
        self.assertEqual(b.group_step("A", -5), {3: 95})
        self.assertEqual((self.sys.get("pwm3"), self.sys.get("pwm5_enable")), (95, 5))

    def test_hand_edited_config_with_bad_types_still_starts(self):
        core.save_json(config_path(), {**DEFAULT_CONFIG, "groups": {"A": ["x"], "B": 2, "C": [2]}, "profiles": []})
        b = self.backend()
        self.assertEqual((b.groups, b.assign), ({"C": [2]}, {}))

    def test_status_reports_groups_and_assignments(self):
        b = self.backend()
        b.set_group(2, "A")
        b.set_profile(2, "quiet")
        b.set_profile("A", "balanced")
        st = self.backend().status()
        self.assertEqual(st["groups"], {"A": {"headers": [2], "profile": "balanced"}})
        fan2 = next(f for f in st["fans"] if f["n"] == 2)
        self.assertEqual((fan2["group"], fan2["assigned"]), ("A", "quiet"))


if __name__ == "__main__":
    unittest.main()
