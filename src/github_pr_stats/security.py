"""Credential resolution and fail-closed local-storage preflight.

No flags can assert encryption. Private evidence is obtained from the OS at each
call; unsupported platforms, mount layouts and unavailable queries are denied.
The command adapter is intentionally ordinary subprocess.run, never a shell.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

from .errors import StatsError


def _failure(message: str) -> StatsError:
    return StatsError("SECURE_STORAGE_REQUIRED", message, 4)


def resolve_token(anonymous: bool = False) -> str | None:
    """Resolve GH_TOKEN > GITHUB_TOKEN > fixed gh argv, or explicitly anonymous.

    A sandbox pipe denial is reported as AUTH_COMMAND_BLOCKED: callers must report
    it, not retry via a file, shell or alternate process-capture mechanism.
    """
    if anonymous:
        return None
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        value = os.environ.get(name, "").strip()
        if value:
            return _token(value)
    try:
        result = subprocess.run(
            ["gh", "auth", "token", "--hostname", "github.com"],
            shell=False, capture_output=True, text=True, timeout=15, check=False,
        )
    except PermissionError:
        raise StatsError("AUTH_COMMAND_BLOCKED", "Credential command capture was denied by the sandbox; report this to the controlling agent.", 4) from None
    except OSError as exc:
        if getattr(exc, "errno", None) in (1, 13):
            raise StatsError("AUTH_COMMAND_BLOCKED", "Credential command capture was denied by the sandbox; report this to the controlling agent.", 4) from None
        raise StatsError("AUTH_REQUIRED", "Set GH_TOKEN or authenticate gh; use explicit anonymous mode for public data.", 4) from None
    except subprocess.TimeoutExpired:
        raise StatsError("AUTH_REQUIRED", "Credential lookup timed out; configure GH_TOKEN or authenticate gh.", 4) from None
    if result.returncode != 0 or not result.stdout.strip():
        raise StatsError("AUTH_REQUIRED", "Set GH_TOKEN or authenticate gh; use explicit anonymous mode for public data.", 4)
    return _token(result.stdout.strip())


def _token(value: str) -> str:
    if any(ord(c) < 33 or ord(c) == 127 for c in value):
        raise StatsError("AUTH_INVALID", "Credential contains invalid characters.", 4)
    return value


def validate_output_directory(path: Path) -> Path:
    """Return an existing real directory, rejecting symlink/reparse ancestors."""
    path = Path(os.path.abspath(os.fspath(path)))
    try:
        for part in (path, *path.parents):
            info = part.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise _failure("Output paths must not traverse symbolic links or reparse points.")
        if not path.is_dir():
            raise _failure("Output directory must already exist.")
        if not os.access(path, os.W_OK | os.X_OK):
            raise _failure("Output directory is not writable by the current user.")
        return path.resolve(strict=True)
    except OSError:
        raise _failure("Output directory could not be safely inspected.") from None


def _system_program(name: str) -> str:
    """Linux storage tools must be root-owned, non-group/world-writable binaries."""
    for base in ("/usr/bin", "/usr/sbin", "/bin", "/sbin"):
        candidate = Path(base, name)
        try:
            real = candidate.resolve(strict=True)
            info = real.stat()
            if info.st_uid == 0 and not info.st_mode & 0o022 and stat.S_ISREG(info.st_mode):
                # The resolved executable and all its ancestors must be trusted.
                if all(p.stat().st_uid == 0 and not p.stat().st_mode & 0o022 for p in real.parents):
                    return str(real)
        except OSError:
            pass
    raise _failure("Required trusted system storage inspection tool is unavailable.")


def _windows_program() -> tuple[str, str]:
    """Get the real system directory from the OS, never PATH/SystemRoot input."""
    try:
        import ctypes
        buffer = ctypes.create_unicode_buffer(32768)
        length = ctypes.windll.kernel32.GetSystemDirectoryW(buffer, len(buffer))
        if not length or length >= len(buffer):
            raise OSError
        system = buffer.value
        return os.path.join(system, "WindowsPowerShell", "v1.0", "powershell.exe"), system
    except (AttributeError, OSError):
        raise _failure("Trusted Windows storage inspection executable is unavailable.") from None


def _run_json(argv: list[str], *, env: dict | None = None) -> object:
    try:
        if env is None:
            env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C", "LANG": "C"}
        result = subprocess.run(argv, shell=False, capture_output=True, text=True,
                                timeout=20, check=False, env=env)
        if result.returncode != 0:
            raise _failure("OS storage inspection failed or requires unavailable privileges.")
        return json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        raise _failure("OS storage inspection is unavailable; private storage is not verified.") from None


class StorageGuard:
    """require(existing_directory, private=False) -> safe manifest evidence dict.

    Windows: canonical DACL allowing only this SID, SYSTEM and Administrators,
    current-user ownership, plus active fully encrypted BitLocker OR inherited EFS.
    Linux: current-user 0700 directories/0600 files and a proven LUKS+crypt parent
    chain. Overlay/network mounts and fscrypt are intentionally unsupported.
    """

    @staticmethod
    def require(directory: Path, private: bool = False) -> dict:
        directory = validate_output_directory(directory)
        evidence = {"status": "public", "method": "path-validation", "private": private,
                    "checked_at": datetime.now(timezone.utc).isoformat()}
        if not private:
            return evidence
        if sys.platform == "win32":
            details = StorageGuard._windows(directory)
        elif sys.platform.startswith("linux"):
            details = StorageGuard._linux(directory)
        else:
            raise _failure("Private storage verification is unsupported on this operating system.")
        return {**evidence, **details, "status": "verified"}

    @staticmethod
    def _linux(directory: Path) -> dict:
        uid = os.getuid()
        paths = [directory]
        root_device = None
        count = 0
        while paths:
            item = paths.pop()
            try:
                info = item.lstat()
                if root_device is None:
                    root_device = info.st_dev
                if info.st_dev != root_device:
                    raise _failure("Private storage must not contain nested mounts on other devices.")
                expected = 0o700 if stat.S_ISDIR(info.st_mode) else 0o600
                if (info.st_uid != uid or stat.S_IMODE(info.st_mode) != expected
                        or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))):
                    raise _failure("Private storage requires current-user ownership and directories 0700/files 0600, without links.")
                if stat.S_ISDIR(info.st_mode):
                    paths.extend(item.iterdir())
                count += 1
                if count > 10000:
                    raise _failure("Private directory inspection limit exceeded; use a dedicated output directory.")
            except OSError:
                raise _failure("Private directory permissions could not be verified.") from None
        mount = _run_json([_system_program("findmnt"), "--json", "--target", str(directory),
                           "--output", "SOURCE,FSTYPE,TARGET"])
        devices = _run_json([_system_program("lsblk"), "--json", "--paths", "--output", "NAME,TYPE,FSTYPE,PKNAME"])
        try:
            mounts = mount["filesystems"]
            if len(mounts) != 1 or mounts[0]["fstype"] not in {"ext4", "ext3", "xfs"}:
                raise ValueError
            source = mounts[0]["source"]
            # Subvolume suffixes, multi-device and network/overlay sources fail closed.
            if not source.startswith("/dev/") or "[" in source:
                raise ValueError
            by_name = {}
            def visit(nodes, parent=None):
                for node in nodes:
                    name = os.path.realpath(node["name"])
                    if name in by_name:
                        raise ValueError  # Multi-parent/ambiguous device graphs are unsupported.
                    by_name[name] = (node, node.get("pkname") or parent)
                    visit(node.get("children", []), node["name"])
            visit(devices["blockdevices"])
            current = os.path.realpath(source)
            seen = set()
            crypt = luks = False
            while current and current not in seen:
                seen.add(current)
                node, parent = by_name[current]
                crypt = crypt or node.get("type") == "crypt"
                luks = luks or (crypt and node.get("fstype") == "crypto_LUKS")
                if node.get("type") in {"raid0", "raid1", "raid5", "raid6", "raid10", "mpath"}:
                    raise ValueError
                current = os.path.realpath(parent) if parent else None
            if current is not None or not crypt or not luks:
                raise ValueError
            return {"method": "linux-luks+uid-mode", "volume_id": source}
        except (KeyError, TypeError, ValueError):
            raise _failure("Mount encryption parent chain is unknown or not a supported active LUKS mapping.") from None

    @staticmethod
    def _windows(directory: Path) -> dict:
        # A fixed script receives the target through the environment, never interpolation.
        script = r'''$ErrorActionPreference='Stop'
$p=$env:PR_STATS_STORAGE_PATH
$me=[System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$allowed=@($me,'S-1-5-18','S-1-5-32-544')
$ok=$true
$efsAll=$true
$items=@(Get-Item -LiteralPath $p -Force)
$items+=@(Get-ChildItem -LiteralPath $p -Force -Recurse | Select-Object -First 10001)
if($items.Count -gt 10000){$ok=$false}
foreach($item in $items){
 if(($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0){$ok=$false}
 if(($item.Attributes -band [System.IO.FileAttributes]::Encrypted) -eq 0){$efsAll=$false}
 $acl=Get-Acl -LiteralPath $item.FullName
 $owner=$acl.GetOwner([System.Security.Principal.SecurityIdentifier]).Value
 $ok=$ok -and $acl.AreAccessRulesCanonical -and ($owner -eq $me)
 $rules=$acl.GetAccessRules($true,$true,[System.Security.Principal.SecurityIdentifier])
 $hasUser=$false
 if($rules.Count -eq 0){$ok=$false}
 foreach($r in $rules){
  if($r.AccessControlType -eq 'Allow'){
   if($allowed -notcontains $r.IdentityReference.Value){$ok=$false}
   if($r.IdentityReference.Value -eq $me -and ([int]$r.FileSystemRights -band 2)){$hasUser=$true}
  }else{$ok=$false}
 }
 $ok=$ok -and $hasUser
}
$bit=$false
$vol=[System.IO.Path]::GetPathRoot($p)
try{$b=Get-BitLockerVolume -MountPoint $vol -ErrorAction Stop
 $bit=($b.ProtectionStatus -eq 'On' -and $b.VolumeStatus -eq 'FullyEncrypted' -and $b.EncryptionPercentage -eq 100)
}catch{}
@{isolated=$ok;bitlocker=$bit;efs_all=$efsAll;volume_id=$vol}|ConvertTo-Json -Compress'''
        executable, system = _windows_program()
        env = {"PR_STATS_STORAGE_PATH": str(directory)}
        # Do not autoload user-controlled modules or resolve external helpers via PATH.
        env["PSModulePath"] = os.path.join(system, "WindowsPowerShell", "v1.0", "Modules")
        env["PATH"] = system
        env["SystemRoot"] = env["WINDIR"] = os.path.dirname(system)
        result = _run_json([executable, "-NoProfile", "-NonInteractive", "-Command", script], env=env)
        if not isinstance(result, dict) or result.get("isolated") is not True:
            raise _failure("Windows DACL must isolate the directory to the current user, SYSTEM and Administrators.")
        if result.get("bitlocker") is True:
            return {"method": "windows-bitlocker+dacl", "volume_id": result.get("volume_id")}
        # EFS must actually propagate to a newly-created no-secret probe file.
        encrypted = 0x4000
        if result.get("efs_all") is not True or not getattr(directory.stat(), "st_file_attributes", 0) & encrypted:
            raise _failure("Neither active fully encrypted BitLocker nor EFS was verified.")
        probe = None
        try:
            fd, name = tempfile.mkstemp(prefix=".pr-stats-efs-", dir=directory)
            os.close(fd)
            probe = Path(name)
            if not getattr(probe.stat(), "st_file_attributes", 0) & encrypted:
                raise _failure("EFS encryption is not inherited by new files.")
        except OSError:
            raise _failure("EFS inheritance probe could not be verified.") from None
        finally:
            if probe is not None:
                probe.unlink(missing_ok=True)
        return {"method": "windows-efs+dacl", "volume_id": result.get("volume_id")}
