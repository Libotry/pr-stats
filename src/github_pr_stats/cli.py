"""CLI entry points. Secret values are never accepted as command-line arguments."""
from __future__ import annotations

import argparse
from contextlib import nullcontext
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import sys
import tempfile
import uuid

from . import __version__
from .config import CONFIG_TEMPLATE, load_config
from .errors import StatsError


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="github-pr-stats", description="GitHub merged PR / weighted additions statistics")
    root.add_argument("--version", action="version", version=__version__)
    commands = root.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Collect merged PR statistics (default command)")
    run.add_argument("--config", help="TOML config file; CLI overrides its values")
    for flag, dest in (("account", "accounts"), ("org", "orgs"), ("only-repo", "repos"),
                       ("base", "base_branches"), ("exclude-repo", "exclude_repo_patterns")):
        run.add_argument(f"--{flag}", dest=dest, action="append", default=None)
    for flag in ("start", "end", "timezone", "output", "cache-dir"):
        run.add_argument(f"--{flag}", dest=flag.replace("-", "_"), default=None)
    for flag in ("all-accounts", "all-time", "no-cache", "refresh", "anonymous", "overwrite", "allow-partial",
                 "same-author-only"):
        run.add_argument(f"--{flag}", dest=flag.replace("-", "_"), action="store_true", default=None)
    run.add_argument("--no-dedup", dest="dedup", action="store_false", default=None)
    run.add_argument("--dedup-threshold", dest="threshold", default=None)
    run.add_argument("--file-overlap", default=None)
    for flag in ("workers", "max-wait-seconds", "min-lines"):
        run.add_argument(f"--{flag}", dest=flag.replace("-", "_"), type=int, default=None)
    run.add_argument("--rate", type=float, default=None)
    init = commands.add_parser("init-config", help="Write a safe TOML template without secrets")
    init.add_argument("--output", default="github-pr-stats.toml")
    doctor = commands.add_parser("doctor", help="Run smoke checks, optionally check GitHub access")
    doctor.add_argument("--offline", action="store_true")
    doctor.add_argument("--anonymous", action="store_true")
    doctor.add_argument("--only-repo", action="append", default=[])
    export = commands.add_parser("export", help="Regenerate reports from a saved v1 JSON result, without network")
    export.add_argument("--input", required=True)
    export.add_argument("--output", required=True)
    export.add_argument("--overwrite", action="store_true")
    export.add_argument("--allow-partial", action="store_true")
    return root


def event(level: str, name: str, **fields) -> None:
    # Only callers' controlled numeric/enum fields are logged, never remote text/paths.
    now = datetime.now(timezone.utc).isoformat()
    payload = {"timestamp": now, "level": level, "event": name, **fields}
    print(json.dumps(payload, ensure_ascii=True), file=sys.stderr, flush=True)


def run(args) -> int:
    from .cache import ResponseCache
    from .collect import RunOrchestrator
    from .github import GitHubClient
    from .report import write_report
    from .security import StorageGuard, resolve_token
    from .transport import Transport

    config = load_config(args)
    output = Path(config.output).absolute()
    StorageGuard.require(output.parent, private=False)
    if output.exists() and not config.overwrite:
        raise StatsError("OUTPUT_EXISTS", "Output exists; choose a new path or explicitly --overwrite", 5)
    token = resolve_token(config.anonymous)
    cache = None if config.no_cache else ResponseCache(Path(config.cache_dir), token or "anonymous")
    trace_id = uuid.uuid4().hex

    def progress(stage: str, **fields):
        event("INFO", "stage", stage=stage, trace_id=trace_id, **fields)

    with cache if cache is not None else nullcontext():
        transport = Transport(token, rate=config.rate, max_wait_seconds=config.max_wait_seconds,
                              cache=cache, refresh=config.refresh)
        result = RunOrchestrator(GitHubClient(transport), progress).run(config)
        result["trace_id"] = trace_id
        artifacts = write_report(result, output, overwrite=config.overwrite, allow_partial=config.allow_partial)
    stats = result["pr_stats"]
    weighted = sum((Decimal(r["weighted_additions"]) for r in stats if r["weighted_additions"] is not None), Decimal(0))
    print(json.dumps({"complete": result["complete"], "matched_pr_count": len(stats),
                      "weighted_complete_pr_count": sum(r["weighted_additions"] is not None for r in stats),
                      "weighted_additions_subtotal": str(weighted), "similar_pairs": len(result["pairs"]),
                      "similarity_deducted": False, "artifacts": artifacts}, ensure_ascii=True))
    return 0 if result["complete"] else 3


