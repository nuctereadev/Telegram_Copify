"""Configuration routes: advertisement detection, filters, replacement, settings, logs."""
from __future__ import annotations

import json
from types import SimpleNamespace

from flask import Blueprint, g, redirect, render_template, request, url_for
from app.web.flash_i18n import flash  # localized replacement for flask.flash
from flask_login import current_user
from flask_login import login_required
from sqlalchemy import select

from app.config import config as app_config
from app.events import emit
from app.models import (
    AdKeyword,
    ApiError,
    Destination,
    DomainListEntry,
    FilterRule,
    ReplacementRule,
    Route,
    Source,
    UsernameListEntry,
)
from app.processing.filters import rule_from_payload
from app.processing.text_replacement import (
    TextRule,
    apply_text_rules,
    rule_from_model,
    validate_rule,
)
from app.repositories import (
    ApiErrorRepository,
    AuditRepository,
    PublishingLogRepository,
    ReplacementRuleRepository,
    SettingsRepository,
)
from app.security_utils import redact_url
from app.runtime import app as runtime
from app.web.forms import (
    DomainForm,
    FilterForm,
    KeywordForm,
    ReplacementForm,
    ReplacementPreviewForm,
    SettingsForm,
    ThresholdsForm,
    UsernameForm,
)

bp = Blueprint("config", __name__)


# ----------------------------------------------------------------------- ads
@bp.route("/ads")
@login_required
def ads():
    with g.session as session:
        settings = SettingsRepository(session)
        keywords = session.scalars(select(AdKeyword).order_by(AdKeyword.kind, AdKeyword.keyword)).all()
        domains_whitelist = session.scalars(
            select(DomainListEntry).where(DomainListEntry.list_type == "whitelist").order_by(DomainListEntry.domain)
        ).all()
        domains_blacklist = session.scalars(
            select(DomainListEntry).where(DomainListEntry.list_type == "blacklist").order_by(DomainListEntry.domain)
        ).all()
        usernames_whitelist = session.scalars(
            select(UsernameListEntry).where(UsernameListEntry.list_type == "whitelist").order_by(UsernameListEntry.username)
        ).all()
        usernames_blacklist = session.scalars(
            select(UsernameListEntry).where(UsernameListEntry.list_type == "blacklist").order_by(UsernameListEntry.username)
        ).all()
        thresholds = settings.get("ad.thresholds", {"review": 35, "reject": 60})
        weights = settings.get("ad.score_weights", {})
    return render_template(
        "ads.html",
        keywords=keywords,
        domains_whitelist=domains_whitelist,
        domains_blacklist=domains_blacklist,
        usernames_whitelist=usernames_whitelist,
        usernames_blacklist=usernames_blacklist,
        thresholds=thresholds,
        weights=weights,
        keyword_form=KeywordForm(),
        domain_form=DomainForm(),
        username_form=UsernameForm(),
        thresholds_form=ThresholdsForm(data={"review": thresholds.get("review", 35), "reject": thresholds.get("reject", 60)}),
    )


@bp.route("/ads/keywords/add", methods=["POST"])
@login_required
def ads_keyword_add():
    form = KeywordForm()
    if not form.validate_on_submit():
        flash("Invalid keyword.", "error")
        return redirect(url_for("config.ads"))
    with g.session as session:
        exists = session.scalar(select(AdKeyword).where(AdKeyword.keyword == form.keyword.data.strip()))
        if exists is None:
            session.add(
                AdKeyword(
                    keyword=form.keyword.data.strip(),
                    kind=form.kind.data,
                    weight=form.weight.data,
                    is_active=True,
                )
            )
            session.commit()
            flash("Keyword added.", "success")
        else:
            session.rollback()
            flash("Keyword already exists.", "error")
    return redirect(url_for("config.ads"))


@bp.route("/ads/keywords/<int:keyword_id>/toggle", methods=["POST"])
@login_required
def ads_keyword_toggle(keyword_id: int):
    with g.session as session:
        entry = session.get(AdKeyword, keyword_id)
        if entry is not None:
            entry.is_active = not entry.is_active
            session.commit()
    return redirect(url_for("config.ads"))


@bp.route("/ads/keywords/<int:keyword_id>/delete", methods=["POST"])
@login_required
def ads_keyword_delete(keyword_id: int):
    with g.session as session:
        entry = session.get(AdKeyword, keyword_id)
        if entry is not None:
            session.delete(entry)
            session.commit()
    return redirect(url_for("config.ads"))


