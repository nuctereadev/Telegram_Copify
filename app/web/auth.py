"""Authentication: first-run setup, login, logout."""
from __future__ import annotations

import hashlib
import logging
import threading
import time

from flask import (
    Blueprint,
    flash,
    g,
    redirect,
    render_template,
    request,
    session as flask_session,
    url_for,
)
from flask_login import current_user, login_required, login_user, logout_user
from app.web.flash_i18n import flash  # localized replacement for flask.flash
from sqlalchemy.exc import IntegrityError
from werkzeug.security import check_password_hash, generate_password_hash

from app.models import Admin, Setting
from app.repositories import AdminRepository, SettingsRepository
from app.web.forms import LoginForm, SetupForm

bp = Blueprint("auth", __name__)
logger = logging.getLogger(__name__)


class LoginThrottler:
    """Small process-local throttle for online password guessing.

    A persistent, shared limiter is preferable for multi-process deployments;
    this in-memory control is appropriate for the single-process Waitress
    service and blocks both per-IP and per-username bursts.
    """

    MAX_FAILURES = 5
    WINDOW_SECONDS = 15 * 60

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._failures: dict[tuple[str, str], tuple[int, float]] = {}

    @staticmethod
    def _fingerprint(username: str) -> str:
        return hashlib.sha256(username.strip().lower().encode("utf-8")).hexdigest()[:12]

    def _keys(self, ip: str, username: str) -> tuple[tuple[str, str], tuple[str, str]]:
        return ("ip", ip), ("user", self._fingerprint(username))

    def _is_locked(self, key: tuple[str, str], now: float) -> bool:
        state = self._failures.get(key)
        if state is None:
            return False
        count, started = state
        if now - started >= self.WINDOW_SECONDS:
            self._failures.pop(key, None)
            return False
        return count >= self.MAX_FAILURES

    def is_locked(self, ip: str, username: str) -> bool:
        now = time.monotonic()
        with self._lock:
            return any(self._is_locked(key, now) for key in self._keys(ip, username))

    def record_failure(self, ip: str, username: str) -> None:
        now = time.monotonic()
        with self._lock:
            for key in self._keys(ip, username):
                count, started = self._failures.get(key, (0, now))
                if now - started >= self.WINDOW_SECONDS:
                    count, started = 0, now
                self._failures[key] = (count + 1, started)

    def clear(self, ip: str, username: str) -> None:
        with self._lock:
            for key in self._keys(ip, username):
                self._failures.pop(key, None)

    def reset(self) -> None:
        with self._lock:
            self._failures.clear()


login_throttler = LoginThrottler()


@bp.route("/setup", methods=["GET", "POST"])
def setup():
    with g.session as db:
        if AdminRepository(db).count() > 0:
            return redirect(url_for("auth.login"))
        form = SetupForm()
        if form.validate_on_submit():
            try:
                # A unique setup-claim row makes concurrent first-admin
                # requests deterministic: only one transaction can win.
                with db.begin_nested():
                    db.add(Setting(key="setup.claimed", value_json="true"))
                    db.flush()
            except IntegrityError:
                db.rollback()
                return redirect(url_for("auth.login"))
            db.add(
                Admin(
                    username=form.username.data.strip(),
                    password_hash=generate_password_hash(form.password.data),
                )
            )
            SettingsRepository(db).seed_defaults()
            db.commit()
        else:
            return render_template("setup.html", form=form)
    flash("Administrator account created. You can now log in.", "success")
    return redirect(url_for("auth.login"))


@bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("main.dashboard"))
    form = LoginForm()
    ip = request.remote_addr or "unknown"
    username = form.username.data.strip() if form.username.data else ""
    if request.method == "POST" and login_throttler.is_locked(ip, username):
        flash("Too many failed attempts. Try again later.", "error")
        return render_template("login.html", form=form), 429
    if form.validate_on_submit():
        with g.session as db:
            admin = AdminRepository(db).find_by_username(username)
            valid = admin is not None and check_password_hash(admin.password_hash, form.password.data)
        if valid:
            login_throttler.clear(ip, username)
            # Rotate the pre-login session (including its CSRF token) and make
            # the configured 12-hour lifetime effective.
            flask_session.clear()
            flask_session.permanent = True
            login_user(admin, remember=bool(form.remember.data))
            next_url = request.args.get("next")
            if next_url and next_url.startswith("/") and not next_url.startswith("//"):
                return redirect(next_url)
            return redirect(url_for("main.dashboard"))
        login_throttler.record_failure(ip, username)
        logger.warning("failed admin login from ip=%s user_fp=%s", ip, LoginThrottler._fingerprint(username))
        flash("Invalid username or password.", "error")
    return render_template("login.html", form=form)


@bp.route("/logout", methods=["POST"])
@login_required
def logout():
    logout_user()
    flask_session.clear()
    flash("Logged out.", "success")
    return redirect(url_for("auth.login"))
