"""Find hwmon chips by name under a sysfs root; sysfs read/write helpers."""

from pathlib import Path


class SysIO:
    """Every sysfs read and write goes through here, so tests can record and inject faults."""

    def read(self, path):
        return Path(path).read_text().strip()

    def read_int(self, path):
        return int(self.read(path))

    def write(self, path, value):
        with open(path, "w") as f:
            f.write(f"{value}\n")


def find_chip(root, name):
    for d in sorted((Path(root) / "sys/class/hwmon").glob("hwmon*")):
        try:
            if (d / "name").read_text().strip() == name:
                return d
        except OSError:
            continue
    return None


def temp_labels(io, chip):
    """{label: N} for every tempN_label; the first N wins on duplicate labels."""
    out = {}
    for p in sorted(chip.glob("temp*_label"), key=lambda p: int(p.name[4:-6])):
        try:
            out.setdefault(io.read(p), int(p.name[4:-6]))
        except OSError:
            continue
    return out


def read_temp_c(io, chip, n):
    return io.read_int(chip / f"temp{n}_input") / 1000


def read_all_temps(io, chip):
    out = {}
    for p in chip.glob("temp*_input"):
        try:
            out[int(p.name[4:-6])] = io.read_int(p) / 1000
        except (OSError, ValueError):
            continue
    return out
