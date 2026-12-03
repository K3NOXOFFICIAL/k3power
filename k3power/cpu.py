"""Read-only cpufreq and RAPL status."""

from pathlib import Path


def _read(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def _watts(path):
    v = _read(path)
    return int(v) / 1e6 if v and v.isdigit() else None


def read_cpu(root="/"):
    rapl = Path(root) / "sys/class/powercap/intel-rapl:0"
    policy = Path(root) / "sys/devices/system/cpu/cpufreq/policy0"
    return {
        "pl1_w": _watts(rapl / "constraint_0_power_limit_uw"),
        "pl2_w": _watts(rapl / "constraint_1_power_limit_uw"),
        "driver": _read(policy / "scaling_driver"),
        "governor": _read(policy / "scaling_governor"),
        "epp": _read(policy / "energy_performance_preference"),
    }
