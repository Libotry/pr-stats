import os
from pathlib import Path
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from github_pr_stats.errors import StatsError
from github_pr_stats.security import StorageGuard, resolve_token, validate_output_directory


def temporary_directory():
    mkdir = os.mkdir
    if os.name == 'nt':
        with patch('tempfile._os.mkdir', side_effect=lambda p, mode=0o777: mkdir(p, 0o777)):
            return tempfile.TemporaryDirectory(dir=Path(__file__).parent)
    return tempfile.TemporaryDirectory(dir=Path(__file__).parent)


class TokenTests(unittest.TestCase):
    def test_explicit_anonymous_ignores_credentials(self):
        with patch.dict(os.environ, {'GH_TOKEN': 'secret'}, clear=True), patch('github_pr_stats.security.subprocess.run') as run:
            self.assertIsNone(resolve_token(anonymous=True))
            run.assert_not_called()

    def test_environment_priority(self):
        with patch.dict(os.environ, {'GH_TOKEN': 'first-secret', 'GITHUB_TOKEN': 'second-secret'}, clear=True), patch('github_pr_stats.security.subprocess.run') as run:
            self.assertEqual(resolve_token(), 'first-secret')
            run.assert_not_called()
        with patch.dict(os.environ, {'GH_TOKEN': '', 'GITHUB_TOKEN': 'second-secret'}, clear=True):
            self.assertEqual(resolve_token(), 'second-secret')

    def test_fixed_gh_argv_shell_false(self):
        with patch.dict(os.environ, {}, clear=True), patch('github_pr_stats.security.subprocess.run', return_value=SimpleNamespace(returncode=0, stdout='secret\n')) as run:
            self.assertEqual(resolve_token(), 'secret')
            args, kwargs = run.call_args
            self.assertEqual(args[0], ['gh', 'auth', 'token', '--hostname', 'github.com'])
            self.assertIs(kwargs['shell'], False)
            self.assertIs(kwargs['capture_output'], True)
            self.assertEqual(kwargs['timeout'], 15)

    def test_missing_failed_and_timed_out_are_safe(self):
        for effect in [FileNotFoundError('secret'), subprocess.TimeoutExpired('secret', 1)]:
            with self.subTest(effect=effect), patch.dict(os.environ, {}, clear=True), patch('github_pr_stats.security.subprocess.run', side_effect=effect):
                with self.assertRaises(StatsError) as caught:
                    resolve_token()
                self.assertEqual(caught.exception.code, 'AUTH_REQUIRED')
                self.assertEqual(caught.exception.exit_code, 4)
                self.assertNotIn('secret', str(caught.exception))
        with patch.dict(os.environ, {}, clear=True), patch('github_pr_stats.security.subprocess.run', return_value=SimpleNamespace(returncode=1, stdout='secret', stderr='secret')):
            with self.assertRaises(StatsError) as caught:
                resolve_token()
            self.assertEqual(caught.exception.code, 'AUTH_REQUIRED')
            self.assertNotIn('secret', str(caught.exception))

    def test_pipe_permission_denial_not_retried(self):
        with patch.dict(os.environ, {}, clear=True), patch('github_pr_stats.security.subprocess.run', side_effect=PermissionError('secret')) as run:
            with self.assertRaises(StatsError) as caught:
                resolve_token()
            self.assertEqual(caught.exception.code, 'AUTH_COMMAND_BLOCKED')
            self.assertEqual(caught.exception.exit_code, 4)
            run.assert_called_once()
            self.assertNotIn('secret', str(caught.exception))

    def test_invalid_token_cannot_inject_http_headers(self):
        for value in ['secret\nInjected:x', 'secret token', 'secret\x00']:
            with self.subTest(value=value), patch('github_pr_stats.security.os.environ', {'GH_TOKEN': value}):
                with self.assertRaises(StatsError) as caught:
                    resolve_token()
                self.assertEqual(caught.exception.code, 'AUTH_INVALID')
                self.assertNotIn(value, str(caught.exception))


