"""T-016: Windows ACL helper behaviour (no real secrets touched)."""
from __future__ import annotations

from pathlib import Path

import pytest

from app import file_permissions
from app.file_permissions import AclError, acl_account, restrict_windows_acl


def test_acl_account_prefers_explicit_override(monkeypatch):
    monkeypatch.setenv("COPIER_ACL_ACCOUNT", "DOMAIN\\svc-copier")
    assert acl_account() == "DOMAIN\\svc-copier"


def test_acl_account_defaults_to_current_windows_user(monkeypatch):
    monkeypatch.delenv("COPIER_ACL_ACCOUNT", raising=False)
    monkeypatch.setenv("USERDOMAIN", "SAANA")
    monkeypatch.setenv("USERNAME", "pc")
    assert acl_account() == "SAANA\\pc"


def test_acl_trustees_ignores_headers_and_summaries():
    output = "\n".join(
        [
            r"C:\data\secret.key NT AUTHORITY\SYSTEM:(I)(F)",
            r"                              SAANA\pc:(F)",
            "",
            "Successfully processed 1 files; Failed processing 0 files",
        ]
    )
    assert file_permissions._acl_trustees(output, Path(r"C:\data\secret.key")) == [
        "NT AUTHORITY\\SYSTEM",
        "SAANA\\pc",
    ]


def test_restrict_windows_acl_removes_other_trustees_then_grants_only_account(monkeypatch, tmp_path):
    target = tmp_path / "secret.key"
    target.write_text("dummy", encoding="utf-8")
    calls: list[list[str]] = []

    class Process:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(command, **_kwargs):
        calls.append(command)
        if command == ["icacls", str(target)]:
            return type(
                "QueryResult",
                (),
                {
                    "returncode": 0,
                    "stdout": "BUILTIN\\Administrators:(F)\nSAANA\\pc:(F)\n",
                    "stderr": "",
                },
            )()
        return Process()

    monkeypatch.setattr(file_permissions, "_is_windows", lambda: True)
    monkeypatch.setattr(file_permissions.subprocess, "run", fake_run)

    assert restrict_windows_acl(target, account="SAANA\\pc") is True
    assert ["icacls", str(target), "/inheritance:r"] in calls
    assert ["icacls", str(target), "/remove", "BUILTIN\\Administrators"] in calls
    assert ["icacls", str(target), "/grant:r", "SAANA\\pc:(F)"] in calls
    assert not any("(OI)(CI)" in arg for call in calls for arg in call)


def test_restrict_sensitive_path_reports_acl_failure_without_raising(monkeypatch, tmp_path, caplog):
    target = tmp_path / "secret.key"
    target.write_text("dummy", encoding="utf-8")

    def fail(*_args, **_kwargs):
        raise AclError("icacls unavailable")

    monkeypatch.setattr(file_permissions, "_is_windows", lambda: True)
    monkeypatch.setattr(file_permissions, "restrict_windows_acl", fail)

    file_permissions.restrict_sensitive_path(target)
    assert "could not apply Windows ACL" in caplog.text


def test_missing_path_is_a_noop(monkeypatch, tmp_path):
    monkeypatch.setattr(file_permissions, "_is_windows", lambda: True)
    assert restrict_windows_acl(tmp_path / "missing.key", account="SAANA\\pc") is False


def test_non_windows_is_a_noop(monkeypatch, tmp_path):
    target = tmp_path / "secret.key"
    target.write_text("dummy", encoding="utf-8")
    monkeypatch.setattr(file_permissions, "_is_windows", lambda: False)
    assert restrict_windows_acl(target, account="SAANA\\pc") is False


@pytest.mark.parametrize("code", [1, 5])
def test_icacls_failure_raises_acl_error(monkeypatch, tmp_path, code):
    target = tmp_path / "secret.key"
    target.write_text("dummy", encoding="utf-8")
    monkeypatch.setattr(file_permissions, "_is_windows", lambda: True)

    def fake_run(command, **_kwargs):
        return type(
            "FailedResult",
            (),
            {"returncode": code, "stdout": "Access denied", "stderr": ""},
        )()

    monkeypatch.setattr(file_permissions.subprocess, "run", fake_run)
    with pytest.raises(AclError, match="Access denied"):
        restrict_windows_acl(target, account="SAANA\\pc")