@bp.route("/ads/domains/add", methods=["POST"])
@login_required
def ads_domain_add():
    form = DomainForm()
    if not form.validate_on_submit():
        flash("Invalid domain.", "error")
        return redirect(url_for("config.ads"))
    domain = form.domain.data.strip().lower().replace("https://", "").replace("http://", "").split("/")[0]
    with g.session as session:
        exists = session.scalar(
            select(DomainListEntry).where(DomainListEntry.domain == domain, DomainListEntry.list_type == form.list_type.data)
        )
        if exists is None:
            session.add(DomainListEntry(domain=domain, list_type=form.list_type.data, is_active=True))
            session.commit()
            flash("Domain added.", "success")
        else:
            session.rollback()
            flash("Domain already in this list.", "error")
    return redirect(url_for("config.ads"))


@bp.route("/ads/domains/<int:entry_id>/toggle", methods=["POST"])
@login_required
def ads_domain_toggle(entry_id: int):
    with g.session as session:
        entry = session.get(DomainListEntry, entry_id)
        if entry is not None:
            entry.is_active = not entry.is_active
            session.commit()
    return redirect(url_for("config.ads"))


@bp.route("/ads/domains/<int:entry_id>/delete", methods=["POST"])
@login_required
def ads_domain_delete(entry_id: int):
    with g.session as session:
        entry = session.get(DomainListEntry, entry_id)
        if entry is not None:
            session.delete(entry)
            session.commit()
    return redirect(url_for("config.ads"))


@bp.route("/ads/usernames/add", methods=["POST"])
@login_required
def ads_username_add():
    form = UsernameForm()
    if not form.validate_on_submit():
        flash("Invalid username.", "error")
        return redirect(url_for("config.ads"))
    username = form.username.data.strip().lstrip("@")
    with g.session as session:
        exists = session.scalar(
            select(UsernameListEntry).where(
                UsernameListEntry.username == username, UsernameListEntry.list_type == form.list_type.data
            )
        )
        if exists is None:
            session.add(UsernameListEntry(username=username, list_type=form.list_type.data, is_active=True))
            session.commit()
            flash("Username added.", "success")
        else:
            session.rollback()
            flash("Username already in this list.", "error")
    return redirect(url_for("config.ads"))


@bp.route("/ads/usernames/<int:entry_id>/toggle", methods=["POST"])
@login_required
def ads_username_toggle(entry_id: int):
    with g.session as session:
        entry = session.get(UsernameListEntry, entry_id)
        if entry is not None:
            entry.is_active = not entry.is_active
            session.commit()
    return redirect(url_for("config.ads"))


@bp.route("/ads/usernames/<int:entry_id>/delete", methods=["POST"])
@login_required
def ads_username_delete(entry_id: int):
    with g.session as session:
        entry = session.get(UsernameListEntry, entry_id)
        if entry is not None:
            session.delete(entry)
            session.commit()
    return redirect(url_for("config.ads"))


@bp.route("/ads/thresholds", methods=["POST"])
@login_required
def ads_thresholds():
    form = ThresholdsForm()
    if not form.validate_on_submit():
        flash("Invalid thresholds.", "error")
        return redirect(url_for("config.ads"))
    if form.review.data > form.reject.data:
        flash("Review threshold must be <= reject threshold.", "error")
        return redirect(url_for("config.ads"))
    with g.session as session:
        SettingsRepository(session).set("ad.thresholds", {"review": form.review.data, "reject": form.reject.data})
        session.commit()
    flash("Thresholds updated.", "success")
    return redirect(url_for("config.ads"))


# ------------------------------------------------------------------- filters
@bp.route("/filters")
@login_required
def filters():
    from app.models import Destination, Source

    with g.session as session:
        all_rules = session.scalars(select(FilterRule).order_by(FilterRule.id.desc())).all()
        sources = session.scalars(select(Source).order_by(Source.id)).all()
        destinations = session.scalars(select(Destination).order_by(Destination.id)).all()
        routes = session.scalars(select(Route).order_by(Route.id)).all()
    return render_template(
        "filters.html", rules=all_rules, sources=sources, destinations=destinations, routes=routes, form=FilterForm()
    )


def _parse_rule_value(rule_type: str, raw: str) -> object:
    items = [item.strip() for item in raw.split(",") if item.strip()]
    key_map = {
        "keyword_blacklist": "keywords",
        "keyword_redact": "keywords",
        "keyword_whitelist": "keywords",
        "media_type": "kinds",
        "url_contains": "urls",
        "username_contains": "usernames",
    }
    if rule_type in key_map:
        return {key_map[rule_type]: items}
    if rule_type in ("min_text_length", "max_text_length"):
        return {"length": int(raw)}
    return {"value": raw}


