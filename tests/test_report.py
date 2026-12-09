"""Independent numeric oracles and filesystem fault tests for reports."""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from openpyxl import load_workbook

from github_pr_stats.errors import StatsError
from github_pr_stats import report


def fixture():
    # Hand-computed F1: 100 + 40*.5 + (50+10)*.2 + (70+30)*0 = 132.
    return {"schema_version": 1, "run_id": "fixture-f1", "policy_version": "baihe-v1",
            "created_at": "2027-01-01T00:00:00Z", "complete": True, "private": False,
            "spec": {"timezone": "Asia/Shanghai", "window": {"start": "2026-01-01", "end": "2026-12-31"}},
            "repositories": [{"id": 11, "full_name": "team/project", "private": False, "status": "complete"}],
            "pr_stats": [{"repo_id": 11, "repo": "team/project", "number": 1, "title": "F1",
                          "url": "https://github.com/team/project/pull/1", "author_id": 21,
                          "author_login": "alice", "base_ref": "main", "merged_at": "2026-06-01T00:00:00Z",
                          "additions": 300, "deletions": 16, "weighted_additions": "132.00",
                          "breakdown": {"code": 100, "skill": 40, "markdown": 60, "config": 100},
                          "file_count": 6, "files_status": "complete", "patch_status": "complete",
                          "similarity_status": "complete", "reason_codes": []}],
            "pairs": [], "file_changes": [], "issues": [], "metrics": {"matched_pr_count": 1, "duration": 0.5}, "traces": []}


def rows(sheet):
    values = list(sheet.values)
    return [dict(zip(values[0], row)) for row in values[1:]]


