"""Render (do not install) the independent macOS collection-monitor launch agent."""
import argparse
from pathlib import Path
import plistlib


def render(*, python, config, report, output, interval=300):
    def absolute(path):
        return str(Path(path).expanduser().absolute())

    report = Path(absolute(report))
    script = Path(__file__).with_name("monitor_collection.py").resolve()
    value = {
        "Label": "local.ashare-data.collection-monitor",
        "ProgramArguments": [
            absolute(python), str(script), "--config", absolute(config), "--output", str(report), "--notify",
        ],
        "RunAtLoad": True,
        "StartInterval": interval,
        "ProcessType": "Background",
        "StandardOutPath": str(report.with_suffix(".stdout.log")),
        "StandardErrorPath": str(report.with_suffix(".stderr.log")),
    }
    report.parent.mkdir(parents=True, exist_ok=True)
    output = Path(absolute(output))
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(plistlib.dumps(value))
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("python", "config", "report", "output"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--interval", type=int, default=300)
    args = parser.parse_args()
    if args.interval < 1:
        parser.error("Use a positive interval in seconds")
    print(render(**vars(args)))


if __name__ == "__main__":
    main()