def doctor(args) -> int:
    from .policy import aggregate
    from .similarity import added_lines
    from .report import write_report, _temporary_directory
    from openpyxl import load_workbook
    from zoneinfo import ZoneInfo

    ZoneInfo("Asia/Shanghai")
    files = [{"filename": "src/a.py", "additions": 100, "deletions": 10},
             {"filename": "skill/task.py", "additions": 40, "deletions": 2},
             {"filename": "docs/a.md", "additions": 50, "deletions": 3},
             {"filename": "skill/note.md", "additions": 10, "deletions": 0},
             {"filename": "cfg/a.yaml", "additions": 70, "deletions": 1},
             {"filename": "skill/config.json", "additions": 30, "deletions": 0}]
    totals = aggregate(files)
    if totals["additions"] != 300 or totals["deletions"] != 16 or Decimal(totals["weighted_additions"]) != 132:
        raise StatsError("SMOKE_FAILED", "Weight oracle mismatch", 5)
    if added_lines({"additions": 1, "deletions": 0, "patch": "@@ -0,0 +1 @@\n+++content"}) != {"++content"}:
        raise StatsError("SMOKE_FAILED", "Patch smoke mismatch", 5)
    with _temporary_directory(Path(tempfile.gettempdir()).resolve()) as directory:
        result = {"schema_version": 1, "run_id": "doctor", "complete": True, "private": False,
                  "policy_version": "baihe-v1", "created_at": datetime.now(timezone.utc).isoformat(),
                  "spec": {}, "repositories": [], "pr_stats": [], "pairs": [], "issues": [], "metrics": {}}
        artifacts = write_report(result, Path(directory) / "smoke.xlsx")
        book = load_workbook(artifacts["xlsx"], read_only=True)
        if "全部PR详情" not in book.sheetnames:
            book.close()
            raise StatsError("SMOKE_FAILED", "Excel smoke mismatch", 5)
        book.close()
    checks = {"python": __version__, "timezone": "PASS", "weights": "132.00", "patch": "PASS", "excel": "PASS"}
    if not args.offline:
        from .github import GitHubClient
        from .security import resolve_token
        from .transport import Transport
        transport = Transport(resolve_token(args.anonymous))
        data, _ = transport.get("/rate_limit")
        checks["github"] = "PASS"
        checks["rate_limit"] = data.get("rate", {})
        for name in args.only_repo:
            GitHubClient(transport).repository(name)
        checks["repositories_checked"] = len(args.only_repo)
    print(json.dumps({"doctor": "PASS", "checks": checks}, ensure_ascii=True))
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] not in ("run", "doctor", "export", "init-config", "--help", "-h", "--version"):
        argv.insert(0, "run")
    args = parser().parse_args(argv)
    try:
        if args.command == "run":
            return run(args)
        if args.command == "doctor":
            return doctor(args)
        if args.command == "init-config":
            try:
                with Path(args.output).open("x", encoding="utf-8", newline="\n") as stream:
                    stream.write(CONFIG_TEMPLATE)
            except FileExistsError:
                raise StatsError("OUTPUT_EXISTS", "Config already exists; not overwritten", 5) from None
            print("Configuration template created; set your account and scope before running.")
            return 0
        if args.command == "export":
            from .report import load_result, write_report
            result = load_result(args.input)
            artifacts = write_report(result, args.output, overwrite=args.overwrite, allow_partial=args.allow_partial)
            print(json.dumps({"artifacts": artifacts}, ensure_ascii=True))
            return 0 if result.get("complete") else 3
    except StatsError as exc:
        event("ERROR", "failure", error_code=exc.code, message=str(exc))
        return exc.exit_code
    except KeyboardInterrupt:
        event("WARN", "cancelled", error_code="CANCELLED")
        return 130
    except (OSError, ImportError):
        event("ERROR", "failure", error_code="OUTPUT_IO_OR_DEPENDENCY", message="Check paths, permissions and installed dependencies")
        return 5
    except Exception:
        event("ERROR", "failure", error_code="INTERNAL_ERROR", message="Unexpected error; run doctor and report a sanitized reproduction")
        return 5
    return 2
