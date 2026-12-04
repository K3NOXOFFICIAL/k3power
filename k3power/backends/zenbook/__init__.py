"""zenbook backend: the zenpower laptop tool (ZenBook Duo UX482EGR), ported unchanged.

zenpower_cli.py is the zenpower CLI/TUI byte for byte, except its sys.path line, which points at lib/.
lib/ holds the adaptive controller modules (policy, learn, tune, daemon), also untouched. The laptop's
own state paths (~/.config/zenpower, ~/.local/state/zenpower) are kept, so a running zenpower-auto
service is not disturbed. k3power only runs the CLI; it never installs or restarts a service.
"""

import contextlib
import io as _io
import json
import runpy
import sys
from pathlib import Path

from ... import core

CLI = Path(__file__).resolve().parent / "zenpower_cli.py"
DMI_PRODUCT = "sys/class/dmi/id/product_name"
UNSUPPORTED = "not supported on zenbook: zenpower profiles differ; use `k3power tui`"


def _run(argv, capture=True):
    """Run the packaged CLI as `zenpower <argv>`. Returns (exit code, stdout)."""
    buf, old_argv = _io.StringIO(), sys.argv
    sys.argv = [str(CLI), *argv]
    code = 0
    try:
        with contextlib.redirect_stdout(buf) if capture else contextlib.nullcontext():
            runpy.run_path(str(CLI), run_name="__main__")
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
    finally:
        sys.argv = old_argv
    return code, buf.getvalue()


@core.register
class Zenbook(core.Backend):
    name = "zenbook"

    @classmethod
    def probe(cls, root):
        try:
            return "zenbook" in (Path(root) / DMI_PRODUCT).read_text().lower()
        except OSError:
            return False

    def __init__(self, root="/", io=None, gpu_reader=None, out=print):
        self.root, self.out = root, out

    def status(self):
        code, out = _run(["--json"])
        if code != 0:
            raise core.Failed(f"zenpower --json exited {code}")
        return json.loads(out)

    def apply(self, profile, dry_run=False):
        raise core.Refused(UNSUPPORTED)

    def restore(self):
        raise core.Refused(UNSUPPORTED)

    def snapshot(self):
        raise core.Refused(UNSUPPORTED)

    def verify(self):
        raise core.Refused(UNSUPPORTED)

    def tui_main(self, sysfs_root="/"):
        """The zenpower TUI, unchanged."""
        return _run([], capture=False)[0]
