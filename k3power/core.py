"""Backend ABC and registry, host detection, XDG paths, JSON helpers."""

import json
import os
import socket
import subprocess
from abc import ABC, abstractmethod
from pathlib import Path


class Refused(Exception):
    """A safety gate or bad usage stopped the command (exit 2)."""


class Failed(Exception):
    """A step failed after writes began (exit 1)."""


def config_dir():
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "k3power"


def state_dir():
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(base) / "k3power"


def load_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        return default


def save_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)


def hostname():
    return socket.gethostname()


def _num(text):
    try:
        return float(text) if "." in text else int(text)
    except ValueError:
        return None


def read_gpus():
    """Read-only GPU temps via nvidia-smi; [] when it is missing or fails."""
    query = "index,name,temperature.gpu,fan.speed,power.draw"
    try:
        out = subprocess.run(
            ["nvidia-smi", f"--query-gpu={query}", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5, check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    gpus = []
    for line in out.splitlines():
        f = [x.strip() for x in line.split(",")]
        if len(f) == 5:
            gpus.append({"index": _num(f[0]), "name": f[1], "temp_c": _num(f[2]),
                         "fan_pct": _num(f[3]), "power_w": _num(f[4])})
    return gpus


class Backend(ABC):
    name = ""
    tui_main = None  # a backend with its own TUI sets this to a callable(sysfs_root)

    @classmethod
    @abstractmethod
    def probe(cls, root): ...

    @abstractmethod
    def status(self): ...

    def unlock_status(self):
        """Root-only knobs a group rule can unlock. Read-only. Backends without such knobs report nothing."""
        return {}

    @abstractmethod
    def apply(self, profile, dry_run=False): ...

    @abstractmethod
    def restore(self): ...

    @abstractmethod
    def snapshot(self): ...


REGISTRY = []


def register(cls):
    REGISTRY.append(cls)
    return cls


def detect(root="/"):
    from . import backends  # noqa: F401  (importing registers the backends)
    for cls in REGISTRY:
        if cls.probe(root):
            return cls
    return None
