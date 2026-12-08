"""Quitting the real curses TUI (Ctrl+C or q) is a clean exit: no traceback, status 0 (Keno, 2026-12-08)."""
import fcntl
import os
import pty
import select
import signal
import struct
import sys
import termios
import time
import unittest

from fakesys import SandboxTest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DRAWN = b"K3POWER"
DEADLINE_S = 20


class QuitCleanly(SandboxTest):
    def run_tui_and_press(self, key):
        """Start `k3power tui` on a pty against the fake sysfs, press `key` once drawn, return (status, output)."""
        pid, fd = pty.fork()
        if pid == 0:  # child: a session leader with the pty as its terminal, so ^C becomes SIGINT
            os.chdir(REPO)
            env = {**os.environ, "TERM": "xterm-256color", "LINES": "50", "COLUMNS": "140"}
            os.execvpe(sys.executable, [sys.executable, "-m", "k3power", "--sysfs", str(self.sys.root), "tui"], env)
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 140, 0, 0))
        out, sent, end = b"", False, time.monotonic() + DEADLINE_S
        try:
            while time.monotonic() < end:
                if not select.select([fd], [], [], 0.2)[0]:
                    continue
                try:
                    chunk = os.read(fd, 65536)
                except OSError:  # EIO: the child closed the pty
                    break
                if not chunk:
                    break
                out += chunk
                if not sent and DRAWN in out:
                    os.write(fd, key)
                    sent = True
            else:
                self.fail(f"TUI did not exit within {DEADLINE_S} s after {key!r}; sent={sent}")
            _, status = os.waitpid(pid, 0)
            return os.waitstatus_to_exitcode(status), out.decode("utf-8", "replace")
        finally:
            try:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
            except (ProcessLookupError, ChildProcessError):
                pass
            os.close(fd)

    def assert_clean(self, key):
        code, text = self.run_tui_and_press(key)
        self.assertNotIn("Traceback", text)
        self.assertNotIn("KeyboardInterrupt", text)
        self.assertEqual(code, 0, text[-400:])

    def test_ctrl_c_quits_cleanly(self):
        self.assert_clean(b"\x03")

    def test_q_quits_cleanly(self):
        self.assert_clean(b"q")


if __name__ == "__main__":
    unittest.main()
