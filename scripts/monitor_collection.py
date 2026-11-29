"""Write a collection status report; optionally deliver alerts and an external dead-man ping."""
import argparse
import json
import os
from pathlib import Path
import sys

from ashare_data.product.collection_status import FREQUENCIES, monitor


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--notify", action="store_true", help="Enable configured notification endpoints")
    args = parser.parse_args()
    config = json.loads(args.config.expanduser().read_bytes())
    keys = [feed["id"] for feed in config["feeds"]]
    if (
        not keys or len(keys) != len(set(keys))
        or any(feed["frequency"] not in FREQUENCIES for feed in config["feeds"])
    ):
        parser.error("Configure unique feeds with known frequencies")
    notifications = {}
    if args.notify and config.get("notifications_file"):
        notifications = json.loads(Path(config["notifications_file"]).expanduser().read_bytes())
    _, failures = monitor(
        config,
        report_path=args.output,
        alert_url=(os.environ.get("ASHARE_COLLECTION_ALERT_URL") or notifications.get("alert_url"))
        if args.notify else None,
        heartbeat_url=(os.environ.get("ASHARE_COLLECTION_HEARTBEAT_URL") or notifications.get("heartbeat_url"))
        if args.notify else None,
    )
    for failure in failures:
        print(failure, file=sys.stderr)
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
