"""Copify Terminal Manager - interactive TUI."""
from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

APP_NAME = "Copify"
VERSION = "1.0.0"

BLUE = "\033[94m"
GREEN = "\033[92m"
YELLOW = "\033[93m"
RED = "\033[91m"
CYAN = "\033[96m"
BOLD = "\033[1m"
RESET = "\033[0m"


def _clear():
    os.system("cls" if os.name == "nt" else "clear")


def _print_header():
    print(f"{BLUE}{BOLD}")
    print("  ╔══════════════════════════════════════╗")
    print("  ║          Copify Terminal Manager       ║")
    print("  ║              v" + VERSION + "                    ║")
    print("  ╚══════════════════════════════════════╝")
    print(RESET)


def _status_line(label, value, ok=True):
    color = GREEN if ok else RED
    print(f"  {label:<30} {color}{value}{RESET}")


def _system_overview():
    print(f"\n{CYAN}{BOLD}  System Overview{RESET}")
    print("  " + "-" * 40)
    installed = _is_installed()
    _status_line("Installation:", "Installed" if installed else "Not installed", installed)
    print(f"  {'Version:':<30} {VERSION}")
    print(f"  {'OS:':<30} {platform.system()} {platform.release()}")
    print(f"  {'Python:':<30} {platform.python_version()}")


def _is_installed():
    # Check if app directory exists with run.py
    base = Path.cwd()
    if (base / "run.py").exists():
        return True
    # Check common install path
    for p in [Path("/opt/telegram-copier"), Path.home() / "copify"]:
        if (p / "run.py").exists():
            return True
    return False


def _find_app_dir():
    base = Path.cwd()
    if (base / "run.py").exists():
        return base
    for p in [Path("/opt/telegram-copier"), Path.home() / "copify"]:
        if (p / "run.py").exists():
            return p
    return None


def _run_cmd(cmd, capture=False):
    try:
        if capture:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        else:
            subprocess.run(cmd, timeout=60)
            return None
    except Exception as e:
        print(f"  {RED}Error: {e}{RESET}")
        return None


def _pause():
    input(f"\n  {YELLOW}Press Enter to continue...{RESET}")


def menu_install():
    print(f"\n{CYAN}{BOLD}  Install Copify{RESET}")
    print("  " + "-" * 40)
    print("  This will set up Copify on this system.")
    print("  Requirements: Python 3.12+, pip, virtualenv")
    confirm = input(f"  {YELLOW}Proceed? (y/N): {RESET}").strip().lower()
    if confirm != "y":
        print("  Cancelled.")
        return
    app_dir = Path.cwd()
    if not (app_dir / "requirements.txt").exists():
        print(f"  {RED}requirements.txt not found. Run from project directory.{RESET}")
        _pause()
        return
    # Create venv
    venv = app_dir / ".venv"
    if not venv.exists():
        print("  Creating virtual environment...")
        _run_cmd([sys.executable, "-m", "venv", str(venv)])
    # Install deps
    print("  Installing dependencies...")
    pip = venv / "Scripts" / "pip.exe" if os.name == "nt" else venv / "bin" / "pip"
    _run_cmd([str(pip), "install", "-r", "requirements.txt"])
    # Init DB
    print("  Initializing database...")
    python = venv / "Scripts" / "python.exe" if os.name == "nt" else venv / "bin" / "python"
    os.environ["ALLOW_SCHEMA_UPGRADE"] = "1"
    _run_cmd([str(python), "run.py", "--init-db"])
    os.environ.pop("ALLOW_SCHEMA_UPGRADE", None)
    print(f"  {GREEN}Installation complete!{RESET}")
    _pause()


def menu_config():
    print(f"\n{CYAN}{BOLD}  Configuration{RESET}")
    print("  " + "-" * 40)
    app_dir = _find_app_dir()
    if not app_dir:
        print(f"  {RED}Copify not found.{RESET}")
        _pause()
        return
    env_file = app_dir / ".env"
    if env_file.exists():
        print(f"  Config file: {env_file}")
        print("  Current settings:")
        for line in env_file.read_text().splitlines():
            if "=" in line and not line.strip().startswith("#"):
                key = line.split("=", 1)[0]
                print(f"    {key}=***")
    else:
        print("  No .env file found.")
    _pause()


def menu_services():
    print(f"\n{CYAN}{BOLD}  Service Management{RESET}")
    print("  " + "-" * 40)
    print("  1. Start application")
    print("  2. Stop application")
    print("  3. Restart application")
    print("  4. Status")
    print("  0. Back")
    choice = input("  Choice: ").strip()
    if choice == "1":
        app_dir = _find_app_dir()
        if app_dir:
            python = app_dir / ".venv" / "bin" / "python" if os.name != "nt" else app_dir / ".venv" / "Scripts" / "python.exe"
            if python.exists():
                print("  Starting Copify...")
                subprocess.Popen([str(python), "run.py"], cwd=str(app_dir))
                print(f"  {GREEN}Started.{RESET}")
            else:
                print(f"  {RED}Python not found in venv.{RESET}")
    elif choice == "2":
        print("  Stopping Copify...")
        _run_cmd(["pkill", "-f", "run.py"]) if os.name != "nt" else _run_cmd(["taskkill", "/F", "/IM", "python.exe"])
    elif choice == "3":
        print("  Restarting...")
        _run_cmd(["pkill", "-f", "run.py"]) if os.name != "nt" else None
        import time
        time.sleep(2)
        app_dir = _find_app_dir()
        if app_dir:
            python = app_dir / ".venv" / "bin" / "python" if os.name != "nt" else app_dir / ".venv" / "Scripts" / "python.exe"
            if python.exists():
                subprocess.Popen([str(python), "run.py"], cwd=str(app_dir))
                print(f"  {GREEN}Restarted.{RESET}")
    elif choice == "4":
        print("  Checking status...")
        _run_cmd(["pgrep", "-f", "run.py"]) if os.name != "nt" else _run_cmd(["tasklist", "/FI", "IMAGENAME eq python.exe"])
    _pause()


