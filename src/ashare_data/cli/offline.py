"""Preview/publish a local CMES bar dropbox or export a pinned development sample."""

import argparse
import csv
import json
import sqlite3
from zipfile import BadZipFile

from ashare_data.core.model import DataError
from ashare_data.storage.development_sample import SAMPLE_TYPES, export_sample
from ashare_data.storage.offline_market import offline_dropbox


def main(argv=None):
    parser = argparse.ArgumentParser(prog="ashare-data offline", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for action in ("preview", "publish"):
        cmd = sub.add_parser(action)
        cmd.add_argument("--release-root", required=True)
        cmd.add_argument("--inbox", required=True)
        cmd.add_argument("--start")
        cmd.add_argument("--end")
        cmd.add_argument("--security", nargs="+")
        cmd.add_argument("--encoding", choices=("utf-8-sig", "gb18030"), default="utf-8-sig")
        if action == "publish":
            cmd.add_argument("--confirm", required=True, help="import_id returned by preview")
            cmd.add_argument("--parent", required=True, help="manifest_sha256 returned by preview")
            cmd.add_argument("--free-reserve-gib", type=float, default=0)
    export = sub.add_parser("export-sample")
    export.add_argument("--release-root", required=True)
    export.add_argument("--release-id", type=int)
    export.add_argument("--manifest-sha256")
    export.add_argument("--destination", required=True)
    export.add_argument("--security", nargs="+", required=True)
    export.add_argument("--start", required=True)
    export.add_argument("--end", required=True)
    export.add_argument("--types", nargs="+", choices=SAMPLE_TYPES, default=("bars_1d", "calendar"))
    export.add_argument("--warmup-sessions", type=int, default=20, help="Previous formal trading sessions for daily bars (default 20)")
    export.add_argument("--membership-group", action="append", default=[],
                        help="Complete group: csi_index/000300 or sw_industry/801010.SI; repeatable")
    export.add_argument("--fact-kind", action="append",
                        help="Selected scheduled fact kind, e.g. distribution; defaults to all kinds")
    args = parser.parse_args(argv)
    try:
        if args.command == "export-sample":
            result = export_sample(
                args.release_root, args.destination, securities=args.security, start=args.start,
                end=args.end, types=args.types, release_id=args.release_id,
                manifest_sha256=args.manifest_sha256, membership_groups=args.membership_group,
                facts_kinds=args.fact_kind, warmup_sessions=args.warmup_sessions,
            )
        else:
            reserve = getattr(args, "free_reserve_gib", 0)
            if reserve < 0:
                raise ValueError("Reserve must be nonnegative")
            result = offline_dropbox(
                args.release_root, args.inbox, start=args.start, end=args.end,
                securities=args.security, encoding=args.encoding,
                confirmed_import=getattr(args, "confirm", None),
                expected_parent=getattr(args, "parent", None),
                free_reserve_bytes=int(reserve * 1024**3),
            )
        print(json.dumps(result, ensure_ascii=False, default=str, allow_nan=False))
        return 0
    except (DataError, OSError, ValueError, OverflowError, csv.Error, BadZipFile, sqlite3.Error) as error:
        details = (error.as_dict() if isinstance(error, DataError)
                   else {"code": "OFFLINE_INPUT_OR_IO", "message": str(error)})
        print(json.dumps({"error": details}, ensure_ascii=False))
        return 2
