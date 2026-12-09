"""Version-one offline validation and safe, streaming report publication.

The manifest is the commit marker: consumers must verify its SHA-256 hashes
before treating a set of independently atomic artifacts as committed.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import uuid
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from itertools import groupby
from zipfile import ZipFile

from .errors import StatsError

MAX_DATA_ROWS = 1_048_575
MAX_CELL_CHARS = 32_767
_XML_BAD = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_URL = re.compile(r"https://github\.com/[A-Za-z0-9][A-Za-z0-9-]{0,38}/(?!(?:\.|\.\.)/)[A-Za-z0-9_.-]+/pull/[1-9][0-9]*\Z")
_CATEGORIES = ("code", "skill", "markdown", "config")
DETAIL_HEADERS = ["仓库", "pr编号", "pr链接", "pr标题", "目标分支", "加权后行数", "mr合入时间", "pr创建者",
                  "原始代码行数", "原始skill行数", "原始md行数", "原始配置行数", "文件改动量", "新增行数", "删除行数",
                  "重复标记", "相似PR", "作者ID", "PR合入时间UTC", "数据状态", "失败原因", "相似检测状态", "patch状态"]
SUMMARY_HEADERS = ["仓库", "pr数", "行数完整PR数", "W已完成部分小计", "未知W数量", "新增行数", "删除行数",
                   "原始代码行数", "原始skill行数", "原始md行数", "原始配置行数", "汇总口径"]


def _invalid(message: str) -> None:
    raise StatsError("RESULT_INVALID", message, 2)


def _json_shape(value, depth=0):
    if depth > 64:
        _invalid("结果JSON嵌套超过64层")
    if value is None or type(value) in (str, bool, int):
        return
    if type(value) is float:
        if not math.isfinite(value):
            _invalid("结果JSON不允许非有限浮点数")
        return
    if isinstance(value, list):
        for item in value:
            _json_shape(item, depth + 1)
    elif isinstance(value, dict) and all(isinstance(k, str) for k in value):
        for item in value.values():
            _json_shape(item, depth + 1)
    else:
        _invalid("结果必须为JSON兼容类型")


def _integer(value, label, nullable=False):
    if value is None and nullable:
        return
    if type(value) is not int or value < 0:
        _invalid(f"{label}必须为非负整数")


def _decimal(value, label):
    if not isinstance(value, str) or len(value) > 128:
        _invalid(f"{label}必须为有限非负Decimal字符串")
    try:
        number = Decimal(value)
    except InvalidOperation:
        _invalid(f"{label}不是Decimal")
    if not number.is_finite() or number < 0 or abs(number.adjusted()) > 100:
        _invalid(f"{label}超出有限非负Decimal范围")
    return number


def _validate(result: dict) -> dict:
    if not isinstance(result, dict):
        _invalid("结果根节点必须为对象")
    if type(result.get("schema_version")) is not int or result["schema_version"] != 1:
        raise StatsError("SCHEMA_UNSUPPORTED", "仅支持结果schema_version=1", 2)
    _json_shape(result)
    data = copy.deepcopy(result)
    if "pr_stats" not in data or not isinstance(data["pr_stats"], list):
        _invalid("pr_stats必须为数组")
    for field in ("repositories", "pairs", "file_changes", "issues", "traces"):
        data.setdefault(field, [])
        if not isinstance(data[field], list) or any(not isinstance(x, dict) for x in data[field]):
            _invalid(f"{field}必须为对象数组")
    for field in ("spec", "metrics"):
        data.setdefault(field, {})
        if not isinstance(data[field], dict):
            _invalid(f"{field}必须为对象")
    data.setdefault("complete", False)
    data.setdefault("private", any(r.get("private", True) for r in data["repositories"]) or bool(data["pr_stats"] and not data["repositories"]))
    for field in ("complete", "private"):
        if type(data[field]) is not bool:
            _invalid(f"{field}必须为布尔值")
    # An explicit false flag cannot downgrade known private repository evidence.
    data["private"] = data["private"] or any(r.get("private", True) for r in data["repositories"])
    for field, default in (("run_id", "unknown"), ("policy_version", "baihe-v1"), ("created_at", "unknown")):
        data.setdefault(field, default)
        if not isinstance(data[field], str):
            _invalid(f"{field}必须为字符串")
    for repo in data["repositories"]:
        _integer(repo.get("id"), "repository.id")
        if not isinstance(repo.get("full_name"), str):
            _invalid("repository.full_name必须为字符串")
        if "private" in repo and type(repo["private"]) is not bool:
            _invalid("repository.private必须为布尔值")
    for pr in data["pr_stats"]:
        if not isinstance(pr, dict):
            _invalid("pr_stats必须为对象数组")
        _integer(pr.get("repo_id"), "pr.repo_id")
        _integer(pr.get("number"), "pr.number")
        if pr["number"] == 0:
            _invalid("pr.number必须大于0")
        for field in ("repo", "title", "url", "base_ref", "merged_at", "author_login"):
            if field in pr and pr[field] is not None and not isinstance(pr[field], str):
                _invalid(f"pr.{field}必须为字符串或null")
        for field in ("additions", "deletions", "file_count", "author_id"):
            _integer(pr.get(field), f"pr.{field}", nullable=True)
        if pr.get("weighted_additions") is not None:
            _decimal(pr["weighted_additions"], "pr.weighted_additions")
        breakdown = pr.get("breakdown")
        if breakdown is not None:
            if not isinstance(breakdown, dict):
                _invalid("pr.breakdown必须为对象或null")
            for category, count in breakdown.items():
                _integer(count, f"pr.breakdown.{category}")
        for field in ("files_status", "patch_status", "similarity_status"):
            pr.setdefault(field, "unknown")
            if not isinstance(pr[field], str):
                _invalid(f"pr.{field}必须为字符串")
        pr.setdefault("reason_codes", [])
        if not isinstance(pr["reason_codes"], list) or any(not isinstance(x, str) for x in pr["reason_codes"]):
            _invalid("pr.reason_codes必须为字符串数组")
    for pair in data["pairs"]:
        for field in ("repo_id", "pr_a", "pr_b", "common_lines"):
            _integer(pair.get(field), f"pair.{field}")
        if not 0 < pair["pr_a"] < pair["pr_b"]:
            _invalid("pair要求0 < pr_a < pr_b")
        for field in ("line_score", "file_score"):
            if _decimal(pair.get(field), f"pair.{field}") > 1:
                _invalid("相似分数必须在0至1之间")
    for issue in data["issues"]:
        for field in ("code", "message", "stage"):
            issue.setdefault(field, "unknown")
            if not isinstance(issue[field], str):
                _invalid(f"issue.{field}必须为字符串")
    # Every referenced repository needs explicit public visibility evidence.
    # A top-level private=false or a different public repository cannot vouch
    # for undeclared PR/file/pair content in older or user-supplied v1 results.
    public_names = {r["id"]: r["full_name"].casefold() for r in data["repositories"] if r.get("private") is False}
    for reference in [*data["pr_stats"], *data["file_changes"], *data["pairs"]]:
        repo_id = reference.get("repo_id")
        if repo_id not in public_names:
            data["private"] = True
        elif reference.get("repo") and reference["repo"].casefold() != public_names[repo_id]:
            data["private"] = True
    # Patch bodies are never persistent report data, including older v1 inputs.
    for change in data["file_changes"]:
        change.pop("patch", None)
    return data


def load_result(path: Path | str) -> dict:
    """Read a schema-v1 result for offline export, with compatible defaults."""
    try:
        with Path(path).open("r", encoding="utf-8") as stream:
            result = json.load(stream)
    except (OSError, ValueError, RecursionError) as exc:
        raise StatsError("RESULT_INVALID", "无法读取有效的结果JSON", 2) from exc
    return _validate(result)


def _sheet_title(name: str, used: set[str]) -> str:
    base = _XML_BAD.sub("_", re.sub(r"[:\\/?*\[\]]", "_", name))[:31].strip("'") or "Sheet"
    title, index = base, 2
    while title.casefold() in used:
        suffix = f"_{index}"
        title = base[:31 - len(suffix)] + suffix
        index += 1
    used.add(title.casefold())
    return title


def _rounded(value: Decimal):
    with localcontext() as ctx:
        ctx.prec = 256
        return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _unique_prs(data):
    # Stable ordering also makes duplicate inputs independent of worker ordering.
    records = sorted(data["pr_stats"], key=lambda p: (p["repo_id"], p["number"], json.dumps(p, sort_keys=True, ensure_ascii=True)))
    return [next(rows) for _, rows in groupby(records, lambda p: (p["repo_id"], p["number"]))]


def _aggregate(prs):
    known = [p for p in prs if p.get("weighted_additions") is not None]
    with localcontext() as ctx:
        ctx.prec = 256
        total = sum((Decimal(p["weighted_additions"]) for p in known), Decimal(0))
    unknown = len(prs) - len(known)
    # An all-unknown group must never visually become a zero contribution.
    weight = _rounded(total) if known or not prs else None
    sums = [sum(p[field] for p in prs if p.get(field) is not None) if any(p.get(field) is not None for p in prs) else (0 if not prs else None)
            for field in ("additions", "deletions")]
    categories = [sum(p["breakdown"].get(c, 0) for p in known if p.get("breakdown") is not None)
                  if any(p.get("breakdown") is not None for p in known) or not prs else None for c in _CATEGORIES]
    return [len(prs), len(known), weight, unknown, *sums, *categories,
            "已完成部分小计；含未知量" if unknown else "已完成部分小计；不扣相似量"]


def _write_workbook(path: Path, data: dict):
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet._writer import WorksheetWriter, ALL_TEMP_FILES

    workbook = Workbook(write_only=True)
    used, issue_keys = set(), set()
    prs = _unique_prs(data)
    repos = {r["id"]: r["full_name"] for r in data["repositories"]}
    for pr in prs:
        repos.setdefault(pr["repo_id"], pr.get("repo") or f"unknown:{pr['repo_id']}")
    peers = {}
    pairs = sorted({(p["repo_id"], p["pr_a"], p["pr_b"]): p for p in data["pairs"]}.values(),
                   key=lambda p: (p["repo_id"], p["pr_a"], p["pr_b"]))
    for pair in pairs:
        for own, other in (("pr_a", "pr_b"), ("pr_b", "pr_a")):
            peers.setdefault((pair["repo_id"], pair[own]), []).append(str(pair[other]))

    def cell(sheet, value, column, header=False):
        c = WriteOnlyCell(sheet)
        if isinstance(value, str):
            safe = _XML_BAD.sub("\ufffd", value)
            if len(safe) > MAX_CELL_CHARS:
                safe = safe[:MAX_CELL_CHARS]
                key = (value, column)
                if key not in issue_keys:
                    issue_keys.add(key)
                    data["issues"].append({"code": "CELL_TRUNCATED", "stage": "report", "message": f"Excel第{column}列文本超过32767字符；完整内容见JSON", "remediation": "查看结果JSON中的完整文本"})
            c.value = safe
            c.data_type = "s"  # Explicit string, including =,+,-,@ and CR/TAB.
            if column == "pr链接" and _URL.fullmatch(value):
                c.hyperlink = value
                c.style = "Hyperlink"
        else:
            c.value = value
            if isinstance(value, Decimal):
                c.number_format = "0.00"
        if header:
            c.font = Font(bold=True, color="FFFFFF")
            c.fill = PatternFill("solid", fgColor="305496")
        elif not data["complete"] and sheet.title == "统计说明":
            c.font = Font(color="C00000", bold=True)
        return c

    def start_sheet(sheet, headers):
        # Supply WorksheetWriter.out explicitly: openpyxl's default XML temp
        # files otherwise leak private worksheet data into the system temp dir.
        # No process-global tempfile setting or writer monkeypatch is needed.
        with tempfile.NamedTemporaryFile(prefix="worksheet-", suffix=".xml", dir=path.parent, delete=False) as stream:
            xml_path = stream.name
        ALL_TEMP_FILES.append(xml_path)
        sheet._writer = WorksheetWriter(sheet, out=xml_path)
        sheet._writer.write_top()
        sheet.append([cell(sheet, h, h, True) for h in headers])

    def table(title, headers, rows):
        sheet, count, part = None, 0, 0
        for row in rows:
            if sheet is None or count >= MAX_DATA_ROWS:
                if sheet is not None:
                    sheet.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{count + 1}"
                part += 1
                sheet = workbook.create_sheet(_sheet_title(title if part == 1 else f"{title}_{part}", used))
                sheet.freeze_panes = "A2"
                for i, header in enumerate(headers, 1):
                    sheet.column_dimensions[get_column_letter(i)].width = 22 if header not in ("pr标题", "说明", "信息") else 60
                start_sheet(sheet, headers)
                count = 0
            sheet.append([cell(sheet, v, h) for h, v in zip(headers, row)])
            count += 1
        if sheet is None:
            sheet = workbook.create_sheet(_sheet_title(title, used))
            sheet.freeze_panes = "A2"
            start_sheet(sheet, headers)
        sheet.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{count + 1}"

    def details(records):
        for p in records:
            related = peers.get((p["repo_id"], p["number"]), [])
            breakdown = p.get("breakdown")
            merged = p.get("merged_at") or "unknown"
            yield [repos[p["repo_id"]], p["number"], p.get("url", ""), p.get("title", "unknown"), p.get("base_ref", "unknown"),
                   _rounded(Decimal(p["weighted_additions"])) if p.get("weighted_additions") is not None else None,
                   merged.replace("T", " ")[:19], p.get("author_login") or f"unknown:{p.get('author_id', 'unknown')}",
                   *(breakdown.get(c) if breakdown is not None else None for c in _CATEGORIES), p.get("file_count"), p.get("additions"), p.get("deletions"),
                   "疑似重复（不扣减）" if related else "", ", ".join(related), p.get("author_id"), merged,
                   p["files_status"], ", ".join(p["reason_codes"]), p["similarity_status"], p["patch_status"]]

    spec = data["spec"]
    notes = [("报告状态", "完整（仅凭据可见范围）" if data["complete"] else "PARTIAL / 部分结果：仅已完成部分小计，不是完整总计"),
             ("run_id", data["run_id"]), ("规则版本", data["policy_version"]), ("创建时间UTC", data["created_at"]),
             ("统计口径", "已合入PR的新增行数；归属PR创建者；不代表净存量或生产力"),
             ("相似检测", "疑似相似仅辅助审核，不合并PR、不扣减任何行数；unknown不代表不相似"),
             ("唯一键", "repository_id + pr_number；所有分组基于同一唯一PR集合"),
             ("时间/时区", json.dumps({"timezone": spec.get("timezone", "unknown"), "window": spec.get("window", "unknown")}, ensure_ascii=False)),
             ("有效配置", json.dumps(spec, ensure_ascii=False, sort_keys=True)),
             ("可见范围", "仅当前凭据可发现/授权的仓库；不保证平台历史事务快照"),
             ("完整性", f"命中PR={len(prs)}；已知W={sum(p.get('weighted_additions') is not None for p in prs)}；未知W={sum(p.get('weighted_additions') is None for p in prs)}"),
             ("检测覆盖", ", ".join(f"{s}={sum(p['similarity_status'] == s for p in prs)}" for s in sorted({p['similarity_status'] for p in prs})) or "零PR；无候选对"),
             ("数值", "Decimal先求和再按ROUND_HALF_UP展示两位；未知W留空，另列未知数量"),
             ("隐私", "private" if data["private"] else "public")]
    table("统计说明", ["项目", "说明"], notes)
    table("全部PR详情", DETAIL_HEADERS, details(prs))
    by_repo = {repo: [] for repo in repos}
    for p in prs:
        by_repo[p["repo_id"]].append(p)
    summaries = [(repo, _aggregate(records)) for repo, records in by_repo.items()]
    summaries.sort(key=lambda item: (item[1][2] is None, -(item[1][2] or Decimal(0)), repos[item[0]]))
    table("仓库汇总", SUMMARY_HEADERS, ([repos[r], *values] for r, values in summaries))
    people, branches = {}, {}
    for p in prs:
        author = p.get("author_id")
        # Stable user ID is authoritative; unavailable IDs do not merge unknown people.
        identity = ("id", author) if author is not None else ("login", (p.get("author_login") or "unknown").casefold())
        for repo in (p["repo_id"], None):
            people.setdefault((repo, identity), []).append(p)
        branches.setdefault((p["repo_id"], p.get("base_ref") or "unknown"), []).append(p)
    person_rows = []
    for (repo, identity), records in sorted(people.items(), key=lambda kv: str(kv[0])):
        login = records[0].get("author_login") or f"unknown:{records[0].get('author_id', 'unknown')}"
        person_rows.append([repos[repo] if repo is not None else "全部仓库", records[0].get("author_id"), login, *_aggregate(records)])
    table("人员汇总", ["仓库", "作者ID", "pr创建者", *SUMMARY_HEADERS[1:]], person_rows)
    table("分支汇总", ["仓库", "目标分支", *SUMMARY_HEADERS[1:]],
          ([repos[r], branch, *_aggregate(records)] for (r, branch), records in sorted(branches.items())))
    index = {(p["repo_id"], p["number"]): p for p in prs}
    pair_rows = []
    for p in pairs:
        a, b = index.get((p["repo_id"], p["pr_a"]), {}), index.get((p["repo_id"], p["pr_b"]), {})
        pair_rows.append([repos.get(p["repo_id"], p.get("repo", "unknown")), p["pr_a"], p["pr_b"], Decimal(p["line_score"]), Decimal(p["file_score"]),
                          p["common_lines"], a.get("author_login", "unknown"), b.get("author_login", "unknown"), a.get("base_ref", "unknown"), b.get("base_ref", "unknown"),
                          a.get("url", ""), b.get("url", ""), "仅标记，不扣减；检测覆盖见统计说明"])
    table("重复PR", ["仓库", "PR_A", "PR_B", "行相似度", "文件重合度", "共同新增行数", "作者A", "作者B", "分支A", "分支B", "链接A", "链接B", "说明"], pair_rows)
    for repo, records in sorted(by_repo.items(), key=lambda kv: repos[kv[0]]):
        if records:
            table(f"{repos[repo]}_PR详情", DETAIL_HEADERS, details(records))
            table(f"{repos[repo]}_PR汇总", SUMMARY_HEADERS, [[repos[repo], *_aggregate(records)]])
    # Last, so truncation issues generated by all prior tables are included.
    table("异常清单", ["仓库", "PR编号", "阶段", "错误码", "信息", "补救动作"],
          ([i.get("repo", ""), i.get("pr_number"), i.get("stage", "unknown"), i.get("code", "unknown"), i.get("message", "unknown"), i.get("remediation", "检查manifest后重试")]
           for i in list(data["issues"])))
    try:
        workbook.save(path)
    finally:
        workbook.close()
    with ZipFile(path) as archive:
        if archive.testzip() is not None:
            raise OSError("invalid workbook ZIP")


def _unsafe(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _check_paths(parent, targets, overwrite):
    for component in (parent, *parent.parents):
        if _unsafe(component):
            raise StatsError("OUTPUT_IO", "输出路径禁止符号链接或重解析点", 5)
    if not parent.is_dir() or parent.resolve() != parent:
        raise StatsError("OUTPUT_IO", "输出父目录必须为现存真实目录", 5)
    for target in targets.values():
        if target.parent != parent or _unsafe(target) or (target.exists() and not target.is_file()):
            raise StatsError("OUTPUT_IO", "输出目标必须为同目录普通文件，禁止符号链接", 5)
        if target.exists() and not overwrite:
            raise StatsError("OUTPUT_EXISTS", "输出产物已存在；须显式overwrite", 5)


def _storage(parent, private):
    # Delayed import avoids a hard dependency cycle with platform adapters.
    from .security import StorageGuard
    return StorageGuard.require(parent, private=private)


@contextmanager
def _temporary_directory(parent):
    # Windows inherits the ACL of the already StorageGuard-verified parent.
    # Python 3.13 mkdir(0700) instead creates an owner-only DACL, which can
    # exclude a legitimate sandbox/AppContainer token. POSIX stays 0700.
    directory = parent / (".pr-stats-" + uuid.uuid4().hex)
    directory.mkdir(mode=0o777 if os.name == "nt" else 0o700)
    try:
        yield directory
    finally:
        if directory.parent == parent and not _unsafe(directory):
            shutil.rmtree(directory)


def _dump(path, value):
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream, ensure_ascii=True, indent=2, sort_keys=True, allow_nan=False)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def _hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_report(result: dict, output: Path | str, overwrite: bool = False, allow_partial: bool = False) -> dict[str, str]:
    """Write a complete artifact set, committing the hashed manifest last.

    Incomplete runs always use a ``.partial`` stem. Without allow_partial only
    diagnostic JSON/metrics/manifest are published. Synchronous failures roll
    back every replaced artifact, preserving a previously successful set.
    """
    data = _validate(result)
    output = Path(os.path.abspath(os.fspath(output)))
    parent, stem = output.parent, output.name
    if _unsafe(output) or output.is_dir():
        raise StatsError("OUTPUT_IO", "输出路径禁止目录、符号链接或重解析点", 5)
    for suffix in (".manifest.json", ".metrics.json", ".xlsx", ".json"):
        if stem.lower().endswith(suffix):
            stem = stem[:-len(suffix)]
            break
    if not stem or stem in (".", ".."):
        raise StatsError("OUTPUT_IO", "无效输出文件名", 5)
    if not data["complete"] and not stem.endswith(".partial"):
        stem += ".partial"
    targets = {"json": parent / f"{stem}.json", "metrics": parent / f"{stem}.metrics.json"}
    if data["complete"] or allow_partial:
        targets["xlsx"] = parent / f"{stem}.xlsx"
    targets["manifest"] = parent / f"{stem}.manifest.json"
    _check_paths(parent, targets, overwrite)
    _storage(parent, data["private"])
    try:
        with _temporary_directory(parent) as stage:
            staged = {key: stage / path.name for key, path in targets.items()}
            if "xlsx" in staged:
                _write_workbook(staged["xlsx"], data)
            _dump(staged["json"], data)
            _dump(staged["metrics"], data["metrics"])
            manifest = {"schema_version": 1, "run_id": data["run_id"], "policy_version": data["policy_version"],
                        "created_at": data["created_at"], "complete": data["complete"], "partial": not data["complete"],
                        "private": data["private"], "spec": data["spec"], "issues": data["issues"],
                        "repositories": data["repositories"], "traces": data["traces"],
                        "artifacts": {key: {"path": targets[key].name, "sha256": _hash(path), "size_bytes": path.stat().st_size}
                                      for key, path in staged.items() if key != "manifest"}, "commit_marker": True}
            _dump(staged["manifest"], manifest)
            if data["private"] and os.name != "nt":
                # Workbook.save/open() respect umask, not necessarily 0600.
                # Protect every staged file before recursive storage revalidation.
                for item in stage.iterdir():
                    if item.is_file() and not _unsafe(item):
                        item.chmod(0o600)
            _check_paths(parent, targets, overwrite)
            _storage(parent, data["private"])
            backups, published = {}, []
            for key, path in targets.items():
                if path.exists():
                    backups[key] = stage / f"backup-{key}"
                    shutil.copy2(path, backups[key])
            try:
                for key, path in targets.items():  # manifest is deliberately last
                    if overwrite:
                        os.replace(staged[key], path)
                    else:
                        # Atomic no-clobber publication, unlike POSIX rename.
                        os.link(staged[key], path)
                    published.append(key)
            except BaseException:
                for key in reversed(published):
                    if key in backups:
                        os.replace(backups[key], targets[key])
                    else:
                        targets[key].unlink()
                raise
    except StatsError:
        raise
    except Exception as exc:
        raise StatsError("OUTPUT_IO", "报表发布失败；旧产物已保留", 5) from exc
    return {key: str(path) for key, path in targets.items()}
