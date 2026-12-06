#!/usr/bin/env python3
"""Verification harness for tgcli: live probes, RPC profiler, diff oracle, shim."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[4]


def _forbidden_accounts() -> frozenset[str]:
    raw = os.environ.get("TGCLI_VERIFY_FORBIDDEN_ACCOUNTS", "")
    return frozenset(part.strip().casefold() for part in raw.split(",") if part.strip())


def _reject_forbidden(account: str | None) -> None:
    if account and account.strip().casefold() in _forbidden_accounts():
        raise SystemExit(
            f"BLOCKED: account {account!r} is listed in TGCLI_VERIFY_FORBIDDEN_ACCOUNTS"
        )


def _safe_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["TGCLI_READONLY"] = "1"
    env["TGCLI_NO_SEND"] = "1"
    if extra:
        env.update(extra)
    return env


def _run_bin(
    binary: str,
    argv: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout: float = 120.0,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    proc = subprocess.run(
        [binary, *argv],
        capture_output=True,
        text=True,
        env=env or _safe_env(),
        timeout=timeout,
    )
    wall_ms = round((time.perf_counter() - t0) * 1000, 1)
    parsed = None
    if "--json" in argv and proc.stdout.strip():
        try:
            parsed = json.loads(proc.stdout)
        except json.JSONDecodeError:
            parsed = None
    return {
        "binary": binary,
        "argv": argv,
        "exit_code": proc.returncode,
        "wall_ms": wall_ms,
        "stdout_len": len(proc.stdout),
        "stdout_preview": proc.stdout[:1200],
        "stderr": proc.stderr[:1200],
        "json": parsed,
    }


def _installed_tg_shim() -> str:
    installed = Path.home() / ".local/bin/tg"
    return (
        str(installed) if installed.exists() else (shutil.which("tg") or str(installed))
    )


def _installed_tg_py() -> str:
    installed = Path.home() / ".local/bin/tg-py"
    return (
        str(installed)
        if installed.exists()
        else (shutil.which("tg-py") or str(installed))
    )


def _installed_tg_serve() -> str:
    installed = Path.home() / ".local/bin/tg-serve"
    return (
        str(installed)
        if installed.exists()
        else (shutil.which("tg-serve") or str(installed))
    )


def cmd_doctor(args: argparse.Namespace) -> int:
    accounts = [a.strip() for a in args.accounts.split(",") if a.strip()]
    for a in accounts:
        _reject_forbidden(a)

    tg_bin = _installed_tg_shim()
    tg_py = _installed_tg_py()
    tg_serve = _installed_tg_serve()

    report: dict[str, Any] = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "repo_root": str(REPO_ROOT),
        "binaries": {
            "tg": {
                "path": tg_bin,
                "exists": Path(tg_bin).exists(),
                "is_symlink": Path(tg_bin).is_symlink(),
            },
            "tg_py": {"path": tg_py, "exists": Path(tg_py).exists()},
            "tg_serve": {"path": tg_serve, "exists": Path(tg_serve).exists()},
        },
        "versions": {
            "tg": _run_bin(tg_bin, ["--version"]),
            "tg_py": _run_bin(tg_py, ["--version"]) if Path(tg_py).exists() else None,
        },
        "status": _run_bin(tg_bin, ["--json", "status"]),
        "doctors": {},
    }
    for acc in accounts:
        argv = ["--account", acc, "--json", "doctor"]
        if args.connect:
            argv.append("--connect")
        report["doctors"][acc] = _run_bin(tg_bin, argv)

    ok = (
        report["binaries"]["tg"]["exists"]
        and report["versions"]["tg"]["exit_code"] == 0
        and report["status"]["exit_code"] == 0
        and all(d["exit_code"] == 0 for d in report["doctors"].values())
    )
    report["ok"] = ok

    out = json.dumps(report, indent=2, ensure_ascii=False)
    if args.evidence:
        Path(args.evidence).parent.mkdir(parents=True, exist_ok=True)
        Path(args.evidence).write_text(out)
    sys.stdout.write(out + "\n")
    return 0 if ok else 1


def _install_rpc_profiler():
    """Patch tgcli.session.Client and session_file_lock to capture RPC telemetry."""
    if str(REPO_ROOT / "src") not in sys.path:
        sys.path.insert(0, str(REPO_ROOT / "src"))

    from tgcli import session
    from tgcli.client import Client as BaseClient

    metrics: dict[str, Any] = {
        "rpcs": [],
        "rpc_counts": Counter(),
        "bytes_downloaded": 0,
        "lock_wait_ms": 0.0,
        "flood_waits": [],
    }

    class InstrumentedClient(BaseClient):
        async def _call(
            self, sender, request, ordered=False, flood_sleep_threshold=None
        ):
            req_name = type(request).__name__
            t0 = time.perf_counter()
            try:
                res = await super()._call(
                    sender,
                    request,
                    ordered=ordered,
                    flood_sleep_threshold=flood_sleep_threshold,
                )
            except Exception as exc:
                dt = round((time.perf_counter() - t0) * 1000, 1)
                metrics["rpc_counts"][req_name] += 1
                metrics["rpcs"].append(
                    {"req": req_name, "ms": dt, "err": type(exc).__name__}
                )
                if "Flood" in type(exc).__name__:
                    metrics["flood_waits"].append(
                        {"req": req_name, "seconds": getattr(exc, "seconds", None)}
                    )
                raise
            dt = round((time.perf_counter() - t0) * 1000, 1)
            nbytes = 0
            raw_bytes = getattr(res, "bytes", None)
            if isinstance(raw_bytes, (bytes, bytearray)):
                nbytes = len(raw_bytes)
                metrics["bytes_downloaded"] += nbytes
            metrics["rpc_counts"][req_name] += 1
            entry: dict[str, Any] = {"req": req_name, "ms": dt}
            if nbytes:
                entry["bytes"] = nbytes
            metrics["rpcs"].append(entry)
            return res

    orig_lock = session.session_file_lock

    @contextlib.contextmanager
    def timed_lock(*l_args, **l_kwargs):
        t0 = time.perf_counter()
        with orig_lock(*l_args, **l_kwargs) as handle:
            metrics["lock_wait_ms"] = round(
                metrics["lock_wait_ms"] + (time.perf_counter() - t0) * 1000, 1
            )
            yield handle

    session.Client = InstrumentedClient
    session.session_file_lock = timed_lock
    return metrics


def cmd_probe(args: argparse.Namespace) -> int:
    _reject_forbidden(args.account)
    argv = list(args.tg_args)
    if argv and argv[0] == "--":
        argv = argv[1:]
    if args.account and "--account" not in argv:
        argv = ["--account", args.account, *argv]

    if not args.profile_rpc:
        binary = args.binary or _installed_tg_shim()
        res = _run_bin(binary, argv, timeout=args.timeout)
        out = json.dumps(res, indent=2, ensure_ascii=False)
        if args.evidence:
            Path(args.evidence).parent.mkdir(parents=True, exist_ok=True)
            Path(args.evidence).write_text(out)
        sys.stdout.write(out + "\n")
        return 0 if res["exit_code"] == 0 else res["exit_code"]

    os.environ["TGCLI_READONLY"] = "1"
    os.environ["TGCLI_NO_SEND"] = "1"
    os.environ["TGCLI_KEEP"] = "0"
    metrics = _install_rpc_profiler()
    from tgcli.cli import main as tg_main

    buf_out = io.StringIO()
    buf_err = io.StringIO()
    t0 = time.perf_counter()
    with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
        try:
            rc = tg_main(argv)
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 1
    wall_ms = round((time.perf_counter() - t0) * 1000, 1)
    stdout_s = buf_out.getvalue()
    stderr_s = buf_err.getvalue()
    parsed = None
    if "--json" in argv and stdout_s.strip():
        try:
            parsed = json.loads(stdout_s)
        except json.JSONDecodeError:
            parsed = None
    res = {
        "mode": "in-process-rpc-profile",
        "argv": argv,
        "exit_code": rc,
        "wall_ms": wall_ms,
        "lock_wait_ms": metrics["lock_wait_ms"],
        "rpc_count": len(metrics["rpcs"]),
        "rpc_counts": dict(metrics["rpc_counts"]),
        "bytes_downloaded": metrics["bytes_downloaded"],
        "flood_waits": metrics["flood_waits"],
        "rpcs": metrics["rpcs"],
        "stdout_len": len(stdout_s),
        "stdout_preview": stdout_s[:1200],
        "stderr": stderr_s[:1200],
        "json": parsed,
    }
    out = json.dumps(res, indent=2, ensure_ascii=False)
    if args.evidence:
        Path(args.evidence).parent.mkdir(parents=True, exist_ok=True)
        Path(args.evidence).write_text(out)
    sys.stdout.write(out + "\n")
    return 0 if rc == 0 else rc


def cmd_shim_parity(args: argparse.Namespace) -> int:
    _reject_forbidden(args.account)
    tg_shim = _installed_tg_shim()
    tg_py = _installed_tg_py()
    argv = list(args.tg_args)
    if argv and argv[0] == "--":
        argv = argv[1:]
    if args.account and "--account" not in argv:
        argv = ["--account", args.account, *argv]

    runs_shim = [_run_bin(tg_shim, argv) for _ in range(args.samples)]
    runs_py = [_run_bin(tg_py, argv) for _ in range(args.samples)]
    runs_direct = (
        [_run_bin(tg_py, argv, env=_safe_env({"TGCLI_KEEP": "0"})) for _ in range(1)]
        if args.include_direct
        else []
    )

    shim_json = runs_shim[0]["json"]
    py_json = runs_py[0]["json"]
    parity_ok = runs_shim[0]["exit_code"] == runs_py[0]["exit_code"] and (
        shim_json == py_json
        if shim_json is not None and py_json is not None
        else runs_shim[0]["stdout_preview"] == runs_py[0]["stdout_preview"]
    )
    report = {
        "argv": argv,
        "parity_ok": parity_ok,
        "shim_exit": runs_shim[0]["exit_code"],
        "py_exit": runs_py[0]["exit_code"],
        "shim_ms": [r["wall_ms"] for r in runs_shim],
        "py_kept_ms": [r["wall_ms"] for r in runs_py],
        "py_direct_ms": [r["wall_ms"] for r in runs_direct],
        "shim_stderr": runs_shim[0]["stderr"],
        "py_stderr": runs_py[0]["stderr"],
    }
    out = json.dumps(report, indent=2, ensure_ascii=False)
    if args.evidence:
        Path(args.evidence).parent.mkdir(parents=True, exist_ok=True)
        Path(args.evidence).write_text(out)
    sys.stdout.write(out + "\n")
    return 0 if parity_ok else 1


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


async def _run_diff_oracle(
    account_alias: str, chat: str, limit: int, download_photo: bool, scratch_dir: Path
) -> dict[str, Any]:
    os.environ["TGCLI_READONLY"] = "1"
    os.environ["TGCLI_NO_SEND"] = "1"
    os.environ["TGCLI_KEEP"] = "0"
    metrics = _install_rpc_profiler()

    from telethon.tl import types as tl_types

    from tgcli import chatref, dispatch, registry, session
    from tgcli.cli import _apply_global_defaults
    from tgcli.config import load_config, resolve_account
    from tgcli.parser import build_parser

    cfg = load_config()
    acc = resolve_account(cfg, account_alias)
    parser = build_parser()

    results: dict[str, Any] = {
        "account": account_alias,
        "chat": chat,
        "checks": {},
        "mismatches": [],
    }

    async def run_cli(argv: list[str]) -> dict[str, Any]:
        before_rpc = len(metrics["rpcs"])
        before_bytes = metrics["bytes_downloaded"]
        t0 = time.perf_counter()
        rc = 0
        err_msg = ""
        parsed = None
        try:
            ns = parser.parse_args(["--account", account_alias, "--json", *argv])
            _apply_global_defaults(ns)
            spec = registry.lookup(ns)
            if spec.prepare is not None:
                spec.prepare(parser, ns)
            parsed = await dispatch.run_network(ns, acc)
        except BaseException as exc:
            rc = (
                getattr(exc, "exit_code", 1)
                if not isinstance(exc, SystemExit)
                else (exc.code if isinstance(exc.code, int) else 1)
            )
            err_msg = f"{type(exc).__name__}: {exc}"
        dt = round((time.perf_counter() - t0) * 1000, 1)
        rpcs = metrics["rpcs"][before_rpc:]
        return {
            "argv": argv,
            "exit_code": rc,
            "wall_ms": dt,
            "rpc_count": len(rpcs),
            "rpc_counts": dict(Counter(r["req"] for r in rpcs)),
            "bytes_downloaded": metrics["bytes_downloaded"] - before_bytes,
            "stderr": err_msg[:800],
            "json": parsed,
        }

    async with session.hold(acc) as tg:
        cli_read = await run_cli(["read", chat, "--limit", str(limit), "--live"])
        entity = await chatref.resolve(tg, chat)
        raw_msgs = await tg.get_messages(entity, limit=limit)
        cli_ids = [m["id"] for m in (cli_read["json"] or {}).get("messages", [])]
        raw_ids = [m.id for m in raw_msgs]
        if cli_ids != raw_ids:
            results["mismatches"].append(
                {"check": "read_ids", "cli": cli_ids, "raw": raw_ids}
            )
        cli_by_id = {m["id"]: m for m in (cli_read["json"] or {}).get("messages", [])}
        text_diffs = []
        for rm in raw_msgs:
            cm = cli_by_id.get(rm.id)
            if not cm:
                continue
            raw_text = rm.text or rm.message or ""
            if cm.get("text", "") != raw_text:
                text_diffs.append(
                    {
                        "id": rm.id,
                        "cli_len": len(cm.get("text", "")),
                        "raw_len": len(raw_text),
                    }
                )
        if text_diffs:
            results["mismatches"].append(
                {"check": "read_text", "diffs": text_diffs[:5]}
            )
        results["checks"]["read"] = {
            "exit_code": cli_read["exit_code"],
            "wall_ms": cli_read["wall_ms"],
            "rpc_count": cli_read["rpc_count"],
            "rpc_counts": cli_read["rpc_counts"],
            "count": len(cli_ids),
            "ids_match": cli_ids == raw_ids,
            "text_diffs": len(text_diffs),
        }

        cli_info = await run_cli(["info", chat])
        raw_id = getattr(entity, "id", None)
        cli_id = (cli_info["json"] or {}).get("id")
        if (
            cli_id is not None
            and raw_id is not None
            and abs(cli_id) % 10**12 != abs(raw_id) % 10**12
            and cli_id != raw_id
        ):
            from telethon import utils as tl_utils

            marked = tl_utils.get_peer_id(entity)
            if cli_id != marked and cli_id != raw_id:
                results["mismatches"].append(
                    {"check": "info_id", "cli": cli_id, "raw": raw_id, "marked": marked}
                )
        results["checks"]["info"] = {
            "exit_code": cli_info["exit_code"],
            "wall_ms": cli_info["wall_ms"],
            "rpc_count": cli_info["rpc_count"],
            "rpc_counts": cli_info["rpc_counts"],
            "id": cli_id,
        }

        if download_photo:
            photo_msg = next(
                (
                    m
                    for m in raw_msgs
                    if isinstance(getattr(m, "media", None), tl_types.MessageMediaPhoto)
                ),
                None,
            )
            if photo_msg is not None:
                cli_dir = scratch_dir / "cli_media"
                raw_dir = scratch_dir / "raw_media"
                cli_dir.mkdir(parents=True, exist_ok=True)
                raw_dir.mkdir(parents=True, exist_ok=True)
                cli_target = cli_dir / f"photo_{photo_msg.id}.jpg"
                cli_dl = await run_cli(
                    [
                        "media",
                        "download",
                        chat,
                        str(photo_msg.id),
                        "--output",
                        str(cli_target),
                    ]
                )
                raw_path = Path(await tg.download_media(photo_msg, file=str(raw_dir)))
                cli_path_str = (cli_dl["json"] or {}).get("path")
                cli_path = Path(cli_path_str) if cli_path_str else None
                size_match = bool(
                    cli_path
                    and cli_path.exists()
                    and cli_path.stat().st_size == raw_path.stat().st_size
                )
                sha_match = bool(
                    cli_path
                    and cli_path.exists()
                    and _sha256(cli_path) == _sha256(raw_path)
                )
                if not sha_match:
                    results["mismatches"].append(
                        {
                            "check": "photo_download_sha256",
                            "msg_id": photo_msg.id,
                            "cli_size": cli_path.stat().st_size
                            if cli_path and cli_path.exists()
                            else None,
                            "raw_size": raw_path.stat().st_size,
                        }
                    )
                results["checks"]["photo_download"] = {
                    "msg_id": photo_msg.id,
                    "exit_code": cli_dl["exit_code"],
                    "wall_ms": cli_dl["wall_ms"],
                    "rpc_count": cli_dl["rpc_count"],
                    "rpc_counts": cli_dl["rpc_counts"],
                    "bytes_downloaded": cli_dl["bytes_downloaded"],
                    "cli_file_bytes": cli_path.stat().st_size
                    if cli_path and cli_path.exists()
                    else None,
                    "raw_file_bytes": raw_path.stat().st_size,
                    "size_match": size_match,
                    "sha256_match": sha_match,
                }
            else:
                results["checks"]["photo_download"] = {
                    "skipped": "no photo message in sampled window"
                }

    results["lock_wait_ms"] = metrics["lock_wait_ms"]
    results["ok"] = len(results["mismatches"]) == 0 and all(
        c.get("exit_code", 0) == 0
        for c in results["checks"].values()
        if isinstance(c, dict)
    )
    return results


def cmd_diff_oracle(args: argparse.Namespace) -> int:
    _reject_forbidden(args.account)
    scratch = (
        Path(args.scratch_dir)
        if args.scratch_dir
        else Path(tempfile.mkdtemp(prefix="tgcli-verify-"))
    )
    scratch.mkdir(parents=True, exist_ok=True)
    res = asyncio.run(
        _run_diff_oracle(
            args.account, args.chat, args.limit, args.download_photo, scratch
        )
    )
    res["scratch_dir"] = str(scratch)
    out = json.dumps(res, indent=2, ensure_ascii=False)
    if args.evidence:
        Path(args.evidence).parent.mkdir(parents=True, exist_ok=True)
        Path(args.evidence).write_text(out)
    sys.stdout.write(out + "\n")
    return 0 if res["ok"] else 1


def cmd_cleanup(args: argparse.Namespace) -> int:
    removed = []
    for raw in args.paths:
        p = Path(raw).resolve()
        if not str(p).startswith(("/tmp/", "/private/tmp/", "/var/folders/")):
            raise SystemExit(
                f"REFUSED: cleanup only removes temp/scratch paths, got {p}"
            )
        if p.exists():
            if p.is_dir():
                shutil.rmtree(p)
            else:
                p.unlink()
            removed.append(str(p))
    sys.stdout.write(json.dumps({"cleaned": removed}, indent=2) + "\n")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(prog="verify_tgcli.py")
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser(
        "doctor", help="Read-only health check for tg, tg-py, tg-serve, and sessions"
    )
    d.add_argument("--accounts", default="main")
    d.add_argument("--connect", action="store_true")
    d.add_argument("--evidence")
    d.set_defaults(func=cmd_doctor)

    pr = sub.add_parser(
        "probe",
        help="Run a single read-only tg command (optionally with RPC/byte profiling)",
    )
    pr.add_argument("--account", default=None)
    pr.add_argument("--binary", default=None)
    pr.add_argument("--profile-rpc", action="store_true")
    pr.add_argument("--timeout", type=float, default=120.0)
    pr.add_argument("--evidence")
    pr.add_argument("tg_args", nargs=argparse.REMAINDER)
    pr.set_defaults(func=cmd_probe)

    sp = sub.add_parser(
        "shim-parity",
        help="Compare native C shim (tg) vs Python (tg-py) output and latency",
    )
    sp.add_argument("--account", default="main")
    sp.add_argument("--samples", type=int, default=3)
    sp.add_argument("--include-direct", action="store_true")
    sp.add_argument("--evidence")
    sp.add_argument("tg_args", nargs=argparse.REMAINDER)
    sp.set_defaults(func=cmd_shim_parity)

    do = sub.add_parser(
        "diff-oracle",
        help="Differential oracle comparing tgcli output/media against raw Telethon",
    )
    do.add_argument("--account", default="main")
    do.add_argument("--chat", default="me")
    do.add_argument("--limit", type=int, default=10)
    do.add_argument("--download-photo", action="store_true")
    do.add_argument("--scratch-dir", default=None)
    do.add_argument("--evidence")
    do.set_defaults(func=cmd_diff_oracle)

    cl = sub.add_parser(
        "cleanup", help="Remove temporary scratch directories without touching evidence"
    )
    cl.add_argument("paths", nargs="+")
    cl.set_defaults(func=cmd_cleanup)

    args = p.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
