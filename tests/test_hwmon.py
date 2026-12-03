import unittest

from fakesys import SandboxTest
from k3power import hwmon


class ChipAtHwmon3(SandboxTest):
    chip_index = 3

    def test_find_chip_by_name_not_number(self):
        self.assertEqual(hwmon.find_chip(self.sys.root, "nct6798"), self.sys.chip)
        self.assertTrue(str(self.sys.chip).endswith("hwmon3"))
        code, _ = self.cli("status", "--json")
        self.assertEqual(code, 0)


class HwmonTest(SandboxTest):
    def test_missing_chip(self):
        self.assertIsNone(hwmon.find_chip(self.sys.root, "nct6799"))

    def test_labels_resolve_to_index(self):
        labels = hwmon.temp_labels(hwmon.SysIO(), self.sys.chip)
        self.assertEqual(labels["PECI Agent 0"], 8)
        self.assertEqual(labels["PECI Agent 0 Calibration"], 9)
        self.assertEqual(labels["CPUTIN"], 2)


if __name__ == "__main__":
    unittest.main()
