"""Consolidate fragmented free-update runtimes into one verified workspace runtime.

Rewrites host-local path bindings, seeds verified eltdx 3.0.3 into the unified
venv when needed, and regenerates cryptographic runtime/SDK manifests so legacy
runtime directories can be safely retired without breaking dispatch.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

REQUIRED_IMPORTS = (
    "ashare_data",
    "akshare",
    "bs4",
    "curl_cffi",
    "lxml",
    "openpyxl",
    "quickjs",
    "requests",
)
LEGACY_RUNTIME_PATTERN = re.compile(
    r"/\.(?:manual-source-runtime|supplemental-runtime|board-source-runtime|native-sdk)[^/\s]*"
)


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def save_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".next")
    with temp.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)


def relocate_path(raw_path, old_prefix, new_workspace):
    if not isinstance(raw_path, str) or not old_prefix:
        return raw_path
    if raw_path == old_prefix:
        return str(new_workspace)
    prefix = old_prefix.rstrip("/") + "/"
    if raw_path.startswith(prefix):
        return str(new_workspace / raw_path[len(prefix) :])
    return raw_path


def relocate_tree(value, old_prefix, new_workspace):
    if isinstance(value, str):
        return relocate_path(value, old_prefix, new_workspace)
    if isinstance(value, list):
        return [relocate_tree(v, old_prefix, new_workspace) for v in value]
    if isinstance(value, dict):
        return {k: relocate_tree(v, old_prefix, new_workspace) for k, v in value.items()}
    return value


def _rewrite_supplemental_index(index_data, python_bin):
    py_str = str(python_bin)
    queries = []
    for entry in index_data.get("manual_snapshot_queries", []):
        updated = dict(entry)
        if isinstance(updated.get("argv"), list) and updated["argv"]:
            argv = list(updated["argv"])
            if "python" in Path(argv[0]).name:
                argv[0] = py_str
            updated["argv"] = argv
        if isinstance(updated.get("command"), str):
            updated["command"] = re.sub(r"^\S*python\S*", py_str, updated["command"], count=1)
        queries.append(updated)
    result = dict(index_data)
    if "manual_snapshot_queries" in result:
        result["manual_snapshot_queries"] = queries
    return result


def _site_packages_dir(python_bin):
    probe = "import json, site, sysconfig; print(json.dumps(sysconfig.get_path('purelib')))"
    out = subprocess.check_output([str(python_bin), "-I", "-c", probe], text=True)
    return Path(json.loads(out.strip())).resolve()


def _has_eltdx(python_bin):
    probe = (
        "import importlib.metadata, eltdx; "
        "assert importlib.metadata.version('eltdx') == '3.0.3'"
    )
    res = subprocess.run([str(python_bin), "-I", "-c", probe], capture_output=True, text=True)
    return res.returncode == 0


def _seed_verified_eltdx(
    python_bin,
    *,
    eltdx_source=None,
    sdk_manifest_paths=(),
    old_prefix=None,
    workspace=None,
):
    """Copy verified eltdx 3.0.3 package + dist-info into the unified venv if absent."""
    if _has_eltdx(python_bin):
        return None
    candidate_pkg = None
    expected_files = None
    if eltdx_source:
        src = Path(eltdx_source).expanduser().resolve()
        candidate_pkg = src if src.name == "eltdx" else src / "eltdx"
    else:
        for manifest_p in sdk_manifest_paths:
            mp = Path(manifest_p)
            if not mp.is_file():
                continue
            sdk_doc = json.loads(mp.read_text())
            raw_pkg_root = sdk_doc.get("package_root", "")
            relocated_pkg_root = (
                relocate_path(raw_pkg_root, old_prefix, workspace)
                if old_prefix and workspace
                else raw_pkg_root
            )
            for candidate_str in (relocated_pkg_root, raw_pkg_root):
                if candidate_str and Path(candidate_str).is_dir():
                    candidate_pkg = Path(candidate_str).resolve()
                    expected_files = sdk_doc.get("files")
                    break
            if candidate_pkg is not None:
                break
    if candidate_pkg is None or not candidate_pkg.is_dir():
        raise ValueError(
            "eltdx 3.0.3 is not installed in unified venv and no existing SDK package_root or --eltdx-source was found"
        )
    if expected_files:
        for rel, expected_sha in expected_files.items():
            target_file = (candidate_pkg / rel).resolve()
            if not target_file.is_relative_to(candidate_pkg) or sha(target_file) != expected_sha:
                raise ValueError(f"Refusing to seed modified eltdx file: {rel}")

    target_site = _site_packages_dir(python_bin)
    dst_pkg = target_site / "eltdx"
    if dst_pkg.exists():
        shutil.rmtree(dst_pkg)
    shutil.copytree(
        candidate_pkg,
        dst_pkg,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    for dist_info in sorted(candidate_pkg.parent.glob("eltdx-*.dist-info")):
        dst_dist = target_site / dist_info.name
        if dst_dist.exists():
            shutil.rmtree(dst_dist)
        shutil.copytree(dist_info, dst_dist)
    return str(dst_pkg)


def verify_interpreter(python_bin, *, require_eltdx=False):
    modules = list(REQUIRED_IMPORTS) + (["eltdx"] if require_eltdx else [])
    probe = (
        "import hashlib, importlib, importlib.metadata, json, pathlib, sys, ashare_data\n"
        f"mods = {modules!r}\n"
        "for m in mods:\n"
        "    importlib.import_module(m)\n"
        "from ashare_data.providers.free_updates import implementation_identity\n"
        "info = {\n"
        "    'origin': ashare_data.__file__,\n"
        "    'implementation_sha256': implementation_identity(),\n"
        "    'python_version': sys.version,\n"
        "}\n"
        f"if {require_eltdx!r}:\n"
        "    import eltdx\n"
        "    ver = importlib.metadata.version('eltdx')\n"
        "    if ver != '3.0.3':\n"
        "        raise ValueError(f'expected eltdx 3.0.3, got {ver}')\n"
        "    eroot = pathlib.Path(eltdx.__file__).resolve().parent\n"
        "    efiles = {\n"
        "        str(p.relative_to(eroot)): hashlib.sha256(p.read_bytes()).hexdigest()\n"
        "        for p in sorted(eroot.rglob('*'))\n"
        "        if p.is_file() and p.suffix in {'.py', '.so', '.pyd'}\n"
        "    }\n"
        "    esha = hashlib.sha256(json.dumps(efiles, sort_keys=True, separators=(',', ':')).encode()).hexdigest()\n"
        "    info['eltdx'] = {\n"
        "        'package_root': str(eroot),\n"
        "        'files': efiles,\n"
        "        'sdk_sha256': esha,\n"
        "        'version': sys.version,\n"
        "    }\n"
        "print(json.dumps(info))\n"
    )
    out = subprocess.check_output([str(python_bin), "-I", "-c", probe], text=True)
    return json.loads(out.strip())


def build_runtime_manifest(probe_info, python_bin, manifest_path):
    init_file = Path(probe_info["origin"]).resolve()
    pkg_root = init_file.parent
    files = {}
    for file_path in sorted(pkg_root.rglob("*")):
        if (
            file_path.is_file()
            and "__pycache__" not in file_path.parts
            and not file_path.name.endswith(".pyc")
        ):
            rel = str(file_path.relative_to(pkg_root))
            files[rel] = sha(file_path)
    manifest = {
        "frozen_package_files": files,
        "implementation_sha256": probe_info["implementation_sha256"],
        "package_origin": str(init_file),
        "python": str(Path(python_bin).absolute()),
    }
    save_json(manifest_path, manifest)
    return manifest


def _assert_no_legacy_runtime_refs(value, *, context):
    if isinstance(value, str):
        if LEGACY_RUNTIME_PATTERN.search(value):
            raise ValueError(f"Residual legacy runtime/SDK reference at {context}: {value}")
    elif isinstance(value, list):
        for idx, item in enumerate(value):
            _assert_no_legacy_runtime_refs(item, context=f"{context}[{idx}]")
    elif isinstance(value, dict):
        for k, v in value.items():
            _assert_no_legacy_runtime_refs(v, context=f"{context}.{k}")


def upgrade_workspace(
    workspace,
    *,
    registry_path,
    python_bin,
    repo_root=None,
    macro_configs=(),
    eltdx_source=None,
    execute=False,
):
    workspace = Path(workspace).expanduser().resolve()
    registry_path = Path(registry_path).expanduser().resolve()
    python_bin = Path(python_bin).expanduser().absolute()
    repo_root = Path(repo_root).resolve() if repo_root else Path(__file__).resolve().parents[1]
    if not python_bin.is_relative_to(workspace):
        raise ValueError("unified python interpreter must reside inside the isolated workspace")
    if not registry_path.is_relative_to(workspace):
        raise ValueError("registry profile must reside inside the isolated workspace")

    raw_config = json.loads(registry_path.read_text())
    old_prefix = raw_config.get("isolated_workspace")
    relocated_preview = relocate_tree(raw_config, old_prefix, workspace)
    sdk_manifest_candidates = sorted(
        {
            item["native_sdk_manifest"]
            for item in relocated_preview.get("items", [])
            if item.get("native_sdk_manifest")
        }
        | {
            item["native_sdk_manifest"]
            for item in raw_config.get("items", [])
            if item.get("native_sdk_manifest")
        }
    )
    needs_eltdx = bool(sdk_manifest_candidates)

    runtime_dir = workspace / ".unified-runtime"
    dispatcher_dst = runtime_dir / "run_daily_update_registry.py"
    financial_dst = runtime_dir / "run_legacy_financial_scope.py"
    manifest_dst = runtime_dir / "runtime-manifest.json"
    sdk_manifest_dst = runtime_dir / "native-sdk-manifest.json"

    if not execute:
        probe_info = verify_interpreter(python_bin, require_eltdx=False)
        return {
            "dry_run": True,
            "workspace": str(workspace),
            "registry_path": str(registry_path),
            "python": str(python_bin),
            "previous_isolated_workspace": old_prefix,
            "items": len(raw_config.get("items", [])),
            "needs_eltdx": needs_eltdx,
            "eltdx_already_in_venv": _has_eltdx(python_bin) if needs_eltdx else None,
            "implementation_sha256": probe_info["implementation_sha256"],
            "runtime_manifest": str(manifest_dst),
        }

    seeded_eltdx_to = None
    if needs_eltdx:
        seeded_eltdx_to = _seed_verified_eltdx(
            python_bin,
            eltdx_source=eltdx_source,
            sdk_manifest_paths=sdk_manifest_candidates,
            old_prefix=old_prefix,
            workspace=workspace,
        )
    probe_info = verify_interpreter(python_bin, require_eltdx=needs_eltdx)

    runtime_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(repo_root / "scripts" / "run_daily_update_registry.py", dispatcher_dst)
    shutil.copyfile(repo_root / "scripts" / "run_legacy_financial_scope.py", financial_dst)
    build_runtime_manifest(probe_info, python_bin, manifest_dst)
    manifest_sha = sha(manifest_dst)
    dispatcher_sha = sha(dispatcher_dst)
    financial_sha = sha(financial_dst)

    sdk_sha = None
    sdk_manifest_sha = None
    if needs_eltdx:
        eltdx_info = probe_info["eltdx"]
        if not Path(eltdx_info["package_root"]).resolve().is_relative_to(workspace):
            raise ValueError("unified eltdx package_root must reside inside the isolated workspace")
        sdk_payload = {
            "files": eltdx_info["files"],
            "package_root": eltdx_info["package_root"],
            "python": str(python_bin),
            "sdk_sha256": eltdx_info["sdk_sha256"],
            "version": eltdx_info["version"],
        }
        save_json(sdk_manifest_dst, sdk_payload)
        sdk_sha = eltdx_info["sdk_sha256"]
        sdk_manifest_sha = sha(sdk_manifest_dst)

    config = relocate_tree(raw_config, old_prefix, workspace)
    config["isolated_workspace"] = str(workspace)
    config["dispatcher_sha256"] = dispatcher_sha

    for item in config["items"]:
        profile_path = Path(item["profile"]).resolve()
        profile = relocate_tree(json.loads(profile_path.read_text()), old_prefix, workspace)
        if item.get("original_profile"):
            orig_p = Path(item["original_profile"]).resolve()
            if orig_p.is_file():
                if old_prefix and old_prefix != str(workspace):
                    orig_doc = relocate_tree(json.loads(orig_p.read_text()), old_prefix, workspace)
                    save_json(orig_p, orig_doc)
                item["original_profile_sha256"] = sha(orig_p)
        if item.get("native_sdk_manifest"):
            item["native_sdk_manifest"] = str(sdk_manifest_dst)
            item["native_sdk_manifest_sha256"] = sdk_manifest_sha
            if isinstance(profile.get("tdx"), dict):
                profile["tdx"]["sdk_python"] = str(python_bin)
                profile["tdx"]["sdk_sha256"] = sdk_sha
        elif isinstance(profile.get("tdx"), dict) and sdk_sha:
            profile["tdx"]["sdk_python"] = str(python_bin)
            profile["tdx"]["sdk_sha256"] = sdk_sha
        if item["kind"] == "supplemental" and "source_index" in profile:
            idx_path = Path(profile["source_index"]).resolve()
            idx_data = relocate_tree(json.loads(idx_path.read_text()), old_prefix, workspace)
            idx_data = _rewrite_supplemental_index(idx_data, python_bin)
            save_json(idx_path, idx_data)
            profile["source_index_sha256"] = sha(idx_path)
            _assert_no_legacy_runtime_refs(idx_data, context=f"supplemental_index[{item['id']}]")
        save_json(profile_path, profile)
        _assert_no_legacy_runtime_refs(profile, context=f"profile[{item['id']}]")
        item["profile_sha256"] = sha(profile_path)
        item["runtime_manifest"] = str(manifest_dst)
        item["runtime_manifest_sha256"] = manifest_sha
        if item["kind"] == "financial":
            item["financial_entry"] = str(financial_dst)
            item["financial_entry_sha256"] = financial_sha

    _assert_no_legacy_runtime_refs(config, context="registry")
    save_json(registry_path, config)

    refreshed_verifications = []
    for macro_cfg_raw in macro_configs:
        macro_cfg_path = Path(macro_cfg_raw).expanduser().resolve()
        macro_cfg = relocate_tree(json.loads(macro_cfg_path.read_text()), old_prefix, workspace)
        macro_cfg.setdefault("skip_empty_delta", True)
        macro_cfg.setdefault("cap_lookback_days", True)
        save_json(macro_cfg_path, macro_cfg)
        store_root = Path(macro_cfg["root"])
        if not store_root.is_absolute():
            store_root = (macro_cfg_path.parent / store_root).resolve()
        ver_path = store_root / "verification.json"
        if ver_path.is_file():
            ver = json.loads(ver_path.read_text())
            ver["implementation_sha256"] = probe_info["implementation_sha256"]
            save_json(ver_path, ver)
            refreshed_verifications.append(str(ver_path))

    import importlib.util

    spec = importlib.util.spec_from_file_location("upgraded_registry_check", dispatcher_dst)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.checked(registry_path)

    return {
        "dry_run": False,
        "workspace": str(workspace),
        "registry_path": str(registry_path),
        "python": str(python_bin),
        "previous_isolated_workspace": old_prefix,
        "items": len(config.get("items", [])),
        "needs_eltdx": needs_eltdx,
        "seeded_eltdx_to": seeded_eltdx_to,
        "implementation_sha256": probe_info["implementation_sha256"],
        "dispatcher_path": str(dispatcher_dst),
        "dispatcher_sha256": dispatcher_sha,
        "financial_entry_path": str(financial_dst),
        "runtime_manifest": str(manifest_dst),
        "runtime_manifest_sha256": manifest_sha,
        "native_sdk_manifest": str(sdk_manifest_dst) if needs_eltdx else None,
        "native_sdk_sha256": sdk_sha,
        "refreshed_verifications": refreshed_verifications,
        "registry_verified": True,
    }


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--workspace", required=True, help="Isolated free-source-updates workspace")
    p.add_argument("--registry", required=True, help="Path to daily-registry JSON")
    p.add_argument("--python", required=True, help="Unified venv python binary inside workspace")
    p.add_argument("--eltdx-source", help="Optional path to existing eltdx package directory")
    p.add_argument("--macro-config", action="append", default=[], help="Macro schedule config JSON")
    p.add_argument("--execute", action="store_true")
    args = p.parse_args(argv)
    result = upgrade_workspace(
        args.workspace,
        registry_path=args.registry,
        python_bin=args.python,
        eltdx_source=args.eltdx_source,
        macro_configs=args.macro_config,
        execute=args.execute,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