def hashes(paths):
    return {key: hashlib.sha256(Path(path).read_bytes()).hexdigest() for key, path in paths.items()}


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.directory = self.enterContext(report._temporary_directory(Path(__file__).resolve().parents[1]))
        self.output = self.directory / "report.xlsx"
        self.guard = patch.object(report, "_storage", return_value={"status": "verified"})
        self.mock_guard = self.guard.start()
        self.addCleanup(self.guard.stop)

    def workbook(self, paths):
        wb = load_workbook(paths["xlsx"])
        self.addCleanup(wb.close)
        return wb

    def test_f1_oracle_and_manifest_hashes(self):
        paths = report.write_report(fixture(), self.output)
        self.assertEqual(set(paths), {"xlsx", "json", "manifest", "metrics"})
        wb = self.workbook(paths)
        detail = rows(wb["全部PR详情"])[0]
        for key, expected in (("新增行数", 300), ("删除行数", 16), ("加权后行数", 132),
                              ("原始代码行数", 100), ("原始skill行数", 40), ("原始md行数", 60),
                              ("原始配置行数", 100), ("文件改动量", 6)):
            self.assertEqual(detail[key], expected)
        summary = rows(wb["仓库汇总"])[0]
        self.assertEqual((summary["pr数"], summary["行数完整PR数"], summary["W已完成部分小计"], summary["未知W数量"]), (1, 1, 132, 0))
        self.assertEqual(wb["全部PR详情"].freeze_panes, "A2")
        self.assertTrue(wb["全部PR详情"].auto_filter.ref.startswith("A1:"))
        self.assertEqual(wb["全部PR详情"].cell(2, 3).hyperlink.target, fixture()["pr_stats"][0]["url"])
        manifest = json.loads(Path(paths["manifest"]).read_text(encoding="utf-8"))
        self.assertTrue(manifest["commit_marker"])
        for key, artifact in manifest["artifacts"].items():
            self.assertEqual(artifact["sha256"], hashes(paths)[key])
            self.assertEqual(artifact["path"], Path(paths[key]).name)
        self.assertEqual(self.mock_guard.call_count, 2)
        self.mock_guard.assert_called_with(self.directory, False)

    def test_similarity_never_deducts_and_duplicate_keys_never_add(self):
        result = fixture()
        second = copy.deepcopy(result["pr_stats"][0])
        second.update(number=2, base_ref="release", url="https://github.com/team/project/pull/2")
        result["pr_stats"] += [second, copy.deepcopy(second)]
        result["pairs"] = [{"repo_id": 11, "repo": "team/project", "pr_a": 1, "pr_b": 2,
                            "line_score": "0.90", "file_score": "1", "common_lines": 18}]
        wb = self.workbook(report.write_report(result, self.output))
        summary = rows(wb["仓库汇总"])[0]
        self.assertEqual((summary["pr数"], summary["W已完成部分小计"], summary["新增行数"]), (2, 264, 600))
        self.assertEqual(len(rows(wb["全部PR详情"])), 2)
        self.assertEqual(len(rows(wb["重复PR"])), 1)
        self.assertTrue(all(r["重复标记"] for r in rows(wb["全部PR详情"])))
        global_person = next(r for r in rows(wb["人员汇总"]) if r["仓库"] == "全部仓库")
        self.assertEqual((global_person["pr数"], global_person["W已完成部分小计"]), (2, 264))
        self.assertEqual(sum(r["pr数"] for r in rows(wb["分支汇总"])), 2)

    def test_decimal_rounds_after_sum_not_per_pr(self):
        result = fixture()
        first = result["pr_stats"][0]
        first["weighted_additions"] = "0.005"
        second = copy.deepcopy(first)
        second["number"] = 2
        result["pr_stats"].append(second)
        wb = self.workbook(report.write_report(result, self.output))
        self.assertEqual(rows(wb["仓库汇总"])[0]["W已完成部分小计"], 0.01)
        self.assertEqual([r["加权后行数"] for r in rows(wb["全部PR详情"])], [0.01, 0.01])

    def test_untrusted_text_is_string_and_hyperlinks_are_allowlisted(self):
        result = fixture()
        for i, title in enumerate(("=HYPERLINK(\"evil\")", "+cmd", "-cmd", "@cmd", "\t=cmd", "\r=cmd", "bad\x01text"), 1):
            pr = copy.deepcopy(result["pr_stats"][0])
            pr.update(number=i, title=title, author_login="=evil", base_ref="@evil",
                      url="https://github.com.evil.test/team/project/pull/1")
            if i == 1:
                result["pr_stats"] = [pr]
            else:
                result["pr_stats"].append(pr)
        wb = self.workbook(report.write_report(result, self.output))
        for row in wb["全部PR详情"].iter_rows(min_row=2):
            for i in (2, 3, 4, 7):
                self.assertEqual(row[i].data_type, "s")
                self.assertIsNone(row[i].hyperlink)
            self.assertNotIn("\x01", row[3].value)
        for sheet in wb:
            self.assertFalse(any(c.data_type == "f" for row in sheet for c in row))

    def test_long_cell_truncates_only_excel_and_adds_issue(self):
        result = fixture()
        title = "=" + "汉" * 33_000
        result["pr_stats"][0]["title"] = title
        paths = report.write_report(result, self.output)
        wb = self.workbook(paths)
        self.assertEqual(len(rows(wb["全部PR详情"])[0]["pr标题"]), 32_767)
        restored = report.load_result(paths["json"])
        self.assertEqual(restored["pr_stats"][0]["title"], title)
        self.assertTrue(any(i["code"] == "CELL_TRUNCATED" for i in restored["issues"]))
        self.assertTrue(any(i["错误码"] == "CELL_TRUNCATED" for i in rows(wb["异常清单"])))
        self.assertNotIn("issues", result["issues"])
        self.assertEqual(result["issues"], [])  # Caller input is not mutated.

    def test_sheet_conflicts_and_row_sharding_do_not_drop_records(self):
        result = fixture()
        result["repositories"] = []
        result["pr_stats"] = []
        for repo_id, name in enumerate(("one/" + "x" * 45, "two/" + "x" * 45, "one:" + "x" * 45, "one?" + "x" * 45), 1):
            result["repositories"].append({"id": repo_id, "full_name": name, "private": False})
            pr = copy.deepcopy(fixture()["pr_stats"][0])
            pr.update(repo_id=repo_id, repo=name)
            result["pr_stats"].append(pr)
        with patch.object(report, "MAX_DATA_ROWS", 2):
            wb = self.workbook(report.write_report(result, self.output))
        titles = wb.sheetnames
        self.assertEqual(len(titles), len({t.casefold() for t in titles}))
        self.assertTrue(all(len(t) <= 31 and not any(c in t for c in "[]:*?/\\") for t in titles))
        self.assertEqual(len(rows(wb["全部PR详情"])) + len(rows(wb["全部PR详情_2"])), 4)
        self.assertGreaterEqual(len(titles), 15)

    def test_empty_result_still_has_all_seven_sheets(self):
        result = fixture()
        result.update(pr_stats=[], repositories=[], pairs=[])
        paths = report.write_report(result, self.output)
        wb = self.workbook(paths)
        self.assertEqual(set(wb.sheetnames), {"统计说明", "全部PR详情", "仓库汇总", "人员汇总", "分支汇总", "重复PR", "异常清单"})
        self.assertEqual(rows(wb["全部PR详情"]), [])
        self.assertIn("零PR", str(list(wb["统计说明"].values)))
        self.assertTrue(report.load_result(paths["json"])["complete"])

    def test_partial_default_diagnostics_only_then_explicit_excel(self):
        result = fixture()
        result["complete"] = False
        paths = report.write_report(result, self.output)
        self.assertNotIn("xlsx", paths)
        self.assertTrue(all(".partial." in p for p in paths.values()))
        self.assertFalse(self.output.exists())
        paths = report.write_report(result, self.directory / "allowed.xlsx", allow_partial=True)
        wb = self.workbook(paths)
        self.assertIn("PARTIAL", str(list(wb["统计说明"].values)))
        self.assertTrue(json.loads(Path(paths["manifest"]).read_text())["partial"])

    def test_unknown_weight_is_blank_with_unknown_count(self):
        result = fixture()
        result["complete"] = False
        result["pr_stats"][0].update(weighted_additions=None, breakdown=None, files_status="unknown")
        paths = report.write_report(result, self.output, allow_partial=True)
        wb = self.workbook(paths)
        summary = rows(wb["仓库汇总"])[0]
        self.assertIsNone(summary["W已完成部分小计"])
        self.assertIsNone(rows(wb["全部PR详情"])[0]["加权后行数"])
        self.assertEqual((summary["未知W数量"], summary["行数完整PR数"]), (1, 0))
        self.assertIn("已完成部分小计", summary["汇总口径"])

    def test_every_artifact_checked_before_writing(self):
        for suffix in (".json", ".xlsx", ".manifest.json", ".metrics.json"):
            with self.subTest(suffix=suffix):
                directory = self.directory / suffix[1:].replace(".", "-")
                directory.mkdir()
                existing = directory / ("report" + suffix)
                existing.write_bytes(b"old")
                with self.assertRaises(StatsError) as error:
                    report.write_report(fixture(), directory / "report.xlsx")
                self.assertEqual(error.exception.code, "OUTPUT_EXISTS")
                self.assertEqual(existing.read_bytes(), b"old")
                self.assertEqual(len(list(directory.iterdir())), 1)

    def test_failed_staging_preserves_previous_hashes(self):
        paths = report.write_report(fixture(), self.output)
        before = hashes(paths)
        with patch.object(report, "_write_workbook", side_effect=OSError("disk full")):
            with self.assertRaises(StatsError) as error:
                report.write_report(fixture(), self.output, overwrite=True)
        self.assertEqual(error.exception.exit_code, 5)
        self.assertEqual(before, hashes(paths))
        self.assertFalse(list(self.directory.glob(".pr-stats-*")))

    def test_mid_publish_failure_rolls_back_all_previous_hashes(self):
        paths = report.write_report(fixture(), self.output)
        before = hashes(paths)
        original = os.replace
        calls = []

        def fail_once(source, destination):
            calls.append(Path(destination).name)
            if len(calls) == 3:
                raise OSError("injected rename fault")
            return original(source, destination)

        modified = fixture()
        modified["pr_stats"][0]["title"] = "new content"
        with patch.object(report.os, "replace", side_effect=fail_once):
            with self.assertRaises(StatsError):
                report.write_report(modified, self.output, overwrite=True)
        self.assertEqual(before, hashes(paths))
        self.assertEqual(calls[:3], ["report.json", "report.metrics.json", "report.xlsx"])

    def test_new_set_failure_leaves_no_committed_or_partial_artifacts(self):
        original = os.link
        count = 0

        def fail_once(source, destination):
            nonlocal count
            count += 1
            if count == 3:
                raise OSError("injected no-clobber failure")
            return original(source, destination)

        with patch.object(report.os, "link", side_effect=fail_once):
            with self.assertRaises(StatsError):
                report.write_report(fixture(), self.output)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_manifest_is_last_and_overwrite_commits_new_hashes(self):
        paths = report.write_report(fixture(), self.output)
        original = os.replace
        order = []

        def record(source, destination):
            order.append(Path(destination).name)
            return original(source, destination)

        with patch.object(report.os, "replace", side_effect=record):
            report.write_report(fixture(), self.output, overwrite=True)
        self.assertEqual(order[-1], "report.manifest.json")
        manifest = json.loads(Path(paths["manifest"]).read_text())
        self.assertEqual(manifest["artifacts"]["json"]["sha256"], hashes(paths)["json"])

    def test_security_guard_failure_writes_nothing(self):
        with patch.object(report, "_storage", side_effect=StatsError("SECURE_STORAGE_REQUIRED", "unverified", 4)):
            with self.assertRaises(StatsError) as error:
                report.write_report(fixture(), self.output)
        self.assertEqual(error.exception.exit_code, 4)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_rejects_directory_and_symlink_output(self):
        (self.directory / "report.xlsx").mkdir()
        with self.assertRaises(StatsError):
            report.write_report(fixture(), self.output, overwrite=True)
        target = self.directory / "target.json"
        target.write_text("old")
        link = self.directory / "link.json"
        try:
            link.symlink_to(target)
        except OSError:
            self.skipTest("Creating symlinks requires Windows developer mode/privilege")
        with self.assertRaises(StatsError):
            report.write_report(fixture(), link, overwrite=True)
        self.assertEqual(target.read_text(), "old")

    def test_schema_rejection_and_legacy_v1_defaults(self):
        path = self.directory / "input.json"
        invalids = [dict(fixture(), schema_version=2), dict(fixture(), schema_version=True),
                    dict(fixture(), pr_stats={}), dict(fixture(), complete="yes")]
        for field, value in (("number", True), ("repo_id", -1), ("weighted_additions", "NaN"),
                             ("weighted_additions", 0.2), ("breakdown", {"code": -1})):
            result = fixture()
            result["pr_stats"][0][field] = value
            invalids.append(result)
        for result in invalids:
            with self.subTest(result=str(result)[:80]):
                path.write_text(json.dumps(result), encoding="utf-8")
                with self.assertRaises(StatsError):
                    report.load_result(path)
        legacy = {"schema_version": 1, "pr_stats": [{"repo_id": 11, "number": 1}], "future_optional": {"v": 1.5}}
        path.write_text(json.dumps(legacy), encoding="utf-8")
        result = report.load_result(path)
        self.assertFalse(result["complete"])
        self.assertEqual(result["pr_stats"][0]["files_status"], "unknown")
        self.assertEqual(result["policy_version"], "baihe-v1")
        self.assertEqual(result["future_optional"], {"v": 1.5})

    def test_private_worksheet_xml_stays_in_verified_output_directory(self):
        result = fixture()
        result["private"] = True
        original = tempfile.NamedTemporaryFile
        locations = []

        def record_temporary(*args, **kwargs):
            locations.append(Path(kwargs["dir"]))
            return original(*args, **kwargs)

        with patch.object(report.tempfile, "NamedTemporaryFile", side_effect=record_temporary), \
                patch("openpyxl.worksheet._writer.create_temporary_file", side_effect=AssertionError("system temp forbidden")):
            paths = report.write_report(result, self.output)
        self.assertGreaterEqual(len(locations), 7)
        self.assertTrue(all(directory.parent == self.directory for directory in locations))
        self.assertTrue(all(not directory.exists() for directory in locations))
        self.mock_guard.assert_called_with(self.directory, True)
        self.assertTrue(Path(paths["xlsx"]).is_file())

    def test_exact_github_https_hyperlink_validation(self):
        urls = ("http://github.com/team/project/pull/1", "https://github.com@evil.test/team/project/pull/1",
                "https://github.com/team/project/pull/1?x=1", "https://github.com/team/project/pull/1#x",
                "https://github.com/team/../pull/1", "https://github.com/team/project/pull/1/", "https://github.com/team/project/pull/0")
        self.assertTrue(report._URL.fullmatch("https://github.com/team/project/pull/123"))
        for url in urls:
            self.assertIsNone(report._URL.fullmatch(url), url)

    def test_file_patch_not_persisted(self):
        result = fixture()
        result["file_changes"] = [{"filename": "a.py", "patch": "secret patch", "additions": 1}]
        paths = report.write_report(result, self.output)
        self.assertNotIn("patch", report.load_result(paths["json"])["file_changes"][0])


if __name__ == "__main__":
    unittest.main()
