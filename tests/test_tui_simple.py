"""The simpler TUI: one fan table, plain names, per-row key hints, help page, rename, identify (Keno, 2026-12-08)."""
import unittest

from fakesys import SandboxTest
from k3power import core, hwmon, tui
from k3power.backends.pc_nct6798 import PcNct6798, config_path
from k3power.core import Refused


class SimpleView(SandboxTest):
    def backend(self):
        return PcNct6798(str(self.sys.root), io=self.io, gpu_reader=list, out=lambda *_: None)

    def ui(self, cool=True):
        if cool:
            b = self.backend()
            self.sys.set(f"temp{hwmon.temp_labels(b.io, b.chip)['PECI Agent 0']}_input", 40000)
        ui = tui.Ui(self.backend())
        ui.refresh()
        return ui

    def select(self, ui, kind, arg):
        ui.sel = ui.rows().index((kind, arg))

    def type(self, ui, text):
        for c in text:
            ui.key(ord(c))

    def lines(self, ui, width=140):
        return [s for s, _, _ in tui.render_lines(ui, width)]

    # -- layout --

    def test_default_view_is_one_fan_table_without_repeated_control_lines(self):
        text = self.lines(self.ui())
        self.assertIn(tui.FAN_HEAD, text)
        for n in range(1, 8):
            self.assertEqual(sum(f"#{n} " in s for s in text), 1, f"header {n} must appear exactly once")
        joined = "\n".join(text)
        for hidden in ("controls:", "SENSORS", "unlock", "PL1"):
            self.assertNotIn(hidden, joined)

    def test_a_toggles_the_more_details_view(self):
        ui = self.ui()
        ui.key(ord("a"))
        joined = "\n".join(self.lines(ui))
        for shown in ("SENSORS", "unlock pl1_uw", "PL1"):
            self.assertIn(shown, joined)
        self.assertIn(("lock", "pl1_uw"), ui.rows())
        ui.key(ord("a"))
        self.assertNotIn("SENSORS", "\n".join(self.lines(ui)))
        self.assertNotIn(("lock", "pl1_uw"), ui.rows())

    def test_state_column_uses_words(self):
        b = self.backend()
        self.ui()  # sets a cool source temperature
        b.set_manual(2, 120)
        b.set_manual(3, 0)  # a header without rpm
        ui = self.ui()
        row = {n: next(s for s in self.lines(ui) if f"#{n} " in s) for n in (2, 3, 4)}
        self.assertIn("MANUAL", row[2])
        self.assertIn("OFF?", row[3])  # ? = no rpm, the stop cannot be confirmed
        self.assertIn("auto", row[4])

    # -- names --

    def test_default_names_come_from_the_role(self):
        text = "\n".join(self.lines(self.ui()))
        for label in ("#2 Case fan", "#3 Header 3", "#4 CPU fan", "#7 Pump"):
            self.assertIn(label, text)

    def test_n_renames_a_header_and_the_name_is_saved(self):
        ui = self.ui()
        self.select(ui, "fan", 3)
        ui.key(ord("n"))
        self.assertEqual(ui.edit, {"n": 3, "text": ""})
        self.type(ui, "Front fax")
        ui.key(127)  # Backspace
        self.type(ui, "n")
        self.assertIn("Front fan", tui.bottom_lines(ui)[0])
        ui.key(10)
        ui.run_pending()
        self.assertEqual(self.backend().names, {"3": "Front fan"})
        self.assertIn("#3 Front fan", "\n".join(self.lines(ui)))

    def test_rename_can_be_cancelled_cleared_and_is_length_limited(self):
        ui = self.ui()
        self.select(ui, "fan", 3)
        ui.key(ord("n"))
        self.type(ui, "x" * 30)
        self.assertEqual(len(ui.edit["text"]), tui.NAME_MAX)
        ui.key(27)
        self.assertIsNone(ui.edit)
        self.assertFalse(config_path().exists())
        self.backend().set_name(3, "Old")
        ui.refresh()
        ui.key(ord("n"))
        self.assertEqual(ui.edit["text"], "Old")  # starts from the current name
        for _ in range(3):
            ui.key(127)
        ui.key(10)
        ui.run_pending()
        self.assertEqual(self.backend().names, {})

    def test_names_are_validated_by_the_backend(self):
        b = self.backend()
        for bad in ("a<b", "x" * 21, "tab\there"):
            with self.assertRaises(Refused):
                b.set_name(3, bad)
        with self.assertRaises(Refused):
            b.set_name(9, "ok")
        self.assertFalse(config_path().exists())
        b.set_name(5, "  Rear  ")
        self.assertEqual(self.backend().status()["fans"][4]["name"], "Rear")

    def test_a_name_survives_a_config_change_made_elsewhere(self):
        a = self.backend()
        a.set_name(3, "Front")
        self.backend().set_group(2, "A")  # another process edits pc.json
        a.set_name(5, "Rear")  # a stale in-memory config must not drop the group
        fresh = self.backend()
        self.assertEqual((fresh.names, fresh.groups), ({"3": "Front", "5": "Rear"}, {"A": [2]}))

    # -- hints and help --

    def test_hint_line_follows_the_selected_row(self):
        ui = self.ui()
        self.select(ui, "fan", 2)
        hint = tui.key_hint(ui)
        for word in ("o on/off", "m manual", "p profile", "identify", "n name", "? help"):
            self.assertIn(word, hint)
        self.select(ui, "fan", 3)
        self.assertNotIn("p profile", tui.key_hint(ui))  # a header without a curve has no profile
        self.assertNotIn("d DC/PWM", tui.key_hint(ui))
        ui.key(ord("a"))
        self.select(ui, "fan", 2)
        self.assertIn("d DC/PWM", tui.key_hint(ui))
        self.select(ui, "profile", "quiet")
        self.assertIn("Enter apply", tui.key_hint(ui))
        self.select(ui, "verify", None)
        self.assertIn("check the fans", tui.key_hint(ui))

    def test_question_mark_opens_a_help_page_and_any_key_closes_it(self):
        ui = self.ui()
        ui.key(ord("?"))
        page = self.lines(ui)
        self.assertTrue(page[0].startswith("HELP"))
        text = "\n".join(page)
        for word in ("identify", "rename", "OFF?", "group", "profile"):
            self.assertIn(word, text)
        self.assertTrue(ui.key(ord("q")))  # q closes the page, it does not quit
        self.assertFalse(ui.show_help)
        self.assertFalse(ui.key(ord("q")))

    # -- enable 0 (live 2026-12-08: header 1 read enable 0 after a manual write at duty 255) --

    def test_a_header_the_chip_reports_as_enable_0_is_still_released(self):
        b = self.backend()
        self.ui()  # cool source
        b.set_manual(1, 255)
        self.sys.set("pwm1_enable", 0)  # the chip/driver now reports "full speed, no control"
        self.assertEqual(b.manual_headers(), [1])
        ui = self.ui()
        self.assertIn("FULL", next(s for s in self.lines(ui) if "#1 " in s))
        self.select(ui, "fan", 1)
        ui.key(ord("m"))  # m on a manual fan hands it back
        self.assertEqual(ui.pending, ("auto", 1))
        self.backend().release_all()
        self.assertEqual(self.sys.get("pwm1_enable"), 5)

    # -- identify --

    def test_identify_runs_a_fan_at_full_speed_then_hands_it_back(self):
        now = [100.0]
        ui = self.ui()
        ui.clock = lambda: now[0]
        self.select(ui, "fan", 3)
        ui.key(ord("i"))
        self.assertEqual(ui.pending, ("identify", 3))
        ui.run_pending()
        self.assertEqual((self.sys.get("pwm3_enable"), self.sys.get("pwm3")), (1, 255))
        self.assertIn("listen", ui.msg)
        now[0] += tui.IDENTIFY_S - 1
        ui.refresh()
        self.assertEqual(self.sys.get("pwm3_enable"), 1)  # still running
        now[0] += 2
        ui.refresh()
        self.assertEqual(self.sys.get("pwm3_enable"), 5)
        self.assertIsNone(ui.identify)

    def test_identify_is_one_fan_at_a_time_and_refused_in_manual(self):
        ui = self.ui()
        self.select(ui, "fan", 3)
        ui.key(ord("i"))
        ui.run_pending()
        self.select(ui, "fan", 5)
        ui.key(ord("i"))
        ui.run_pending()
        self.assertEqual((self.sys.get("pwm3_enable"), self.sys.get("pwm5_enable")), (5, 1))
        ui.refresh()
        ui.key(ord("i"))  # fan 5 is already manual
        self.assertIsNone(ui.pending)
        self.assertIn("manual mode already", ui.msg)


if __name__ == "__main__":
    unittest.main()
