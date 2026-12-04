"""tuned self-heal in set_profile (2026-12-02).

tuned 2.28 leaks udev filters on every profile switch; after ~200 switches its profile thread dies and
tuned-adm prints "Cannot enable the tuning." Then set_profile restarts tuned.service once (rate-limited)
and retries.
"""
import importlib.machinery, importlib.util, os, unittest
from unittest import mock

_P = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "k3power", "backends", "zenbook", "zenpower_cli.py")
_L = importlib.machinery.SourceFileLoader("zenpower_cli", _P)
_S = importlib.util.spec_from_loader("zenpower_cli", _L)
zp = importlib.util.module_from_spec(_S)
_L.exec_module(zp)

CRASH = (1, "Cannot enable the tuning.")


class HealTest(unittest.TestCase):
    def setUp(self):
        zp._LAST_TUNED_HEAL[0] = 0.0
        self.calls = []
        self.p = [
            mock.patch.object(zp, "profiles", return_value=[{"name": "zenbook-cool"}]),
            mock.patch.object(zp, "active_profile", return_value="zenbook-cool"),
            mock.patch.object(zp, "rd_int", return_value=10_000_000),
            mock.patch.object(zp.time, "sleep"),
        ]
        for p in self.p:
            p.start()

    def tearDown(self):
        for p in self.p:
            p.stop()

    def _run(self, results):
        it = iter(results)

        def fake(cmd, timeout=20):
            self.calls.append(cmd)
            return next(it)
        return mock.patch.object(zp, "run", side_effect=fake)

    def test_crash_restarts_tuned_and_retries(self):
        with self._run([CRASH, (0, ""), (0, "")]):
            ok, msg = zp.set_profile("zenbook-cool", rearm=False)
        self.assertTrue(ok, msg)
        self.assertEqual(self.calls[1], ["systemctl", "restart", "tuned.service"])
        self.assertEqual(self.calls[2][:2], ["tuned-adm", "profile"])
        self.assertIn("tuned restarted", msg)

    def test_heal_is_rate_limited(self):
        with self._run([CRASH, (0, ""), (0, ""), CRASH]):
            zp.set_profile("zenbook-cool", rearm=False)
            ok, _ = zp.set_profile("zenbook-cool", rearm=False)
        self.assertFalse(ok)
        self.assertEqual(sum(c[0] == "systemctl" for c in self.calls), 1)

    def test_other_failure_does_not_restart(self):
        with self._run([(1, "Unable to switch profile: x")]):
            ok, _ = zp.set_profile("zenbook-cool", rearm=False)
        self.assertFalse(ok)
        self.assertFalse(any(c[0] == "systemctl" for c in self.calls))


if __name__ == "__main__":
    unittest.main()