@bp.route("/filters/add", methods=["POST"])
@login_required
def filters_add():
    form = FilterForm()
    if not form.validate_on_submit():
        flash("Invalid rule.", "error")
        return redirect(url_for("config.filters"))
    if form.rule_type.data == "keyword_redact" and form.scope.data not in ("global", "source"):
        flash("Keyword removal works for global or source scope only.", "error")
        return redirect(url_for("config.filters"))
    scope_id = int(form.scope_id.data) if form.scope_id.data else None
    try:
        value = _parse_rule_value(form.rule_type.data, form.value.data)
    except ValueError:
        flash("Value must be a number for length rules.", "error")
        return redirect(url_for("config.filters"))
    with g.session as session:
        session.add(FilterRule(**rule_from_payload(form.scope.data, scope_id, form.rule_type.data, value)))
        session.commit()
    flash("Filter rule added.", "success")
    return redirect(url_for("config.filters"))


@bp.route("/filters/<int:rule_id>/toggle", methods=["POST"])
@login_required
def filters_toggle(rule_id: int):
    with g.session as session:
        rule = session.get(FilterRule, rule_id)
        if rule is not None:
            rule.is_active = not rule.is_active
            session.commit()
    return redirect(url_for("config.filters"))


@bp.route("/filters/<int:rule_id>/delete", methods=["POST"])
@login_required
def filters_delete(rule_id: int):
    with g.session as session:
        rule = session.get(FilterRule, rule_id)
        if rule is not None:
            session.delete(rule)
            session.commit()
    return redirect(url_for("config.filters"))


# -------------------------------------------------------------- replacement
def _replacement_page_data() -> dict:
    """Shared lookup data for the replacement page and its preview."""
    with g.session as session:
        return {
            "rules": session.scalars(
                select(ReplacementRule).order_by(ReplacementRule.priority, ReplacementRule.id)
            ).all(),
            "routes": session.scalars(select(Route).order_by(Route.id)).all(),
            "sources": session.scalars(select(Source).order_by(Source.id)).all(),
            "destinations": session.scalars(select(Destination).order_by(Destination.id)).all(),
        }


def _parse_scope_id(scope: str, raw: str | None) -> tuple[int | None, str | None]:
    raw = (raw or "").strip()
    if scope == "global":
        if raw:
            return None, "Global rules must not have a scope ID."
        return None, None
    if not raw.isdigit():
        return None, f"{scope.capitalize()} scope requires a numeric scope ID."
    return int(raw), None


def _rule_form_data(row: ReplacementRule) -> dict:
    return {
        "name": row.name or "",
        "scope": row.scope or "global",
        "scope_id": row.scope_id if row.scope_id is not None else "",
        "operation": row.operation or "replace",
        "match_type": row.match_type or "identifier",
        "source_identifier": row.source_identifier or "",
        "destination_identifier": row.destination_identifier or "",
        "section_start": row.section_start or "",
        "section_end": row.section_end or "",
        "priority": row.priority or 0,
        "case_sensitive": bool(row.case_sensitive),
        "is_active": bool(row.is_active),
    }


def _rule_values(form: ReplacementForm, scope_id: int | None) -> dict:
    operation = form.operation.data
    match_type = "section" if operation == "delete_section" else form.match_type.data
    return {
        "name": (form.name.data or "").strip(),
        "scope": form.scope.data,
        "scope_id": scope_id,
        "operation": operation,
        "match_type": match_type,
        "source_identifier": (form.source_identifier.data or "").strip(),
        "destination_identifier": (form.destination_identifier.data or "").strip(),
        "section_start": (form.section_start.data or "").strip() or None,
        "section_end": (form.section_end.data or "").strip() or None,
        "priority": int(form.priority.data or 0),
        "case_sensitive": bool(form.case_sensitive.data),
        "is_active": bool(form.is_active.data),
    }


def _rule_from_form(form: ReplacementForm, rule_id: int | None = None) -> TextRule:
    operation = form.operation.data
    match_type = "section" if operation == "delete_section" else form.match_type.data
    return TextRule(
        id=rule_id,
        name=(form.name.data or "").strip(),
        operation=operation,
        match_type=match_type,
        source=(form.source_identifier.data or "").strip(),
        replacement=(form.destination_identifier.data or "").strip(),
        priority=int(form.priority.data or 0),
        case_sensitive=bool(form.case_sensitive.data),
        section_start=(form.section_start.data or "").strip() or None,
        section_end=(form.section_end.data or "").strip() or None,
    )


