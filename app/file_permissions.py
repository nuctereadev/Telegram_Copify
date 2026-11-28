"""Best-effort restrictive creation helpers for sensitive local files.

On POSIX these helpers enforce owner-only modes. On Windows ``os.chmod`` is
not equivalent to an ACL change, so sensitive paths are restricted with
``icacls`` instead. The intended account defaults to ``USERDOMAIN\\USERNAME``
(the current Windows user) and can be overridden with ``COPIER_ACL_ACCOUNT``.

``restrict_path()`` deliberately remains POSIX-only so generic cache/log paths
are not silently re-ACLed. Secret, session, database and backup paths use
``restrict_sensitive_path()``, which applies both mechanisms where supported.
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)

_DIR_MODE = 0o700
_FILE_MODE = 0o600
_ACL_ENV = "COPIER_ACL_ACCOUNT"
_TRUSTEE_RE = re.compile(r"^(.+?):\(")


def _is_windows() -> bool:
    """Platform check in one place.

    Tests simulate Windows by patching this helper rather than the global
    ``os.name``: changing ``os.name`` also flips pathlib's Path flavor, which
    breaks path handling on POSIX hosts.
    """
    return os.name == "nt"


class AclError(RuntimeError):
    """Raised when a requested Windows ACL change cannot be completed."""


def acl_account() -> str | None:
    """Account allowed on sensitive Windows paths (override wins)."""
    configured = os.getenv(_ACL_ENV, "").strip()
    if configured:
        return configured
    domain = os.getenv("USERDOMAIN") or os.getenv("COMPUTERNAME")
    user = os.getenv("USERNAME")
    if domain and user:
        return f"{domain}\\{user}"
    return None


def restrict_path(path: Path | str) -> None:
    """Apply owner-only POSIX modes; no Windows mutation (see sensitive helper)."""
    if _is_windows():
        return
    target = Path(path)
    try:
        if target.is_dir():
            os.chmod(target, _DIR_MODE)
        elif target.exists():
            os.chmod(target, _FILE_MODE)
    except OSError:
        # Restrictive permissions are defense-in-depth; never break startup
        # because a mounted filesystem does not support chmod.
        pass


def _run_icacls(*args: str) -> tuple[int, str]:
    try:
        process = subprocess.run(
            ["icacls", *(str(arg) for arg in args)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise AclError(f"icacls could not be executed: {exc}") from exc
    return process.returncode, ((process.stdout or "") + (process.stderr or "")).strip()


def _acl_trustees(output: str, path: Path | None = None) -> list[str]:
    """Extract trustee names from ``icacls`` output (never file contents).

    The first ACE line is prefixed by the target path; later lines are only
    indented. Strip that prefix before parsing so multi-word trustees such as
    ``NT AUTHORITY\\SYSTEM`` are captured correctly.
    """
    trustees: list[str] = []
    prefixes: list[str] = []
    if path is not None:
        raw = str(path)
        prefixes.append(raw)
        # ``icacls`` renders non-ASCII path characters as ``?`` on the
        # console, so build an ASCII-only fallback for matching.
        replaced = raw.encode("ascii", "replace").decode("ascii")
        if replaced not in prefixes:
            prefixes.append(replaced)
    for line in output.splitlines():
        text = line.strip()
        if not text:
            continue
        for prefix in prefixes:
            if text.casefold().startswith(prefix.casefold()):
                text = text[len(prefix) :].lstrip()
                break
        match = _TRUSTEE_RE.match(text)
        if not match:
            continue
        trustee = match.group(1).strip()
        if trustee:
            trustees.append(trustee)
    return trustees


def _restrict_single_windows_acl(target: Path, account: str) -> None:
    # Inherited entries are the common source of unwanted access. Remove them
    # first, then any remaining explicit trustees other than the intended one.
    code, output = _run_icacls(str(target), "/inheritance:r")
    if code != 0:
        raise AclError(output or f"could not clear inherited ACL for {target.name}")

    code, output = _run_icacls(str(target))
    if code != 0:
        raise AclError(output or f"could not read ACL for {target.name}")
    expected = account.casefold()
    for trustee in _acl_trustees(output, target):
        if trustee.casefold() != expected:
            code, output = _run_icacls(str(target), "/remove", trustee)
            if code != 0:
                raise AclError(output or f"could not remove trustee from {target.name}")

    right = f"{account}:(OI)(CI)(F)" if target.is_dir() else f"{account}:(F)"
    code, output = _run_icacls(str(target), "/grant:r", right)
    if code != 0:
        raise AclError(output or f"could not grant ACL for {target.name}")


def _restrict_windows_directory_acl(target: Path, account: str) -> None:
    """Restrict a directory tree in a few icacls calls (safe for large backups).

    ``icacls`` strips container-inheritance flags from files, so a single
    ``(OI)(CI)(F)`` grant leaves files without an ACE.  Grant ``F`` to every
    existing item with ``/T`` first, then add the container-inheritance ACE on
    the root directory itself so newly created children are also restricted.
    """
    # Remove inherited ACEs from the whole tree while immediately granting the
    # account full control, so child paths stay traversable for later cleanup.
    code, output = _run_icacls(str(target), "/inheritance:r", "/grant:r", f"{account}:(F)", "/T")
    if code != 0:
        raise AclError(output or f"could not clear inherited ACL for {target.name}")

    # Read the root ACL and drop every other explicit trustee from the tree.
    code, output = _run_icacls(str(target))
    if code != 0:
        raise AclError(output or f"could not read ACL for {target.name}")
    expected = account.casefold()
    for trustee in _acl_trustees(output, target):
        if trustee.casefold() != expected:
            code, output = _run_icacls(str(target), "/remove", trustee, "/T")
            if code != 0:
                raise AclError(output or f"could not remove trustee from {target.name}")

    # Keep container inheritance on the root for newly created children.
    code, output = _run_icacls(str(target), "/grant:r", f"{account}:(OI)(CI)(F)")
    if code != 0:
        raise AclError(output or f"could not grant inherited ACL for {target.name}")


def restrict_windows_acl(path: Path | str, account: str | None = None) -> bool:
    """Restrict a Windows path (and existing children) to one account.

    Returns ``False`` when the path does not exist or the OS is not Windows.
    Raises :class:`AclError` if ``icacls`` cannot complete the change.
    """
    if not _is_windows():
        return False
    target = Path(path)
    if not target.exists():
        return False
    intended = account or acl_account()
    if not intended:
        raise AclError("no ACL account configured; set COPIER_ACL_ACCOUNT")

    if target.is_dir():
        _restrict_windows_directory_acl(target, intended)
    else:
        _restrict_single_windows_acl(target, intended)
    return True


def restrict_sensitive_path(path: Path | str, account: str | None = None) -> None:
    """Apply POSIX modes and, on Windows, a single-account NTFS ACL."""
    restrict_path(path)
    if not _is_windows():
        return
    try:
        restrict_windows_acl(path, account)
    except AclError as exc:
        # Defense-in-depth: report the failure but do not prevent startup.
        logger.warning("could not apply Windows ACL to %s: %s", Path(path).name, exc)


def query_windows_acl(path: Path | str) -> str:
    """Raw ``icacls`` output for evidence; no file contents are read."""
    if not _is_windows():
        return ""
    code, output = _run_icacls(str(Path(path)))
    if code != 0:
        raise AclError(output or f"could not read ACL for {Path(path).name}")
    return output


def file_flags() -> int:
    """Flags for exclusive, owner-only file creation on POSIX."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    return flags


__all__ = [
    "AclError",
    "acl_account",
    "file_flags",
    "query_windows_acl",
    "restrict_path",
    "restrict_sensitive_path",
    "restrict_windows_acl",
]