class StorageTests(unittest.TestCase):
    def setUp(self):
        program = patch('github_pr_stats.security._windows_program', return_value=(
            r'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe', r'C:\Windows\System32'))
        program.start()
        self.addCleanup(program.stop)

    def assert_denied(self, operation):
        with self.assertRaises(StatsError) as caught:
            operation()
        self.assertEqual(caught.exception.code, 'SECURE_STORAGE_REQUIRED')
        self.assertEqual(caught.exception.exit_code, 4)

    def test_public_directory_real_check_no_encryption_claim(self):
        with temporary_directory() as temp, patch('github_pr_stats.security._run_json') as run:
            evidence = StorageGuard.require(Path(temp), private=False)
            self.assertEqual(evidence['status'], 'public')
            self.assertEqual(evidence['method'], 'path-validation')
            self.assertIn('checked_at', evidence)
            run.assert_not_called()

    def test_missing_and_file_targets_rejected(self):
        with temporary_directory() as temp:
            self.assert_denied(lambda: validate_output_directory(Path(temp) / 'absent'))
            file = Path(temp) / 'file'
            file.write_text('public fixture', encoding='utf-8')
            self.assert_denied(lambda: validate_output_directory(file))

    def test_symlink_or_reparse_ancestor_rejected(self):
        fake = Mock(spec=Path)
        fake.__fspath__ = lambda _: '/safe'
        with patch('github_pr_stats.security.Path') as path:
            path.return_value = fake
            fake.parents = []
            fake.lstat.return_value = SimpleNamespace(st_mode=stat.S_IFDIR | 0o700, st_file_attributes=0x400)
            self.assert_denied(lambda: validate_output_directory(fake))

    def test_unknown_platform_cannot_assert_private_verified(self):
        with patch('github_pr_stats.security.validate_output_directory', return_value=Path('/safe')), patch('github_pr_stats.security.sys.platform', 'unknown'):
            self.assert_denied(lambda: StorageGuard.require(Path('/safe'), private=True))

    def test_windows_bitlocker_and_real_dacl_evidence_both_required(self):
        for isolated, bitlocker, accepted in [(True, True, True), (False, True, False), (True, False, False)]:
            with self.subTest(isolated=isolated, bitlocker=bitlocker), patch('github_pr_stats.security.validate_output_directory', return_value=Path('/safe')), patch('github_pr_stats.security.sys.platform', 'win32'), patch('github_pr_stats.security._run_json', return_value={'isolated': isolated, 'bitlocker': bitlocker, 'volume_id': 'C:\\'}):
                if accepted:
                    evidence = StorageGuard.require(Path('/safe'), private=True)
                    self.assertEqual(evidence['status'], 'verified')
                    self.assertEqual(evidence['method'], 'windows-bitlocker+dacl')
                else:
                    self.assert_denied(lambda: StorageGuard.require(Path('/safe'), private=True))

    def test_windows_command_is_fixed_and_path_only_environment(self):
        directory = Path('/safe/semicolon;Not-A-Command')
        with patch('github_pr_stats.security._run_json', return_value={'isolated': True, 'bitlocker': True, 'volume_id': 'C:\\'}) as run:
            StorageGuard._windows(directory)
        args, kwargs = run.call_args
        self.assertIn('-NoProfile', args[0])
        self.assertIn('-NonInteractive', args[0])
        script = args[0][-1]
        self.assertNotIn(str(directory), script)
        self.assertIn('GetAccessRules', script)
        self.assertIn('AreAccessRulesCanonical', script)
        self.assertIn('S-1-5-18', script)
        self.assertIn('S-1-5-32-544', script)
        self.assertIn('FullyEncrypted', script)
        self.assertEqual(kwargs['env']['PR_STATS_STORAGE_PATH'], str(directory))

    def test_windows_efs_requires_encrypted_probe_and_cleanup(self):
        directory = Mock()
        directory.stat.return_value = SimpleNamespace(st_file_attributes=0x4000)
        probe = Mock()
        probe.stat.return_value = SimpleNamespace(st_file_attributes=0x4000)
        result = {'isolated': True, 'bitlocker': False, 'efs_all': True, 'volume_id': 'C:\\'}
        with patch('github_pr_stats.security._run_json', return_value=result), patch('github_pr_stats.security.tempfile.mkstemp', return_value=(88, 'probe')), patch('github_pr_stats.security.os.close') as close, patch('github_pr_stats.security.Path') as cls:
            cls.return_value = probe
            evidence = StorageGuard._windows(directory)
            self.assertEqual(evidence['method'], 'windows-efs+dacl')
            close.assert_called_once_with(88)
            probe.unlink.assert_called_once_with(missing_ok=True)
            probe.stat.return_value = SimpleNamespace(st_file_attributes=0)
            self.assert_denied(lambda: StorageGuard._windows(directory))
            self.assertEqual(probe.unlink.call_count, 2)

    def linux_directory(self, mode=0o700, uid=1000):
        directory = Mock()
        directory.lstat.return_value = SimpleNamespace(st_mode=stat.S_IFDIR | mode, st_uid=uid, st_dev=1)
        directory.iterdir.return_value = []
        return directory

    def linux_check(self, directory, mount=None, devices=None):
        mount = mount or {'filesystems': [{'source': '/dev/mapper/vault', 'fstype': 'ext4', 'target': '/safe'}]}
        devices = devices or {'blockdevices': [{'name': '/dev/sda', 'type': 'disk', 'fstype': None, 'pkname': None, 'children': [
            {'name': '/dev/sda1', 'type': 'part', 'fstype': 'crypto_LUKS', 'pkname': '/dev/sda', 'children': [
                {'name': '/dev/mapper/vault', 'type': 'crypt', 'fstype': 'ext4', 'pkname': '/dev/sda1'}]}]}]}
        with patch('github_pr_stats.security.os.getuid', return_value=1000, create=True), patch('github_pr_stats.security._system_program', side_effect=lambda name: '/usr/bin/' + name), patch('github_pr_stats.security._run_json', side_effect=[mount, devices]) as run:
            evidence = StorageGuard._linux(directory)
            self.assertEqual(run.call_args_list[0].args[0][:3], ['/usr/bin/findmnt', '--json', '--target'])
            self.assertEqual(run.call_args_list[1].args[0][:3], ['/usr/bin/lsblk', '--json', '--paths'])
            return evidence

    def test_linux_luks_mapping_and_permissions(self):
        evidence = self.linux_check(self.linux_directory())
        self.assertEqual(evidence['method'], 'linux-luks+uid-mode')
        self.assertEqual(evidence['volume_id'], '/dev/mapper/vault')

    def test_linux_overlay_network_unencrypted_and_unknown_denied(self):
        for source, fstype in [('overlay', 'overlay'), ('server:/data', 'nfs'), ('/dev/mapper/vault', 'btrfs'), ('/dev/sda1', 'ext4'), ('/dev/missing', 'ext4')]:
            with self.subTest(source=source, fstype=fstype):
                self.assert_denied(lambda: self.linux_check(self.linux_directory(), mount={'filesystems': [{'source': source, 'fstype': fstype}]}))

    def test_linux_crypt_without_proven_luks_ancestor_denied(self):
        devices = {'blockdevices': [{'name': '/dev/mapper/vault', 'type': 'crypt', 'fstype': 'ext4'}]}
        self.assert_denied(lambda: self.linux_check(self.linux_directory(), devices=devices))

    def test_linux_wrong_owner_modes_and_child_mode_denied(self):
        for mode, uid in [(0o755, 1000), (0o700, 0), (0o777, 1000)]:
            with self.subTest(mode=mode, uid=uid):
                self.assert_denied(lambda: self.linux_check(self.linux_directory(mode, uid)))
        directory = self.linux_directory()
        child = Mock()
        child.lstat.return_value = SimpleNamespace(st_mode=stat.S_IFREG | 0o644, st_uid=1000, st_dev=1)
        directory.iterdir.return_value = [child]
        self.assert_denied(lambda: self.linux_check(directory))

    def test_os_query_failure_and_bad_json_are_not_verified(self):
        from github_pr_stats.security import _run_json
        for output in [SimpleNamespace(returncode=1, stdout='secret'), SimpleNamespace(returncode=0, stdout='not json')]:
            with self.subTest(output=output), patch('github_pr_stats.security.subprocess.run', return_value=output):
                self.assert_denied(lambda: _run_json(['fixed-command']))
        with patch('github_pr_stats.security.subprocess.run', side_effect=PermissionError('secret')):
            self.assert_denied(lambda: _run_json(['fixed-command']))


if __name__ == '__main__':
    unittest.main()
