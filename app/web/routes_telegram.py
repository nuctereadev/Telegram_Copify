"""Telegram account connection flow (MTProto): phone -> code -> 2FA."""
from __future__ import annotations

import logging

from flask import Blueprint, redirect, render_template, url_for
from app.web.flash_i18n import flash  # localized replacement for flask.flash
from flask_login import login_required

from app.events import emit
from app.runtime import app as runtime
from app.security_utils import log_sensitive_error, public_error
from app.web.forms import TelegramCodeForm, TelegramPhoneForm

logger = logging.getLogger(__name__)

bp = Blueprint("telegram", __name__)


@bp.route("/telegram")
@login_required
def telegram_status():
    manager = runtime.telethon
    # Visiting this page also gives the client a chance to (re)start when the
    # app runs without workers or after a failed startup attempt.
    try:
        manager.ensure_connected()
    except Exception:
        logger.exception("telethon ensure_connected failed on status page")
    # A status probe must never break the page: Telethon can raise auth/session
    # errors (e.g. AuthKeyDuplicatedError) even when ensure_connected() passed.
    status_error = manager.last_connect_error
    me = None
    if manager.configured:
        try:
            me = manager.get_me()
        except Exception as exc:
            message, reference = public_error("Telegram status check")
            log_sensitive_error(logger, "telegram_status_get_me", exc, reference)
            status_error = status_error or message
    # Raw provider errors can contain phone numbers or internal details. Keep
    # them in server logs; the UI only needs a safe status hint.
    safe_last_error = (
        "Connection details are available in server logs." if status_error else None
    )
    return render_template(
        "telegram.html",
        configured=manager.configured,
        connection=manager.connection_status,
        authorized=me is not None,
        me=me,
        last_error=safe_last_error,
        phone_form=TelegramPhoneForm(),
        code_form=TelegramCodeForm(),
    )


@bp.route("/telegram/connect", methods=["POST"])
@login_required
def telegram_connect():
    form = TelegramPhoneForm()
    manager = runtime.telethon
    if not manager.configured:
        flash("Telethon is not configured: set API_ID and API_HASH in .env and restart.", "error")
        return redirect(url_for("telegram.telegram_status"))
    if not form.validate_on_submit():
        flash("Invalid phone number.", "error")
        return redirect(url_for("telegram.telegram_status"))
    # An invalid/duplicated auth key disables retries; the only way to request
    # a fresh code is to drop that stale session first.
    try:
        if manager.connection_status == "auth_failed":
            manager.reset_session()
        else:
            manager.ensure_connected()
    except Exception as exc:
        message, reference = public_error("Telegram session reset")
        log_sensitive_error(logger, "telegram_connect_reset", exc, reference)
        flash(message, "error")
        return redirect(url_for("telegram.telegram_status"))
    if manager.connection_status != "connected":
        message, reference = public_error("Telegram connection check")
        log_sensitive_error(
            logger, "telegram_connect_not_connected", RuntimeError(manager.last_connect_error or "disconnected"), reference
        )
        flash(message, "error")
        return redirect(url_for("telegram.telegram_status"))
    try:
        manager.send_code(form.phone.data.strip())
        flash("Login code sent via Telegram. Enter it below.", "success")
    except Exception as exc:
        message, reference = public_error("Sending login code")
        log_sensitive_error(logger, "telegram_send_code", exc, reference)
        flash(message, "error")
    return redirect(url_for("telegram.telegram_status"))


@bp.route("/telegram/verify", methods=["POST"])
@login_required
def telegram_verify():
    form = TelegramCodeForm()
    manager = runtime.telethon
    if not form.validate_on_submit():
        flash("Invalid code.", "error")
        return redirect(url_for("telegram.telegram_status"))
    try:
        phone = (form.phone.data or "").strip()
        me = manager.sign_in(phone, form.code.data.strip(), form.password.data or None)
        emit("telegram_connected", {"username": me.get("username"), "id": me.get("id")})
        flash(
            f"Telegram account connected: {me.get('first_name') or ''} (@{me.get('username') or me.get('id')}).",
            "success",
        )
    except Exception as exc:
        message, reference = public_error("Sign-in")
        log_sensitive_error(logger, "telegram_sign_in", exc, reference)
        if "password" in str(exc).lower() or "two-step" in str(exc).lower():
            flash("This account has two-step verification. Enter the 2FA password and try again.", "error")
        else:
            flash(message, "error")
    return redirect(url_for("telegram.telegram_status"))


@bp.route("/telegram/logout", methods=["POST"])
@login_required
def telegram_logout():
    manager = runtime.telethon
    try:
        manager.log_out()
        flash("Telegram session terminated.", "success")
    except Exception as exc:
        message, reference = public_error("Telegram logout")
        log_sensitive_error(logger, "telegram_logout", exc, reference)
        flash(message, "error")
    emit("telegram_disconnected", {})
    return redirect(url_for("telegram.telegram_status"))
