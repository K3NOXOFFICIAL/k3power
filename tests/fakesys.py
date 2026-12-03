"""Fake sysfs tree with the measured kenos-pc nct6798 values, a recording IO, and a sandbox TestCase."""

import contextlib
import io
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from k3power.cli import main  # noqa: E402
from k3power.hwmon import SysIO  # noqa: E402

TEMPS = [(1, "SYSTIN", 36000), (2, "CPUTIN", 49000), (3, "AUXTIN0", 17000), (4, "AUXTIN1", 15000),
         (5, "AUXTIN2", 127000), (6, "AUXTIN3", 30000), (7, "AUXTIN4", 127000),
         (8, "PECI Agent 0", 64000), (9, "PECI Agent 0 Calibration", 45000),
         (10, "PCH_CHIP_CPU_MAX_TEMP", 0), (11, "PCH_CHIP_TEMP", 74000), (12, "PCH_CPU_TEMP", 0)]
FLAT = [(0, 255), (100000, 255), (100000, 255), (100000, 255), (100000, 255)]
HEADERS = {
    1: {"rpm": 0, "pwm": 255, "points": FLAT},
    2: {"rpm": 1553, "pwm": 178, "points": [(20000, 153), (45000, 178), (60000, 216), (70000, 255), (125000, 255)]},
    3: {"rpm": 0, "pwm": 115, "points": [(40000, 91), (65000, 140), (75000, 165), (88000, 255), (125000, 255)],
        "up": 8000, "down": 2000},
    4: {"rpm": 3068, "pwm": 136, "points": [(20000, 51), (45000, 102), (65000, 178), (70000, 255), (125000, 255)]},
    5: {"rpm": 0, "pwm": 255, "points": FLAT},
    6: {"rpm": 0, "pwm": 255, "points": FLAT},
    7: {"rpm": 4470, "pwm": 255, "points": FLAT},
}


def _put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{value}\n")


class FakeSys:
    def __init__(self, base, chip_index=1):
        self.root = Path(base)
        hw = self.root / "sys/class/hwmon"
        names = {0: "acpitz", 8: "coretemp", chip_index: "nct6798"}
        for i, name in names.items():
            _put(hw / f"hwmon{i}" / "name", name)
        self.chip = hw / f"hwmon{chip_index}"
        for n, label, value in TEMPS:
            _put(self.chip / f"temp{n}_label", label)
            _put(self.chip / f"temp{n}_input", value)
        for n, h in HEADERS.items():
            _put(self.chip / f"fan{n}_input", h["rpm"])
            regs = {"": h["pwm"], "_enable": 5, "_mode": 1, "_temp_sel": 9,
                    "_step_up_time": h.get("up", 0), "_step_down_time": h.get("down", 0),
                    "_floor": 0, "_start": 0, "_stop_time": 0, "_target_temp": 0,
                    "_temp_tolerance": 0, "_crit_temp_tolerance": 0}
            for m, (t, p) in enumerate(h["points"], 1):
                regs[f"_auto_point{m}_temp"] = t
                regs[f"_auto_point{m}_pwm"] = p
            for suffix, value in regs.items():
                _put(self.chip / f"pwm{n}{suffix}", value)
        core = hw / "hwmon8"
        _put(core / "temp1_label", "Package id 0")
        _put(core / "temp1_input", 57000)
        rapl = self.root / "sys/class/powercap/intel-rapl:0"
        _put(rapl / "constraint_0_power_limit_uw", 125000000)
        _put(rapl / "constraint_1_power_limit_uw", 4095000000)
        pol = self.root / "sys/devices/system/cpu/cpufreq/policy0"
        _put(pol / "scaling_driver", "intel_pstate")
        _put(pol / "scaling_governor", "performance")
        _put(pol / "energy_performance_preference", "performance")

    def set(self, name, value):
        _put(self.chip / name, value)

    def get(self, name):
        return int((self.chip / name).read_text())

    def pwm_files(self):
        return {p.name: p.read_text() for p in sorted(self.chip.glob("pwm*"))}

    def points(self, n):
        return [[self.get(f"pwm{n}_auto_point{m}_temp"), self.get(f"pwm{n}_auto_point{m}_pwm")]
                for m in range(1, 6)]


class RecordingIO(SysIO):
    """Records writes. fail_on_write=N raises OSError on the Nth write; corrupt_readback_on=N
    returns a wrong value for the read-back after the Nth write. Both faults fire once."""

    def __init__(self, fail_on_write=None, corrupt_readback_on=None):
        self.writes = []
        self.fail_on_write = fail_on_write
        self.corrupt_readback_on = corrupt_readback_on
        self._count = 0
        self._corrupt = None

    def write(self, path, value):
        self._count += 1
        if self._count == self.fail_on_write:
            self.fail_on_write = None
            raise OSError(5, "injected write failure", str(path))
        self.writes.append((str(path), int(value)))
        super().write(path, value)
        if str(path).endswith("_auto_point5_pwm"):
            # Real chip, 2026-12-03: the last point's pwm is forced to 255 (153 read back 255).
            super().write(path, 255)
        if str(path).endswith(("_step_up_time", "_step_down_time")):
            # Real chip, 2026-12-03: 1000 reads back 1200, 0 reads back 400 (400 ms grid, one step minimum).
            super().write(path, max(400, -(-int(value) // 400) * 400))
        if self._count == self.corrupt_readback_on:
            self.corrupt_readback_on = None
            self._corrupt = str(path)

    def read(self, path):
        value = super().read(path)
        if self._corrupt == str(path):
            self._corrupt = None
            return str(int(value) + 1)
        return value

    def names(self):
        return [Path(p).name for p, _ in self.writes]


class SandboxTest(unittest.TestCase):
    """HOME and XDG_* point into a temp dir; sysfs is a FakeSys. Nothing real is touched."""

    chip_index = 1

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="k3power-test-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        env = {"HOME": str(self.tmp / "home"), "XDG_CONFIG_HOME": str(self.tmp / "config"),
               "XDG_STATE_HOME": str(self.tmp / "state")}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sys = FakeSys(self.tmp / "root", self.chip_index)
        self.io = RecordingIO()

    def cli(self, *args, io=None):
        out = io_buf = __import__("io").StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io_buf):
            code = main(["--sysfs", str(self.sys.root), *args], io=io or self.io, gpu_reader=list)
        return code, io_buf.getvalue()

    def user_files(self):
        return sorted(str(p) for d in ("config", "state", "home") for p in (self.tmp / d).rglob("*"))


__all__ = ["FakeSys", "RecordingIO", "SandboxTest", "HEADERS", "io"]
