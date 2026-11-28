#!/usr/bin/env python
r"""Apply the T-016 single-account Windows ACL to sensitive local paths.

This script only changes ACLs. It never reads file contents, sends Telegram
requests, or touches a database schema. Use scripts/verify_windows_acl.ps1
afterwards to record verifiable evidence.

Examples:
    python scripts/apply_windows_acl.py
    python scripts/apply_windows_acl.py --data-dir .\data --account 'DOMAIN\svc'
    python scripts/apply_windows_acl.py --extra 'C:\backups\telegram-copier-pro'
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from sqlalchemy.engine.url import make_url  # noqa: E402

from app.file_permissions import AclError, acl_account, restrict_windows_acl  # noqa: E402


def _database_path(data_dir: Path) -> Path | None:
    url = os.getenv("DATABASE_URL") or f"sqlite:///{(data_dir / 'copier.db').as_posix()}"
    parsed = make_url(url)
    if parsed.get_backend_name() != "sqlite" or not parsed.database or parsed.database == ":memory:":
        return None
    return Path(parsed.database).expanduser().resolve()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=_ROOT / "data",
        help="application data directory (default: project/data)",
    )
    parser.add_argument(
        "--account",
        default=None,
        help="allowed Windows account; overrides COPIER_ACL_ACCOUNT",
    )
    parser.add_argument(
        "--extra",
        action="append",
        default=[],
        help="additional file or directory to restrict (repeatable, e.g. an external backup root)",
    )
    args = parser.parse_args()

    account = args.account or acl_account()
    if not account:
        print("FAIL: no account supplied; use --account or set COPIER_ACL_ACCOUNT")
        return 2

    data_dir = args.data_dir.expanduser().resolve()
    db_path = _database_path(data_dir)
    targets: list[Path] = [
        data_dir / "secret.key",
        data_dir / "sessions",
        data_dir / "backups",
    ]
    if db_path is not None:
        targets.extend(
            (
                db_path,
                db_path.with_name(db_path.name + "-wal"),
                db_path.with_name(db_path.name + "-shm"),
            )
        )
    targets.extend(Path(item).expanduser().resolve() for item in args.extra)

    print(f"ACL account: {account}")
    failed = False
    seen: set[Path] = set()
    for target in targets:
        if target in seen:
            continue
        seen.add(target)
        if not target.exists():
            print(f"SKIP (missing): {target}")
            continue
        try:
            restrict_windows_acl(target, account=account)
        except AclError as exc:
            failed = True
            print(f"FAIL: {target} -> {exc}")
        else:
            print(f"OK: {target}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
