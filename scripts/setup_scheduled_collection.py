"""Prepare or migrate Mac mini daily/minute collection, backfill, and launchd schedules.

Updates existing CONFIG.json bindings when migrating an existing updater root,
and never installs launchd services unless --install-launch-agents is passed.
"""

import argparse
from datetime import datetime
import json
from pathlib import Path
import plistlib
import shutil
import subprocess
from zoneinfo import ZoneInfo

from ashare_data.cli.daily_increment import main as daily_update_cli
from ashare_data.market.benchmarks import BENCHMARKS, DEFAULT_BENCHMARKS
from ashare_data.storage.daily_increment import IncrementStore, rebind_config
from ashare_data.storage.market_release import atomic_write, canonical


def _write_plist(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(plistlib.dumps(payload, sort_keys=True))
    return str(path)



def default_monitor_config(updater_root, release_root, benchmark_securities, state_dir=None):
    root = Path(updater_root)
    state = Path(state_dir) if state_dir else root
    feeds = [
        dict(id="equity", label="个股日线", frequency="session", tables=["bars_1d"],
             asset_class="equity", coverage_kind="daily", job="market"),
        dict(id="minute", label="个股 1 分钟线", frequency="session", tables=["bars_1m"],
             asset_class="equity", coverage_kind="minute", job="market"),
    ]
    if benchmark_securities:
        feeds.append(dict(id="benchmark", label="基准指数日线", frequency="session", tables=["bars_1d"],
                          asset_class="index", coverage_kind="benchmark", securities=list(benchmark_securities),
                          job="market"))
    for kind, label, frequency, day_field in [
        ("distribution", "分红送转", "event", "observed_at"),
        ("security_status", "证券状态", "session", "effective_date"),
        ("filing", "财报", "event", "observed_at"),
    ]:
        feeds.append(dict(id=kind, label=label, frequency=frequency, scheduled_fact_kind=kind,
                          scheduled_fact_date=day_field, due="23:30", job="facts"))
    feeds.extend([
        dict(id="index_members", label="指数成分", frequency="session",
             membership_kind="csi_index", membership_groups=["000300", "000905"]),
        dict(id="industry", label="申万行业", frequency="session", membership_kind="sw_industry"),
    ])
    return dict(release_root=str(release_root), calendar_db=str(root / "control.sqlite3"),
                jobs={
                    "market": dict(label="盘后正式发布", report=str(state / "market-evening-latest.json")),
                    "facts": dict(label="公司事件与财报", format="dated_facts",
                                  report=str(root / "scheduled-facts" / "{day}" / "result.json"),
                                  lock=str(root / "scheduled-facts" / "scheduled-facts.lock")),
                }, feeds=feeds)

def render_launch_agents(
    output_dir,
    *,
    market_python,
    updater_root,
    free_python=None,
    registry_profile=None,
    dispatcher_script=None,
    macro_config=None,
    release_root=None,
    monitor_config=None,
    collection_state_dir=None,
):
    output_dir = Path(output_dir).expanduser().resolve()
    updater_root = Path(updater_root).expanduser().resolve()
    market_python = str(Path(market_python).expanduser().absolute())
    state_dir = Path(collection_state_dir).expanduser().resolve() if collection_state_dir else updater_root
    logs_dir = state_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    plists = {}

    # 1. Weekday 16:10 Asia/Shanghai: capture universe + Sina 1-minute rolling window after close.
    close_script = state_dir / "run-close-capture.sh"
    close_script.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        "TODAY=$(TZ=Asia/Shanghai date +%F)\n"
        f'exec "{market_python}" -B -m ashare_data.cli daily-update run '
        f'--root "{updater_root}" --date "$TODAY" --phase close\n',
        encoding="utf-8",
    )
    close_script.chmod(0o755)
    weekday_intervals = [{"Weekday": d, "Hour": 16, "Minute": 10} for d in (1, 2, 3, 4, 5)]
    plists["market_close_capture"] = _write_plist(
        output_dir / "local.ashare-data.market-close-capture.plist",
        {
            "Label": "local.ashare-data.market-close-capture",
            "ProgramArguments": ["/bin/sh", str(close_script)],
            "StartCalendarInterval": weekday_intervals,
            "RunAtLoad": False,
            "ProcessType": "Background",
            "StandardOutPath": str(logs_dir / "market-close-capture.log"),
            "StandardErrorPath": str(logs_dir / "market-close-capture.err.log"),
        },
    )

    # 2. Daily 20:35: reconcile BaoStock daily/status/factors + Sohu fallback + publish MarketRelease.
    plists["market_evening_publish"] = _write_plist(
        output_dir / "local.ashare-data.market-evening-publish.plist",
        {
            "Label": "local.ashare-data.market-evening-publish",
            "ProgramArguments": [
                market_python,
                "-B",
                "-m",
                "ashare_data.cli",
                "daily-update",
                "run",
                "--root",
                str(updater_root),
                "--due",
                "--publish-if-mounted",
                "--run-report",
                str(state_dir / "market-evening-latest.json"),
            ],
            "StartCalendarInterval": {"Hour": 20, "Minute": 35},
            "RunAtLoad": False,
            "ProcessType": "Background",
            "StandardOutPath": str(logs_dir / "market-evening-publish.log"),
            "StandardErrorPath": str(logs_dir / "market-evening-publish.err.log"),
        },
    )

    # 3. Daily 21:05: unified free-updates 198+19 registry dispatch.
    if free_python and registry_profile and dispatcher_script:
        free_logs = Path(registry_profile).expanduser().resolve().parent / "logs"
        free_logs.mkdir(parents=True, exist_ok=True)
        plists["free_registry_dispatch"] = _write_plist(
            output_dir / "local.ashare-data.scoped-incremental.plist",
            {
                "Label": "local.ashare-data.scoped-incremental",
                "ProgramArguments": [
                    str(Path(free_python).expanduser().absolute()),
                    "-I",
                    str(Path(dispatcher_script).expanduser().resolve()),
                    "--profile",
                    str(Path(registry_profile).expanduser().resolve()),
                    "--execute",
                ],
                "StartCalendarInterval": {"Hour": 21, "Minute": 5},
                "RunAtLoad": False,
                "ProcessType": "Background",
                "StandardOutPath": str(free_logs / "scoped-incremental.log"),
                "StandardErrorPath": str(free_logs / "scoped-incremental.err.log"),
            },
        )

    # 4. Daily 21:45: macro staging & deduplicated handoff bundle preparation.
    if free_python and macro_config:
        free_logs = Path(macro_config).expanduser().resolve().parent / "logs"
        free_logs.mkdir(parents=True, exist_ok=True)
        plists["macro_staging_handoff"] = _write_plist(
            output_dir / "local.ashare-data.free-source-staging.plist",
            {
                "Label": "local.ashare-data.free-source-staging",
                "ProgramArguments": [
                    str(Path(free_python).expanduser().absolute()),
                    "-m",
                    "ashare_data.cli.free_updates",
                    "run-scheduled",
                    "--config",
                    str(Path(macro_config).expanduser().resolve()),
                    "--execute",
                ],
                "StartCalendarInterval": {"Hour": 21, "Minute": 45},
                "RunAtLoad": False,
                "ProcessType": "Background",
                "StandardOutPath": str(free_logs / "free-source-staging.log"),
                "StandardErrorPath": str(free_logs / "free-source-staging.err.log"),
            },
        )

    if release_root:
        root = str(Path(release_root).expanduser().resolve())
        for key, label, hour, minute, command, only_weekdays in (
            (
                "reference_membership", "membership-snapshots", 18, 0,
                ["membership", "run", "--staging", str(updater_root / "membership"), "--due",
                 "--calendar-db", str(updater_root / "control.sqlite3")], True,
            ),
            (
                "scheduled_facts", "reference-facts", 22, 0,
                ["scheduled-facts", "run", "--updater-root", str(updater_root),
                 "--stage", str(updater_root / "scheduled-facts"), "--due"], False,
            ),
        ):
            launch_label = "local.ashare-data." + label
            time = {"Hour": hour, "Minute": minute}
            intervals = [{**time, "Weekday": n} for n in range(1, 6)] if only_weekdays else time
            plists[key] = _write_plist(
                output_dir / (launch_label + ".plist"),
                {
                    "Label": launch_label,
                    "ProgramArguments": [market_python, "-B", "-m", "ashare_data.cli",
                                         *command, "--release-root", root],
                    "StartCalendarInterval": intervals,
                    "StartInterval": 900,
                    "RunAtLoad": False,
                    "ProcessType": "Background",
                    "StandardOutPath": str(logs_dir / (label + ".log")),
                    "StandardErrorPath": str(logs_dir / (label + ".err.log")),
                },
            )

    if monitor_config:
        label = "local.ashare-data.collection-monitor"
        plists["collection_monitor"] = _write_plist(
            output_dir / (label + ".plist"),
            {
                "Label": label,
                "ProgramArguments": [
                    market_python, "-B", str(Path(__file__).with_name("monitor_collection.py").resolve()),
                    "--config", str(Path(monitor_config).expanduser().resolve()),
                    "--output", str(state_dir / "collection-status.json"), "--notify",
                ],
                "StartInterval": 300,
                "RunAtLoad": True,
                "ProcessType": "Background",
                "StandardOutPath": str(logs_dir / "collection-monitor.log"),
                "StandardErrorPath": str(logs_dir / "collection-monitor.err.log"),
            },
        )

    return plists


