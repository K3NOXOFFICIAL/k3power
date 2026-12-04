"""Zenbook backend: detection, routing, byte-identical port. Also loads the moved zenpower tests."""
import sys
import unittest
from pathlib import Path
from unittest import mock

from fakesys import SandboxTest
from k3power import cli, core
from k3power.backends import zenbook
from k3power.backends.pc_nct6798 import PcNct6798

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parent
LIB = REPO / "k3power" / "backends" / "zenbook" / "lib"


def fake_laptop(root, name="ZenBook UX482EGR_UX482EGR"):
    path = Path(root) / zenbook.DMI_PRODUCT
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(name + "\n")


class ZenbookPortTest(SandboxTest):
    def laptop(self):
        root = self.tmp / "laptop"
        fake_laptop(root)
        return root

    def test_dmi_zenbook_selects_zenbook_backend(self):
        self.assertIs(core.detect(str(self.laptop())), zenbook.Zenbook)

    def test_pc_board_still_selects_pc_backend(self):
        self.assertIs(core.detect(str(self.sys.root)), PcNct6798)

    def test_unknown_machine_selects_nothing(self):
        root = self.tmp / "other"
        fake_laptop(root, "OptiPlex 7090")
        self.assertIsNone(core.detect(str(root)))

    def test_tui_command_routes_to_the_zenpower_tui(self):
        with mock.patch.object(zenbook, "_run", return_value=(0, "")) as run:
            code = cli.main(["--sysfs", str(self.laptop()), "tui"])
        self.assertEqual(code, 0)
        run.assert_called_once_with([], capture=False)

    def test_status_returns_zenpower_json(self):
        with mock.patch.object(zenbook, "_run", return_value=(0, '{"acpitz_c": 55.0}')):
            self.assertEqual(zenbook.Zenbook(str(self.tmp)).status(), {"acpitz_c": 55.0})

    def test_apply_is_refused_not_guessed(self):
        self.assertEqual(cli.main(["--sysfs", str(self.laptop()), "apply", "quiet"]), 2)

    def test_packaged_cli_differs_from_vendor_only_in_the_path_line(self):
        vendor = (REPO / "vendor" / "zenpower-cli").read_text().splitlines()
        ported = zenbook.CLI.read_text().splitlines()
        self.assertEqual(len(vendor), len(ported))
        self.assertEqual([i for i, (a, b) in enumerate(zip(vendor, ported)) if a != b], [16])

    def test_lib_modules_are_untouched(self):
        for name in ("policy", "learn", "tune", "daemon"):
            self.assertEqual((REPO / "vendor" / "zenpower" / f"{name}.py").read_bytes(),
                             (LIB / f"{name}.py").read_bytes(), name)

    def test_tui_hook_is_callable(self):
        self.assertTrue(callable(zenbook.Zenbook(str(self.tmp)).tui_main))


def load_tests(loader, tests, pattern):
    """Add the three moved zenpower test files (they import policy/learn/tune by bare name)."""
    for p in (str(LIB), str(TESTS / "zenbook")):
        if p not in sys.path:
            sys.path.insert(0, p)
    for name in ("test_policy", "test_tune", "test_heal"):
        tests.addTests(loader.loadTestsFromName(name))
    return tests


if __name__ == "__main__":
    unittest.main()
