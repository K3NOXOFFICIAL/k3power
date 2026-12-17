# k3power

Fan, temperature and power control for Linux machines, with a TUI.

- Reads and writes fan/temperature controls through hwmon and sysfs. No pip dependencies (Python stdlib only).
- Ships backends for the nct6798 Super-I/O fan controller (desktop) and AMD Zen laptops.
- Dry-run friendly: inspect state first, change targets second.

## Usage

```
usage: k3power [-h] [--sysfs ROOT]
               {status,init,profiles,apply,restore,verify,snapshot,root-script,tui,release,target} ...

Quieter fans via hardware curves.

positional arguments:
  {status,init,profiles,apply,restore,verify,snapshot,root-script,tui,release,target}
    target              quiet up to a temperature, then ramp linearly to 255

options:
  -h, --help            show this help message and exit
  --sysfs ROOT          sysfs root (default /)
```

## Safety

Fan and power settings can overheat hardware. Read `docs/SPEC.md` first, keep the defaults until you know your limits, and check the temperatures after every change.

## Development

Tests use `unittest`:

```
python3 -m unittest discover tests
```