def setup_collection(
    *,
    updater_root,
    sdk_path,
    release_root,
    market_python,
    output_plist_dir,
    cmes_raw_root=None,
    retry_window_days=90,
    budget_gib=32.0,
    reserve_gib=50.0,
    free_python=None,
    registry_profile=None,
    dispatcher_script=None,
    macro_config=None,
    benchmark_securities=None,
    monitor_config=None,
    collection_state_dir=None,
    backfill_now=False,
    install_launch_agents=False,
):
    updater_root = Path(updater_root).expanduser().resolve()
    resolved_sdk = str(Path(sdk_path).expanduser().resolve())
    resolved_release = str(Path(release_root).expanduser().resolve())
    resolved_cmes_raw = str(Path(cmes_raw_root).expanduser().resolve()) if cmes_raw_root else None
    rebound_existing = (updater_root / "CONFIG.json").exists()

    if benchmark_securities is None:
        current = json.loads((updater_root / "CONFIG.json").read_bytes()) if rebound_existing else {}
        benchmark_securities = current.get("benchmark_securities", DEFAULT_BENCHMARKS)

    if rebound_existing:
        rebind_config(
            updater_root,
            {
                "sdk_path": resolved_sdk,
                "base_release": {"root": resolved_release, "mode": "current"},
                "cmes_raw_root": resolved_cmes_raw,
                "retry_window_days": int(retry_window_days),
                "benchmark_securities": list(dict.fromkeys(benchmark_securities)),
                "budget_bytes": int(budget_gib * 1024**3),
                "free_reserve_bytes": int(reserve_gib * 1024**3),
            },
        )
    else:
        init_args = [
            "init",
            "--root",
            str(updater_root),
            "--sdk-path",
            resolved_sdk,
            "--release-root",
            resolved_release,
            "--retry-window-days",
            str(retry_window_days),
            "--budget-gib",
            str(budget_gib),
            "--reserve-gib",
            str(reserve_gib),
            "--benchmarks",
            *benchmark_securities,
        ]
        if resolved_cmes_raw:
            init_args.extend(["--cmes-raw-root", resolved_cmes_raw])
        daily_update_cli(init_args)

    store = IncrementStore(updater_root)
    try:
        persisted = dict(store.config)
    finally:
        store.close()

    state_dir = Path(collection_state_dir).expanduser().resolve() if collection_state_dir else updater_root
    if monitor_config is None:
        monitor_config = state_dir / "monitor.json"
        if not monitor_config.exists():
            atomic_write(monitor_config, canonical(
                default_monitor_config(updater_root, resolved_release, persisted["benchmark_securities"], state_dir)
            ))
    plists = render_launch_agents(
        output_plist_dir,
        market_python=market_python,
        updater_root=updater_root,
        free_python=free_python,
        registry_profile=registry_profile,
        dispatcher_script=dispatcher_script,
        macro_config=macro_config,
        release_root=resolved_release,
        monitor_config=monitor_config,
        collection_state_dir=state_dir,
    )

    installed = []
    if install_launch_agents:
        agents_home = Path.home() / "Library" / "LaunchAgents"
        agents_home.mkdir(parents=True, exist_ok=True)
        uid = str(__import__("os").getuid())
        for plist_path in plists.values():
            src = Path(plist_path)
            dst = agents_home / src.name
            shutil.copyfile(src, dst)
            subprocess.run(["launchctl", "bootout", f"gui/{uid}", str(dst)], check=False)
            subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(dst)], check=True)
            installed.append(str(dst))

    backfill_exit = None
    if backfill_now:
        backfill_exit = daily_update_cli(
            ["run", "--root", str(updater_root), "--due", "--publish-if-mounted"]
        )

    persisted_base = persisted.get("base_release") or {}
    return {
        "prepared_at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(),
        "updater_root": str(updater_root),
        "rebound_existing_root": rebound_existing,
        "sdk_path": persisted.get("sdk_path"),
        "release_root": persisted_base.get("root"),
        "release_mode": persisted_base.get("mode"),
        "cmes_raw_root": persisted.get("cmes_raw_root"),
        "retry_window_days": persisted.get("retry_window_days"),
        "benchmark_securities": persisted.get("benchmark_securities"),
        "budget_bytes": persisted.get("budget_bytes"),
        "free_reserve_bytes": persisted.get("free_reserve_bytes"),
        "plists": plists,
        "collection_monitor_config": str(monitor_config),
        "collection_status_path": str(state_dir / "collection-status.json"),
        "installed_launch_agents": installed,
        "backfill_exit_code": backfill_exit,
    }


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--updater-root", required=True)
    p.add_argument("--sdk-path", required=True)
    p.add_argument("--release-root", required=True)
    p.add_argument("--market-python", required=True)
    p.add_argument("--output-plist-dir", required=True)
    p.add_argument("--cmes-raw-root")
    p.add_argument("--retry-window-days", type=int, default=90)
    p.add_argument("--budget-gib", type=float, default=32.0)
    p.add_argument("--reserve-gib", type=float, default=50.0)
    p.add_argument("--free-python")
    p.add_argument("--registry-profile")
    p.add_argument("--dispatcher-script")
    p.add_argument("--macro-config")
    p.add_argument("--monitor-config")
    p.add_argument("--collection-state-dir", help="Keep launchd logs and monitor reports on the system disk")
    p.add_argument("--benchmarks", nargs="*", choices=BENCHMARKS)
    p.add_argument("--backfill-now", action="store_true")
    p.add_argument("--install-launch-agents", action="store_true")
    args = p.parse_args(argv)
    result = setup_collection(
        updater_root=args.updater_root,
        sdk_path=args.sdk_path,
        release_root=args.release_root,
        market_python=args.market_python,
        output_plist_dir=args.output_plist_dir,
        cmes_raw_root=args.cmes_raw_root,
        retry_window_days=args.retry_window_days,
        budget_gib=args.budget_gib,
        reserve_gib=args.reserve_gib,
        free_python=args.free_python,
        registry_profile=args.registry_profile,
        dispatcher_script=args.dispatcher_script,
        macro_config=args.macro_config,
        monitor_config=args.monitor_config,
        collection_state_dir=args.collection_state_dir,
        benchmark_securities=args.benchmarks,
        backfill_now=args.backfill_now,
        install_launch_agents=args.install_launch_agents,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
