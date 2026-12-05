"""Manual fans return to their hardware curve when the TUI ends by SIGHUP or SIGTERM, not only on a normal exit."""
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from k3power.tui import EXIT_SIGNALS, release_on_exit

REPO = Path(__file__).resolve().parents[1]
READY = "ready"
RELEASED = "released"


def child_source(log):
    return (
        "import sys, time\n"
        f"sys.path.insert(0, {str(REPO)!r})\n"
        "from k3power.tui import release_on_exit\n"
        "class Backend:\n"
        "    def release_all(self):\n"
        f"        open({str(log)!r}, 'w').write({RELEASED!r})\n"
        "with release_on_exit(Backend()):\n"
        f"    print({READY!r}, flush=True)\n"
        "    time.sleep(30)\n"
    )


class ExitSignalReleasesFans(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.log = Path(self.tmp.name) / "release.log"

    def tearDown(self):
        self.tmp.cleanup()

    def send_and_wait(self, sig):
        child = subprocess.Popen(
            [sys.executable, "-c", child_source(self.log)], stdout=subprocess.PIPE, text=True
        )
        try:
            self.assertEqual(child.stdout.readline().strip(), READY)
            child.send_signal(sig)
            return child.wait(timeout=10)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
            child.stdout.close()

    def assert_released(self):
        self.assertTrue(self.log.exists(), "no release on this signal: manual fans would stay in manual mode")
        self.assertEqual(self.log.read_text(), RELEASED)

    def test_sighup_releases_manual_fans(self):
        code = self.send_and_wait(signal.SIGHUP)
        self.assert_released()
        self.assertEqual(code, 0)

    def test_sigterm_releases_manual_fans(self):
        code = self.send_and_wait(signal.SIGTERM)
        self.assert_released()
        self.assertEqual(code, 0)

    def test_exit_signals_cover_sighup_and_sigterm(self):
        self.assertEqual(set(EXIT_SIGNALS), {signal.SIGTERM, signal.SIGHUP})


class ReleaseOnExitBlock(unittest.TestCase):
    def test_normal_exit_releases_once_and_restores_handlers(self):
        calls = []

        class Backend:
            def release_all(self):
                calls.append("released")

        before = {sig: signal.getsignal(sig) for sig in EXIT_SIGNALS}
        with release_on_exit(Backend()):
            pass
        self.assertEqual(calls, ["released"])
        self.assertEqual({sig: signal.getsignal(sig) for sig in EXIT_SIGNALS}, before)

    def test_error_inside_block_still_releases_and_propagates(self):
        calls = []

        class Backend:
            def release_all(self):
                calls.append("released")

        with self.assertRaises(RuntimeError):
            with release_on_exit(Backend()):
                raise RuntimeError("boom")
        self.assertEqual(calls, ["released"])


if __name__ == "__main__":
    unittest.main()
