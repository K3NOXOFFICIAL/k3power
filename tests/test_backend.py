import json
import re
import unittest
from pathlib import Path

from fakesys import HEADERS, RecordingIO, SandboxTest
from k3power import hwmon, profiles
from k3power.backends import pc_nct6798
from k3power.backends.pc_nct6798 import PcNct6798, order_writes
from k3power.core import Refused

MANAGED = (2, 4, 7)
UNTOUCHED = (1, 3, 5, 6)


def duty(points, temp_c):
    """Independent SmartFan model for the I8 check: linear between points, flat outside."""
    t = temp_c * 1000
    pts = [tuple(p) for p in points]
    if t <= pts[0][0]:
        return pts[0][1]
    for (t0, p0), (t1, p1) in zip(pts, pts[1:]):
        if t1 > t0 and t0 <= t <= t1:
            return p0 + (p1 - p0) * (t - t0) / (t1 - t0)
    return pts[-1][1]


class StatusAndDryRun(SandboxTest):
    def test_status_json_keys_and_no_writes(self):
        code, _ = self.cli("status", "--json", io=self.io)
        self.assertEqual(code, 0)

    def test_status_json_content(self):
        import contextlib, io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = __import__("k3power.cli", fromlist=["main"]).main(
                ["--sysfs", str(self.sys.root), "status", "--json"], io=self.io, gpu_reader=list)
        self.assertEqual(code, 0)
        st = json.loads(buf.getvalue())
        self.assertEqual(set(st), {"host", "backend", "chip", "managed", "profile", "fans", "groups", "temps", "cpu",
                               "unlock"})
        self.assertEqual(st["backend"], "pc_nct6798")
        self.assertEqual(len(st["fans"]), 7)
        self.assertEqual(set(st["fans"][0]), {"n", "role", "aux", "group", "assigned", "name", "rpm", "tach", "pwm", "enable",
                                              "mode", "temp_sel", "source_label", "points"})
        self.assertEqual([f["aux"] for f in st["fans"]], [True, False, True, False, True, True, False])
        self.assertEqual([f["tach"] for f in st["fans"]], [False, True, False, True, False, False, True])
        fan7 = st["fans"][6]
        self.assertEqual((fan7["role"], fan7["rpm"], fan7["enable"]), ("pump", 4470, 5))
        self.assertEqual(fan7["source_label"], "PECI Agent 0 Calibration")
        self.assertEqual(st["fans"][0]["role"], "ignored")
        self.assertEqual(st["temps"]["source"], {"label": "PECI Agent 0", "index": 8, "c": 64.0})
        self.assertEqual(st["temps"]["coretemp_package_c"], 57.0)
        self.assertEqual(st["temps"]["gpus"], [])
        self.assertEqual(st["cpu"]["pl1_w"], 125.0)
        self.assertEqual(self.io.writes, [])
        self.assertEqual(self.user_files(), [])

    def test_status_gpu_reader_failure_degrades(self):
        def missing():
            return pc_nct6798.core.read_gpus()  # real nvidia-smi may be absent; must not raise
        b = PcNct6798(str(self.sys.root), io=self.io, gpu_reader=missing, out=lambda *_: None)
        self.assertIsInstance(b.status()["temps"]["gpus"], list)

    def test_dry_run_prints_diff_writes_nothing(self):
        before = self.sys.pwm_files()
        code, _ = self.cli("apply", "quiet", "--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(self.io.writes, [])
        self.assertEqual(self.sys.pwm_files(), before)
        self.assertEqual(self.user_files(), [])


class ApplyRestore(SandboxTest):
    def setUp(self):
        super().setUp()
        self.stock = self.sys.pwm_files()

    def assert_stock(self):
        """Registers equal the snapshot; step times only need the chip's rounded grid (400 ms)."""
        now = self.sys.pwm_files()
        self.assertEqual(set(now), set(self.stock))
        for name, want in self.stock.items():
            if name.endswith(("_step_up_time", "_step_down_time")):
                self.assertTrue(pc_nct6798.step_ok(int(want), int(now[name])), f"{name}: {want} -> {now[name]}")
            else:
                self.assertEqual(now[name], want, name)

    def test_apply_quiet_sets_curves(self):
        code, _ = self.cli("apply", "quiet")
        self.assertEqual(code, 0)
        self.assertEqual(self.sys.points(7), [[t * 1000, p] for t, p in profiles.pump_curve(profiles.PUMP_PWM)])
        self.assertEqual(self.sys.points(7)[4][1], 255)  # the chip forces the last point to 255
        self.assertEqual(self.sys.points(4)[0], [35000, 64])
        for n in MANAGED:
            self.assertEqual(self.sys.get(f"pwm{n}_temp_sel"), 8)
            self.assertEqual(self.sys.get(f"pwm{n}_step_down_time"), int(self.stock[f"pwm{n}_step_down_time"]))
            self.assertEqual(self.sys.get(f"pwm{n}_step_up_time"), int(self.stock[f"pwm{n}_step_up_time"]))
            self.assertEqual(self.sys.get(f"pwm{n}_enable"), 5)
        self.assertEqual([n for n in self.io.names() if "step_" in n], [])

    def test_I5_snapshot_before_first_write(self):
        snap_path = pc_nct6798.snapshot_path()
        seen = []

        class Probe(RecordingIO):
            def write(inner, path, value):
                if not inner.writes:
                    seen.append(snap_path.exists())
                super().write(path, value)

        self.cli("apply", "quiet", io=Probe())
        self.assertEqual(seen, [True])
        snap = json.loads(snap_path.read_text())
        self.assertEqual(snap["chip"], "nct6798")
        h7 = snap["headers"]["7"]
        self.assertEqual((h7["enable"], h7["mode"], h7["temp_sel"]), (5, 1, 9))
        self.assertEqual(h7["points"], [list(p) for p in HEADERS[7]["points"]])

    def test_I5_snapshot_kept_while_managed_and_restore_returns_stock(self):
        self.cli("apply", "quiet")
        snap = pc_nct6798.snapshot_path().read_text()
        self.cli("apply", "balanced")
        self.assertEqual(pc_nct6798.snapshot_path().read_text(), snap)
        code, _ = self.cli("snapshot")
        self.assertEqual(code, 2)
        self.assertEqual(pc_nct6798.snapshot_path().read_text(), snap)
        code, _ = self.cli("restore")
        self.assertEqual(code, 0)
        self.assert_stock()
        self.assertFalse(json.loads(pc_nct6798.state_path().read_text())["managed"])

    def test_I5_managed_without_snapshot_refuses(self):
        self.cli("apply", "quiet")
        pc_nct6798.snapshot_path().unlink()
        self.io.writes.clear()
        code, _ = self.cli("apply", "balanced")
        self.assertEqual(code, 2)
        self.assertEqual(self.io.writes, [])

    def test_I6_write_failure_on_3rd_write_restores(self):
        io = RecordingIO(fail_on_write=3)
        code, _ = self.cli("apply", "quiet", io=io)
        self.assertEqual(code, 1)
        self.assert_stock()
        self.assertEqual(json.loads(pc_nct6798.state_path().read_text()), {"managed": False})

    def test_I6_failure_prints_FAIL(self):
        import contextlib, io as iomod
        buf = iomod.StringIO()
        with contextlib.redirect_stdout(buf):
            code = PcNct6798(str(self.sys.root), io=RecordingIO(fail_on_write=3),
                             gpu_reader=list).apply("quiet")
        self.assertEqual(code, 1)
        self.assertRegex(buf.getvalue(), r"FAIL: pwm\d_\w+=\d+")

    def test_I6_readback_mismatch_restores(self):
        io = RecordingIO(corrupt_readback_on=5)
        code, _ = self.cli("apply", "quiet", io=io)
        self.assertEqual(code, 1)
        self.assert_stock()

    def test_verify_follows_and_detects_stuck_header(self):
        self.cli("apply", "quiet")
        b = PcNct6798(str(self.sys.root), io=self.io, gpu_reader=list, out=lambda *_: None)
        temps = hwmon.read_all_temps(b.io, b.chip)
        for n in MANAGED:
            h = b.read_header(n)
            self.sys.set(f"pwm{n}", round(pc_nct6798.curve_at(h["points"], temps[h["temp_sel"]])))
        self.assertEqual(self.cli("verify")[0], 0)
        self.sys.set("pwm2", 255 if int(self.sys.get("pwm2")) < 128 else 0)  # far from its curve
        self.assertEqual(self.cli("verify")[0], 1)

    def test_step_times_never_written(self):
        # Live evidence 2026-12-03: the BIOS value 0 cannot be written back and later writes left the
        # fans not following the curve. No profile, apply or restore may touch a step-time register.
        for seq in (["quiet"], ["balanced", "performance"], ["quiet", "performance", "balanced"]):
            io = RecordingIO()
            for profile in seq:
                self.assertEqual(self.cli("apply", profile, io=io)[0], 0)
            self.assertEqual(self.cli("restore", io=io)[0], 0)
            self.assertEqual([n for n in io.names() if "step_" in n], [], seq)

    def test_restore_does_not_rewrite_rounded_step_up(self):
        self.cli("apply", "quiet")
        io = RecordingIO()
        self.assertEqual(self.cli("restore", io=io)[0], 0)
        self.assert_stock()
        # step_up reads 400 against a stock 0: equal under the hardware rule, so no write
        self.assertEqual([n for n in io.names() if n.endswith("_step_up_time")], [])

    def test_performance_leaves_rounded_step_up_alone(self):
        self.sys.set("pwm2_step_up_time", 400)
        io = RecordingIO()
        self.assertEqual(self.cli("apply", "performance", io=io)[0], 0)
        self.assertNotIn("pwm2_step_up_time", io.names())

    def test_partial_restore_keeps_state_and_names_failures(self):
        import contextlib, io as iomod

        class FailTwice(RecordingIO):
            attempts = 0

            def write(inner, path, value):
                inner.attempts += 1
                if inner.attempts in (3, 4):
                    raise OSError(5, "injected write failure", str(path))
                super().write(path, value)

        buf = iomod.StringIO()
        with contextlib.redirect_stdout(buf):
            code = PcNct6798(str(self.sys.root), io=FailTwice(), gpu_reader=list).apply("quiet")
        self.assertEqual(code, 1)
        state = json.loads(pc_nct6798.state_path().read_text())
        self.assertTrue(state["managed"])
        self.assertEqual(state["profile"], "quiet")
        self.assertTrue(state["restore_failed"])
        self.assertTrue(pc_nct6798.snapshot_path().exists())
        self.assertIn("restore incomplete", buf.getvalue())
        self.assertIn(state["restore_failed"][0], buf.getvalue())

    def test_I7_second_apply_writes_nothing(self):
        self.cli("apply", "quiet")
        snap = pc_nct6798.snapshot_path().read_text()
        io = RecordingIO()
        import contextlib, io as iomod
        buf = iomod.StringIO()
        with contextlib.redirect_stdout(buf):
            code = PcNct6798(str(self.sys.root), io=io, gpu_reader=list).apply("quiet")
        self.assertEqual(code, 0)
        self.assertEqual(io.writes, [])
        self.assertIn("already applied", buf.getvalue())
        self.assertEqual(pc_nct6798.snapshot_path().read_text(), snap)

    def test_I8_write_order_never_dips(self):
        sequences = [["quiet"], ["balanced"], ["performance"], ["quiet", "balanced"],
                     ["balanced", "performance"], ["performance", "quiet"],
                     ["quiet", "performance"], ["performance", "balanced"], ["balanced", "quiet"]]
        for seq in sequences:
            for step in [*seq, "restore"]:
                with self.subTest(seq=seq, step=step):
                    before = {n: self.sys.points(n) for n in MANAGED}
                    io = RecordingIO()
                    args = ("restore",) if step == "restore" else ("apply", step)
                    self.assertEqual(self.cli(*args, io=io)[0], 0)
                    after = {n: self.sys.points(n) for n in MANAGED}
                    self.check_transients(before, io.writes, after)
            self.assert_stock()

    def check_transients(self, before, writes, after):
        state = {n: [list(p) for p in pts] for n, pts in before.items()}
        for path, value in writes:
            m = re.fullmatch(r"pwm(\d)_auto_point(\d)_(temp|pwm)", Path(path).name)
            if not m:
                continue
            n, k = int(m[1]), int(m[2])
            state[n][k - 1][0 if m[3] == "temp" else 1] = value
            temps = [t for t, _ in state[n]]
            self.assertEqual(temps, sorted(temps), f"temps out of order after {path}")
            for t in range(60, 101):
                floor = min(duty(before[n], t), duty(after[n], t))
                self.assertGreaterEqual(duty(state[n], t) + 1e-9, floor,
                                        f"pwm{n} dips at {t} C after {Path(path).name}={value}")

    def test_I8_order_rule(self):
        cur = {"step_up_time": 0, "step_down_time": 0, "temp_sel": 9,
               "points": [list(p) for p in HEADERS[4]["points"]]}
        new = dict(cur, points=[[35000, 64], [50000, 90], [62000, 140], [70000, 205], [78000, 255]])
        for a, b in ((cur, new), (new, cur)):
            writes = order_writes(a, b, True)
            first_temp = min(i for i, (k, _) in enumerate(writes) if k.endswith("_temp"))
            last_temp = max(i for i, (k, _) in enumerate(writes) if k.endswith("_temp"))
            for i, (k, v) in enumerate(writes):
                if k.endswith("_pwm"):
                    m = int(k[10]) - 1
                    if i < first_temp:
                        self.assertGreaterEqual(v, a["points"][m][1], f"{k} lowered before temps")
                    else:
                        self.assertGreater(i, last_temp, f"{k} written while temps move")
                        self.assertLessEqual(v, 255)
            for k, _ in writes[first_temp:last_temp + 1]:
                self.assertTrue(k.endswith("_temp"))
        self.assertEqual(order_writes(cur, dict(cur, temp_sel=8), True)[0], ("temp_sel", 8))
        self.assertEqual(order_writes(cur, dict(cur, temp_sel=8), False)[-1], ("temp_sel", 8))

    def test_hard_stop_untouched_headers_and_enable(self):
        io = RecordingIO()
        for args in (("apply", "quiet"), ("apply", "performance"), ("restore",),
                     ("apply", "balanced"), ("restore",)):
            self.assertEqual(self.cli(*args, io=io)[0], 0)
        names = io.names()
        self.assertTrue(names)
        self.assertFalse([n for n in names if n.endswith("_enable") or n.endswith("_mode")])
        self.assertFalse([n for n in names if int(n[3]) in UNTOUCHED])
        self.assertTrue(all(Path(p).parent == self.sys.chip for p, _ in io.writes))

    def test_status_text_no_tach(self):
        import contextlib, io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            __import__("k3power.cli", fromlist=["main"]).main(
                ["--sysfs", str(self.sys.root), "status"], io=self.io, gpu_reader=list)
        lines = {l.split()[0]: l for l in buf.getvalue().splitlines() if l.strip().startswith("fan")}
        for n in UNTOUCHED:
            self.assertIn("no tach (3-pin or unused)", lines[f"fan{n}"])
        self.assertIn("rpm 4470", lines["fan7"])

    def test_hard_stop_mode_never_written(self):
        io = RecordingIO()
        for args in (("apply", "quiet"), ("apply", "balanced"), ("apply", "performance"), ("restore",)):
            self.assertEqual(self.cli(*args, io=io)[0], 0)
        self.assertTrue(io.writes)
        self.assertEqual([n for n in io.names() if n.endswith("_mode")], [])
        b = PcNct6798(str(self.sys.root), io=io, gpu_reader=list)
        with self.assertRaises(Refused):  # since 2026-12-04 mode is writable, but only 0/1 on managed headers
            b._write(2, "mode", 2)
        with self.assertRaises(Refused):
            b._write(1, "mode", 1)

    def test_hard_stop_write_guard(self):
        b = PcNct6798(str(self.sys.root), io=self.io, gpu_reader=list)
        with self.assertRaises(Refused):
            b._write(1, "auto_point1_pwm", 255)
        with self.assertRaises(Refused):  # enable only takes 1 (manual) or 5 (SmartFan IV)
            b._write(2, "enable", 2)
        with self.assertRaises(Refused):
            b._write(7, "", 100)
        self.assertEqual(self.io.writes, [])

    def test_I4_fallback_and_refusal(self):
        self.sys.set("temp8_input", 127000)
        self.assertEqual(self.cli("apply", "quiet")[0], 0)
        self.assertEqual(self.sys.get("pwm2_temp_sel"), 2)  # CPUTIN fallback
        self.cli("restore")
        self.sys.set("temp2_input", 0)
        self.io.writes.clear()
        self.assertEqual(self.cli("apply", "quiet")[0], 2)
        self.assertEqual(self.io.writes, [])


class Commands(SandboxTest):
    def test_init_and_force(self):
        self.assertEqual(self.cli("init")[0], 0)
        cfg = json.loads(pc_nct6798.config_path().read_text())
        self.assertEqual(cfg["roles"], {"2": "case", "4": "cpu", "7": "pump"})
        self.assertEqual(cfg["ignore"], [1, 3, 5, 6])
        self.assertEqual(self.cli("init")[0], 2)
        self.assertEqual(self.cli("init", "--force")[0], 0)

    def test_restore_without_snapshot_refused(self):
        self.assertEqual(self.cli("restore")[0], 2)
        self.assertEqual(self.io.writes, [])

    def test_root_script_printed_not_run(self):
        import contextlib, io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = __import__("k3power.cli", fromlist=["main"]).main(["root-script"])
        self.assertEqual(code, 0)
        self.assertIn("NEEDS KENO", buf.getvalue())
        self.assertIn("constraint_0_power_limit_uw", buf.getvalue())
        self.assertEqual(self.user_files(), [])

    def test_profiles_lists_all(self):
        import contextlib, io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            __import__("k3power.cli", fromlist=["main"]).main(["profiles"])
        for name in ("quiet", "balanced", "performance", "stock"):
            self.assertIn(name, buf.getvalue())

    def test_bad_usage_exit_2(self):
        self.assertEqual(self.cli("apply", "loud")[0], 2)


if __name__ == "__main__":
    unittest.main()
