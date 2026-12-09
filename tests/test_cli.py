import contextlib
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from github_pr_stats.cli import main
from github_pr_stats.config import load_config
from github_pr_stats.errors import StatsError
from github_pr_stats.report import _temporary_directory, load_result, write_report
from github_pr_stats.cli import parser
from test_collect import FakeTransport, run


class CliTests(unittest.TestCase):
    def test_invalid_configuration_does_not_authenticate(self):
        with patch("github_pr_stats.security.resolve_token") as token, contextlib.redirect_stderr(io.StringIO()):
            code = main(["--account", "alice", "--only-repo", "o/r", "--base", "main", "--workers", "0", "--all-time"])
        self.assertEqual(code, 2)
        token.assert_not_called()

    def test_init_and_precedence(self):
        with _temporary_directory(Path(__file__).absolute().parent) as directory:
            target = directory / "config.toml"
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["init-config", "--output", str(target)]), 0)
            args = parser().parse_args(["run", "--config", str(target), "--account", "bob", "--only-repo", "o/r"])
            config = load_config(args)
            self.assertEqual(config.accounts, ["bob"])
            self.assertEqual(config.repos, ["o/r"])
            content = target.read_bytes()
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(["init-config", "--output", str(target)]), 5)
            self.assertEqual(target.read_bytes(), content)

    def test_offline_export_and_schema(self):
        result = run(FakeTransport(), dedup=False)
        with _temporary_directory(Path(__file__).absolute().parent) as directory:
            source = write_report(result, directory / "source.xlsx")["json"]
            with patch("github_pr_stats.security.resolve_token") as token, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(["export", "--input", source, "--output", str(directory / "export.xlsx")]), 0)
            token.assert_not_called()
            self.assertEqual(load_result(directory / "export.json")["pr_stats"][0]["additions"], 300)
            data = deepcopy(result)
            data["schema_version"] = 2
            path = directory / "bad.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(["export", "--input", str(path), "--output", str(directory / "bad.xlsx")]), 2)
            self.assertFalse((directory / "bad.xlsx").exists())

    def test_private_evidence_cannot_be_downgraded(self):
        result = run(FakeTransport(), dedup=False)
        result["repositories"][0]["private"] = True
        result["private"] = False
        with _temporary_directory(Path(__file__).absolute().parent) as directory:
            with patch("github_pr_stats.security.StorageGuard.require", side_effect=StatsError("SECURE_STORAGE_REQUIRED", "test", 4)) as guard:
                with self.assertRaises(StatsError):
                    write_report(result, directory / "private.xlsx")
                self.assertTrue(guard.call_args.kwargs["private"])
            self.assertEqual(list(directory.iterdir()), [])

    def test_unknown_repository_reference_is_private(self):
        result = run(FakeTransport(), dedup=False)
        result.pop("private")
        result["pr_stats"][0]["repo_id"] = 99
        result["pr_stats"][0]["repo"] = "unknown/private"
        with _temporary_directory(Path(__file__).absolute().parent) as directory:
            with patch("github_pr_stats.security.StorageGuard.require", side_effect=StatsError("SECURE_STORAGE_REQUIRED", "test", 4)) as guard:
                with self.assertRaises(StatsError):
                    write_report(result, directory / "unknown.xlsx")
                self.assertTrue(guard.call_args.kwargs["private"])
            self.assertEqual(list(directory.iterdir()), [])

    def test_offline_doctor_never_resolves_token(self):
        with patch("github_pr_stats.security.resolve_token") as token, contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["doctor", "--offline"]), 0)
        token.assert_not_called()
        self.assertEqual(json.loads(output.getvalue())["doctor"], "PASS")


if __name__ == "__main__":
    unittest.main()
