"""TUI rows for the temp target (quiet below / full at) and the read-only unlock rows."""
import curses

from fakesys import SandboxTest
from k3power import tui
from k3power.backends.pc_nct6798 import UNLOCK_KNOBS, PcNct6798


class TargetAndLockRows(SandboxTest):
    def setup_ui(self):
        b = PcNct6798(str(self.sys.root), io=self.io, gpu_reader=list, out=lambda *_: None)
        ui = tui.Ui(b)
        ui.advanced = True  # the power-limit (lock) rows belong to the "more details" view
        ui.refresh()
        return ui

    def select(self, ui, row):
        ui.sel = ui.rows().index(row)

    def test_target_and_lock_rows_sit_before_verify_and_restore(self):
        ui = self.setup_ui()
        kinds = [k for k, _ in ui.rows()]
        self.assertIn("target", kinds)
        self.assertEqual(kinds[-2:], ["verify", "restore"])
        self.assertEqual(kinds.count("lock"), len(UNLOCK_KNOBS))

    def test_arrows_move_quiet_and_brackets_move_full_within_bounds(self):
        ui = self.setup_ui()
        self.select(ui, ("target", None))
        ui.key(curses.KEY_LEFT)
        self.assertEqual(ui.target["quiet"], 55)
        for _ in range(10):
            ui.key(curses.KEY_RIGHT)
        self.assertEqual(ui.target["quiet"], 74)  # capped so full can stay within 79 C
        ui.key(ord("]"))
        ui.key(ord("]"))
        self.assertEqual(ui.target["full"], 79)
        self.assertGreaterEqual(ui.target["full"] - ui.target["quiet"], 5)

    def test_moving_quiet_up_pushes_full_up_to_keep_the_gap(self):
        ui = self.setup_ui()
        self.select(ui, ("target", None))
        ui.key(curses.KEY_RIGHT)  # quiet 65, full 70 (gap 5 already)
        ui.key(curses.KEY_RIGHT)  # quiet 70 needs full >= 75
        self.assertEqual((ui.target["quiet"], ui.target["full"]), (70, 75))

    def test_enter_asks_for_confirmation_then_runs_the_target(self):
        ui = self.setup_ui()
        self.select(ui, ("target", None))
        ui.key(10)
        self.assertEqual(ui.confirm, ("target", (60, 70)))
        ui.key(ord("y"))
        self.assertEqual(ui.pending, ("target", (60, 70)))
        ui.run_pending()
        # Header 4 (cpu) defaults to its current lowest point 51, below the floor 64: refused, nothing written.
        self.assertIn("REFUSED", ui.msg)
        self.assertEqual(self.io.names(), [])

    def test_lock_row_enter_explains_without_asking_for_confirmation(self):
        ui = self.setup_ui()
        self.select(ui, ("lock", "pl1_uw"))
        ui.key(10)
        self.assertIsNone(ui.confirm)
        self.assertIn("NEEDS KENO", ui.msg)

    def test_render_shows_the_target_and_each_lock_row(self):
        ui = self.setup_ui()
        text = "\n".join(s for s, _, _ in tui.render_lines(ui, 160))
        self.assertIn("temperature target: quiet below 60 C, full speed at 70 C", text)
        for name in UNLOCK_KNOBS:
            self.assertIn(f"unlock {name}", text)

    def test_confirm_text_names_the_target(self):
        self.assertIn("quiet below 60 C, full at 70 C", tui._confirm_text("target", (60, 70)))
