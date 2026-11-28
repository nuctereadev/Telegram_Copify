"""Flask application factory for the administration panel."""
from __future__ import annotations

import logging
from datetime import timedelta

from flask import Flask, g, jsonify, redirect, request, url_for
from flask_login import LoginManager, current_user
from flask_wtf import CSRFProtect

from app.config import config
from app.db import SessionLocal
from app.models import Admin
from app.repositories import AdminRepository
from app.security_utils import redact_text

logger = logging.getLogger(__name__)

login_manager = LoginManager()
csrf = CSRFProtect()


@login_manager.user_loader
def load_user(user_id: str):
    with SessionLocal() as session:
        return session.get(Admin, int(user_id))


@login_manager.unauthorized_handler
def unauthorized():
    if request.path.startswith("/api/"):
        return jsonify({"error": "unauthorized"}), 401
    return redirect(url_for("auth.login", next=request.path))


def create_app() -> Flask:
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=config.secret_key,
        WTF_CSRF_SECRET_KEY=config.csrf_secret_key,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=config.secure_cookies,
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
        REMEMBER_COOKIE_HTTPONLY=True,
        REMEMBER_COOKIE_SAMESITE="Lax",
        REMEMBER_COOKIE_SECURE=config.secure_cookies,
        REMEMBER_COOKIE_DURATION=timedelta(hours=12),
        MAX_CONTENT_LENGTH=2 * 1024 * 1024,
    )
    login_manager.session_protection = "strong"

    login_manager.init_app(app)
    csrf.init_app(app)

    from app.web import auth, routes_config, routes_main, routes_telegram, events_api

    app.register_blueprint(auth.bp)
    app.register_blueprint(routes_main.bp)
    app.register_blueprint(routes_config.bp)
    app.register_blueprint(routes_telegram.bp)
    app.register_blueprint(events_api.bp)

    @app.before_request
    def _open_db_session():
        g.session = SessionLocal()

    @app.teardown_appcontext
    def _close_db_session(_exc):
        session = g.pop("session", None)
        if session is not None:
            session.close()

    @app.before_request
    def _enforce_setup():
        from flask import g as flask_g

        endpoint = request.endpoint or ""
        if endpoint.startswith("static") or endpoint in ("auth.setup", "auth.login"):
            return None
        with flask_g.session as session:
            if AdminRepository(session).count() == 0:
                return redirect(url_for("auth.setup"))
        return None

    @app.before_request
    def _set_lang():
        from flask import session

        g.lang = session.get("lang", "fa")
        if g.lang not in ("fa", "en"):
            g.lang = "fa"

    @app.context_processor
    def _inject_globals():
        from app.i18n import t as _t

        lang = getattr(g, "lang", "fa")
        return {
            "app_version": "1.0.0",
            "current_user": current_user,
            "lang": lang,
            "dir": "rtl" if lang == "fa" else "ltr",
            "t": lambda key, **kw: _t(key, lang, **kw),
            "developer_name": config.developer_name,
            "developer_github": config.developer_github,
            "developer_github_username": config.developer_github_username,
        }

    @app.after_request
    def _security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; "
            "base-uri 'self'; object-src 'none'",
        )
        return response

    @app.template_filter("status_label")
    def _status_label(value):
        """Translate technical status tokens while leaving unknown values intact."""
        from app.i18n import t as _translate

        token = str(value or "").strip()
        if not token:
            return ""
        translated = _translate("status_" + token, getattr(g, "lang", "fa"))
        return token if translated == "status_" + token else translated

    @app.template_filter("from_json")
    def _from_json(value):
        import json as _json

        if not value:
            return {}
        try:
            return _json.loads(value)
        except (ValueError, TypeError):
            return {}

    @app.template_filter("redact")
    def _redact(value):
        return redact_text(value or "")

    return app