def _rule_validation_error(rule: TextRule) -> str | None:
    if rule.match_type == "section" and rule.operation != "delete_section":
        return "Section boundaries are only valid with the Delete section operation."
    return validate_rule(rule)


@bp.route("/replacement")
@login_required
def replacement():
    edit_id = request.args.get("edit", type=int)
    editing_rule = None
    form = ReplacementForm()
    if edit_id is not None:
        with g.session as session:
            editing_rule = session.get(ReplacementRule, edit_id)
            if editing_rule is not None:
                form = ReplacementForm(data=_rule_form_data(editing_rule))
            else:
                flash("Replacement rule not found.", "error")
    preview_form = ReplacementPreviewForm(
        data={"text": "متن نمونه: @OldChannel سلام 😀\nhttps://t.me/OldChannel"}
    )
    return render_template(
        "replacement.html",
        form=form,
        preview_form=preview_form,
        editing_rule=editing_rule,
        preview_before=None,
        preview_result=None,
        **_replacement_page_data(),
    )


@bp.route("/replacement/preview", methods=["POST"])
@login_required
def replacement_preview():
    form = ReplacementPreviewForm()
    page_data = _replacement_page_data()
    if not form.validate_on_submit():
        flash("Invalid preview input.", "error")
        return render_template(
            "replacement.html",
            form=ReplacementForm(),
            preview_form=form,
            editing_rule=None,
            preview_before=None,
            preview_result=None,
            **page_data,
        )
    scope_id, error = _parse_scope_id(form.scope.data, form.scope_id.data)
    if error:
        flash(error, "error")
        return render_template(
            "replacement.html",
            form=ReplacementForm(),
            preview_form=form,
            editing_rule=None,
            preview_before=None,
            preview_result=None,
            **page_data,
        )
    entities = None
    raw_entities = (form.entities_json.data or "").strip()
    if raw_entities:
        try:
            entities = json.loads(raw_entities)
            if not isinstance(entities, list):
                raise ValueError("expected a JSON array")
            for item in entities:
                if not isinstance(item, dict):
                    raise ValueError("entities must be objects")
                offset = int(item.get("offset", 0))
                length = int(item.get("length", 0))
                if offset < 0 or length < 0:
                    raise ValueError("offsets and lengths must be non-negative")
        except (ValueError, TypeError):
            flash("Entities JSON must be an array of entities with numeric offsets.", "error")
            return render_template(
                "replacement.html",
                form=ReplacementForm(),
                preview_form=form,
                editing_rule=None,
                preview_before=None,
                preview_result=None,
                **page_data,
            )
    with g.session as session:
        rows = ReplacementRuleRepository(session).active_for_scope(form.scope.data, scope_id)
    result = apply_text_rules(form.text.data, entities, [rule_from_model(row) for row in rows])
    return render_template(
        "replacement.html",
        form=ReplacementForm(),
        preview_form=form,
        editing_rule=None,
        preview_before=form.text.data,
        preview_result=result,
        preview_scope=f"{form.scope.data}{f' #{scope_id}' if scope_id is not None else ''}",
        **page_data,
    )


@bp.route("/replacement/add", methods=["POST"])
@login_required
def replacement_add():
    form = ReplacementForm()
    if not form.validate_on_submit():
        flash("Invalid replacement rule.", "error")
        return redirect(url_for("config.replacement"))
    scope_id, error = _parse_scope_id(form.scope.data, form.scope_id.data)
    if error:
        flash(error, "error")
        return redirect(url_for("config.replacement"))
    validation_error = _rule_validation_error(_rule_from_form(form))
    if validation_error:
        flash(f"Invalid replacement rule: {validation_error}", "error")
        return redirect(url_for("config.replacement"))
    with g.session as session:
        session.add(ReplacementRule(**_rule_values(form, scope_id)))
        session.commit()
    flash("Replacement rule added.", "success")
    return redirect(url_for("config.replacement"))


@bp.route("/replacement/<int:rule_id>/edit", methods=["POST"])
@login_required
def replacement_edit(rule_id: int):
    form = ReplacementForm()
    if not form.validate_on_submit():
        flash("Invalid replacement rule.", "error")
        return redirect(url_for("config.replacement"))
    scope_id, error = _parse_scope_id(form.scope.data, form.scope_id.data)
    if error:
        flash(error, "error")
        return redirect(url_for("config.replacement"))
    validation_error = _rule_validation_error(_rule_from_form(form, rule_id))
    if validation_error:
        flash(f"Invalid replacement rule: {validation_error}", "error")
        return redirect(url_for("config.replacement"))
    with g.session as session:
        row = session.get(ReplacementRule, rule_id)
        if row is None:
            flash("Replacement rule not found.", "error")
            return redirect(url_for("config.replacement"))
        for key, value in _rule_values(form, scope_id).items():
            setattr(row, key, value)
        session.commit()
    flash("Replacement rule updated.", "success")
    return redirect(url_for("config.replacement"))