def menu_logs():
    print(f"\n{CYAN}{BOLD}  Logs & Diagnostics{RESET}")
    print("  " + "-" * 40)
    app_dir = _find_app_dir()
    if not app_dir:
        print(f"  {RED}Copify not found.{RESET}")
        _pause()
        return
    log_file = app_dir / "data" / "copier.log"
    if log_file.exists():
        print(f"  Log file: {log_file}")
        lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
        for line in lines[-30:]:
            print(f"  {line}")
    else:
        print("  No log file found.")
    _pause()


def menu_backup():
    print(f"\n{CYAN}{BOLD}  Backup & Restore{RESET}")
    print("  " + "-" * 40)
    app_dir = _find_app_dir()
    if not app_dir:
        print(f"  {RED}Copify not found.{RESET}")
        _pause()
        return
    data_dir = app_dir / "data"
    if data_dir.exists():
        import datetime
        backup_name = f"backup-{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}"
        backup_path = app_dir / backup_name
        print(f"  Creating backup at {backup_path}...")
        shutil.copytree(data_dir, backup_path)
        print(f"  {GREEN}Backup created: {backup_path}{RESET}")
    else:
        print(f"  {RED}Data directory not found.{RESET}")
    _pause()


def menu_update():
    print(f"\n{CYAN}{BOLD}  Update & Maintenance{RESET}")
    print("  " + "-" * 40)
    print("  1. Check for updates (git pull)")
    print("  2. Apply database migrations")
    print("  0. Back")
    choice = input("  Choice: ").strip()
    app_dir = _find_app_dir()
    if not app_dir:
        print(f"  {RED}Copify not found.{RESET}")
        _pause()
        return
    if choice == "1":
        print("  Pulling latest changes...")
        _run_cmd(["git", "-C", str(app_dir), "pull"])
    elif choice == "2":
        python = app_dir / ".venv" / "bin" / "python" if os.name != "nt" else app_dir / ".venv" / "Scripts" / "python.exe"
        if python.exists():
            os.environ["ALLOW_SCHEMA_UPGRADE"] = "1"
            _run_cmd([str(python), "-m", "alembic", "upgrade", "head"], capture=False)
            os.environ.pop("ALLOW_SCHEMA_UPGRADE", None)
    _pause()


def menu_uninstall():
    print(f"\n{CYAN}{BOLD}  Uninstall{RESET}")
    print("  " + "-" * 40)
    print(f"  {RED}WARNING: This may remove application files.{RESET}")
    confirm = input(f"  {YELLOW}Type 'REMOVE' to confirm: {RESET}").strip()
    if confirm != "REMOVE":
        print("  Cancelled.")
        _pause()
        return
    print("  Uninstall not fully automated. Please remove files manually.")
    _pause()


def main_menu():
    while True:
        _clear()
        _print_header()
        _system_overview()
        print(f"\n{CYAN}{BOLD}  Main Menu{RESET}")
        print("  " + "-" * 40)
        print("  1. Install Copify")
        print("  2. Configuration")
        print("  3. Service Management")
        print("  4. Logs & Diagnostics")
        print("  5. Backup & Restore")
        print("  6. Update & Maintenance")
        print("  7. Uninstall")
        print("  8. Exit")
        choice = input(f"\n  {BOLD}Choice: {RESET}").strip()
        if choice == "1":
            menu_install()
        elif choice == "2":
            menu_config()
        elif choice == "3":
            menu_services()
        elif choice == "4":
            menu_logs()
        elif choice == "5":
            menu_backup()
        elif choice == "6":
            menu_update()
        elif choice == "7":
            menu_uninstall()
        elif choice == "8":
            print(f"\n  {GREEN}Goodbye!{RESET}\n")
            break
        else:
            print(f"  {RED}Invalid choice.{RESET}")


def main():
    if len(sys.argv) > 1:
        cmd = sys.argv[1].lower()
        if cmd == "help":
            print(f"Copify Terminal Manager v{VERSION}")
            print("Usage: copify [command]")
            print("Commands: help, version, status, logs, restart, update, backup, setup")
            return
        elif cmd == "version":
            print(f"Copify v{VERSION}")
            return
        elif cmd == "status":
            _system_overview()
            return
        elif cmd == "logs":
            menu_logs()
            return
        elif cmd == "restart":
            menu_services()
            return
        elif cmd == "update":
            menu_update()
            return
        elif cmd == "backup":
            menu_backup()
            return
        elif cmd == "setup":
            menu_install()
            return
    main_menu()


if __name__ == "__main__":
    main()