@bp.route("/replacement/<int:rule_id>/toggle", methods=["POST"])
@login_required
def replacement_toggle(rule_id: int):
    with g.session as session:
        rule = session.get(ReplacementRule, rule_id)
        if rule is not None:
            rule.is_active = not rule.is_active
            session.commit()
    return redirect(url_for("config.replacement"))


@bp.route("/replacement/<int:rule_id>/delete", methods=["POST"])
@login_required
def replacement_delete(rule_id: int):
    with g.session as session:
        rule = session.get(ReplacementRule, rule_id)
        if rule is not None:
            session.delete(rule)
            session.commit()
    return redirect(url_for("config.replacement"))


# ----------------------------------------------------------------- settings
@bp.route("/settings")
@login_required
def settings():
    with g.session as session:
        repo = SettingsRepository(session)
        global_rate = repo.get("queue.global_rate_limit", {"max_posts": 60, "window_seconds": 3600})
        data = {
            "footer_template": repo.get("footer.global_template", ""),
            "publisher_strategy": repo.get("publisher.strategy", "copy"),
            "global_rate_max": global_rate.get("max_posts", 60),
            "global_rate_window": global_rate.get("window_seconds", 3600),
            "max_attempts": repo.get("queue.max_attempts", 5),
            "cross_source_dedupe": repo.get("dedupe.cross_source", False),
            "smart_dedupe": repo.get("dedupe.smart_enabled", True),
            "publishing_enabled": repo.get("queue.publishing_enabled", True),
            "strip_links": repo.get("processing.strip_links", False),
        }
    form = SettingsForm(data=data)
    safe_config = SimpleNamespace(
        database_url=redact_url(app_config.database_url),
        data_dir=app_config.data_dir,
        web_host=app_config.web_host,
        web_port=app_config.web_port,
    )
    return render_template(
        "settings.html",
        form=form,
        app_config=safe_config,
        telegram_connected=runtime.telethon.connection_status,
        telegram_authorized=runtime.telethon.is_authorized() if runtime.telethon.configured else False,
        bot_configured=runtime.bot_api is not None,
    )


@bp.route("/settings/save", methods=["POST"])
@login_required
def settings_save():
    form = SettingsForm()
    if not form.validate_on_submit():
        flash("Invalid settings.", "error")
        return redirect(url_for("config.settings"))
    with g.session as session:
        repo = SettingsRepository(session)
        repo.set("footer.global_template", form.footer_template.data or "")
        repo.set("publisher.strategy", form.publisher_strategy.data)
        repo.set(
            "queue.global_rate_limit",
            {"max_posts": form.global_rate_max.data, "window_seconds": form.global_rate_window.data},
        )
        repo.set("queue.max_attempts", form.max_attempts.data)
        repo.set("dedupe.cross_source", bool(form.cross_source_dedupe.data))
        repo.set("dedupe.smart_enabled", bool(form.smart_dedupe.data))
        repo.set("queue.publishing_enabled", bool(form.publishing_enabled.data))
        repo.set("processing.strip_links", bool(form.strip_links.data))
        AuditRepository(session).log("settings_update", actor=current_user.username, target_type="settings", details={"publishing_enabled": bool(form.publishing_enabled.data)})
        session.commit()
    emit("settings_updated", {"publishing_enabled": bool(form.publishing_enabled.data)})
    flash("Settings saved.", "success")
    return redirect(url_for("config.settings"))


# ---------------------------------------------------------------------- logs
@bp.route("/logs")
@login_required
def logs():
    with g.session as session:
        api_errors = ApiErrorRepository(session).recent(50)
        publishing = PublishingLogRepository(session).recent(50)
    log_tail: list[str] = []
    log_file = app_config.log_file
    if log_file and log_file.exists():
        try:
            lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
            log_tail = lines[-100:]
        except OSError:
            log_tail = []
    return render_template("logs.html", api_errors=api_errors, publishing=publishing, log_tail=log_tail)


@bp.route("/logs/clear-errors", methods=["POST"])
@login_required
def logs_clear_errors():
    with g.session as session:
        for error in session.scalars(select(ApiError)).all():
            session.delete(error)
        session.commit()
    flash("Error log cleared.", "success")
    return redirect(url_for("config.logs"))
