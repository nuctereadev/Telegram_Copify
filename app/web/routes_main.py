"""Main panel routes: dashboard, sources, destinations, routing, queue, review."""
from __future__ import annotations

import json
import logging

from flask import Blueprint, g, make_response, redirect, render_template, request, url_for
from app.web.flash_i18n import flash  # localized replacement for flask.flash
from flask_login import current_user, login_required
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app.events import emit
from app.models import (
    ActivityLog,
    AdDetection,
    Destination,
    Message,
    QueueJob,
    ReplacementRule,
    Review,
    Route,
    Source,
    utcnow,
)
from app.processing import pipeline as processing_pipeline
from app.repositories import (
    ActivityRepository,
    AuditRepository,
    DestinationRepository,
    MessageRepository,
    QueueJobRepository,
    ReplacementRuleRepository,
    ReviewRepository,
    RouteRepository,
    SourceRepository,
)
from app.runtime import app as runtime
from app.queue.worker import build_processed_text as _build_processed_text
from app.security_utils import log_sensitive_error, public_error, redact_text
from app.telegram.chat_ids import normalize_chat_id
from app.web.forms import DestinationForm, ReviewEditForm, LearnRuleForm, RouteForm, SourceForm

bp = Blueprint("main", __name__)


@bp.route("/lang/<lang>")
def set_language(lang: str):
    if lang not in ("fa", "en"):
        lang = "fa"
    from flask import session

    session["lang"] = lang
    session.permanent = True
    next_url = request.args.get("next", "")
    if not next_url.startswith("/") or next_url.startswith("//"):
        next_url = url_for("main.dashboard")
    return redirect(next_url)
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------- dashboard
@bp.route("/simulate/<int:message_id>")
@login_required
def simulate(message_id: int):
    with g.session as session:
        message = session.get(Message, message_id)
        if message is None:
            flash("Message not found.", "error")
            return redirect(url_for("main.dashboard"))
        route = session.scalars(select(Route).where(Route.source_id == message.source_id, Route.is_active.is_(True))).first()
        destination = session.get(Destination, route.destination_id) if route else None
        processed = None
        sim = processing_pipeline.simulate_message(session, message_id)
        if route and destination:
            processed = _build_processed_text(session, message, route, destination)
        return render_template(
            "simulate.html",
            message=message,
            route=route,
            destination=destination,
            processed=processed,
            sim=sim,
        )


@bp.route("/preview/<int:message_id>")
@login_required
def preview(message_id: int):
    with g.session as session:
        message = session.get(Message, message_id)
        if message is None:
            flash("Message not found.", "error")
            return redirect(url_for("main.dashboard"))
        route = session.scalars(select(Route).where(Route.source_id == message.source_id, Route.is_active.is_(True))).first()
        destination = session.get(Destination, route.destination_id) if route else None
        source = session.get(Source, message.source_id)
        processed = None
        if route and destination:
            processed = _build_processed_text(session, message, route, destination)
        return render_template(
            "preview.html",
            message=message,
            source=source,
            route=route,
            destination=destination,
            processed=processed,
        )


@bp.route("/api/health")
@login_required
def health():
    from app.runtime import app as runtime
    from app.repositories import QueueJobRepository

    with g.session as session:
        counts = QueueJobRepository(session).counts()
    return {
        "telethon": runtime.telethon.connection_status,
        "telethon_error": runtime.telethon.last_connect_error,
        "publishing_enabled": runtime.publishing_enabled,
        "workers_started": runtime._workers_started,
        "worker_threads": [t.name for t in runtime.threads if t.is_alive()],
        "queue_counts": counts,
    }


@bp.route("/channel-network")
@login_required
def channel_network():
    with g.session as session:
        sources = session.scalars(select(Source).order_by(Source.priority.desc(), Source.id)).all()
        destinations = session.scalars(select(Destination).order_by(Destination.priority.desc(), Destination.id)).all()
        routes = session.scalars(select(Route).order_by(Route.priority.desc(), Route.id)).all()
        # Suggestions
        suggestions = []
        # Source without routes
        routed_source_ids = {r.source_id for r in routes}
        for s in sources:
            if s.is_active and s.id not in routed_source_ids:
                suggestions.append(f"Source '{s.title or s.username}' is active but has no route.")
        # Destination with no routes
        routed_dest_ids = {r.destination_id for r in routes}
        for d in destinations:
            if d.is_active and d.id not in routed_dest_ids:
                suggestions.append(f"Destination '{d.name or d.chat_id}' is active but has no route.")
        # Repeated routing: same source to multiple destinations (info)
        from collections import Counter
        src_counts = Counter(r.source_id for r in routes)
        for sid, cnt in src_counts.items():
            if cnt > 3:
                suggestions.append(f"Source id {sid} has {cnt} routes; check for duplicate publishing.")
        # The template walks Route.source / Route.destination relationships.
        # Render while the session is still open, otherwise those lazy loads
        # raise DetachedInstanceError once the context manager exits.
        return render_template(
            "channel_network.html",
            sources=sources,
            destinations=destinations,
            routes=routes,
            suggestions=suggestions,
        )


@bp.route("/")
@login_required
def dashboard():
    with g.session as session:
        sources = session.scalars(select(Source)).all()
        destinations = session.scalars(select(Destination)).all()
        counts = QueueJobRepository(session).counts()
        messages = {
            "collected": session.scalar(select(func.count(Message.id)).where(Message.status.in_(["collected", "queued", "review"]))) or 0,
            "published": session.scalar(select(func.count(Message.id)).where(Message.status == "published")) or 0,
            "rejected": session.scalar(select(func.count(Message.id)).where(Message.status == "rejected")) or 0,
            "review": session.scalar(select(func.count(Message.id)).where(Message.status == "review")) or 0,
        }
        activity = ActivityRepository(session).recent(15)
    stats = {
        "total_sources": len(sources),
        "active_sources": sum(1 for s in sources if s.is_active),
        "total_destinations": len(destinations),
        "collected": messages["collected"],
        "published": messages["published"],
        "rejected_ads": messages["rejected"],
        "awaiting_review": messages["review"],
        "queue_size": counts.get("pending", 0) + counts.get("processing", 0),
        "failed_jobs": counts.get("dead", 0) + counts.get("failed", 0),
    }
    return render_template(
        "dashboard.html",
        stats=stats,
        counts=counts,
        sources=sources,
        destinations=destinations,
        activity=activity,
        telegram_connected=runtime.telethon.connection_status,
        publishing_enabled=runtime.publishing_enabled,
    )


# ------------------------------------------------------------------ sources
@bp.route("/sources")
@login_required
def sources():
    with g.session as session:
        all_sources = session.scalars(select(Source).order_by(Source.id)).all()
    return render_template(
        "sources.html",
        sources=all_sources,
        form=SourceForm(),
        telegram_connected=runtime.telethon.connection_status,
    )


@bp.route("/sources/add", methods=["POST"])
@login_required
def source_add():
    form = SourceForm()
    if not form.validate_on_submit():
        flash("Invalid input.", "error")
        return redirect(url_for("main.sources"))
    username = form.username.data.strip().lstrip("@")
    with g.session as session:
        repo = SourceRepository(session)
        if repo.find_by_username(username) is not None:
            flash("This source already exists.", "error")
            session.rollback()
            return redirect(url_for("main.sources"))
        source = repo.create(
            username=username,
            title=username,
            monitor_interval=form.monitor_interval.data,
            priority=form.priority.data,
        )
        session.commit()
        ActivityRepository(session).log("source_added", {"source_id": source.id, "username": username})
        session.commit()
    emit("source_updated", {"source_id": source.id})
    flash(f"Source {username} added.", "success")
    return redirect(url_for("main.sources"))


@bp.route("/sources/<int:source_id>/edit", methods=["POST"])
@login_required
def source_edit(source_id: int):
    form = SourceForm()
    if not form.validate_on_submit():
        flash("Invalid input.", "error")
        return redirect(url_for("main.sources"))
    with g.session as session:
        source = session.get(Source, source_id)
        if source is None:
            flash("Source not found.", "error")
            session.rollback()
            return redirect(url_for("main.sources"))
        source.username = form.username.data.strip().lstrip("@")
        source.monitor_interval = form.monitor_interval.data
        source.priority = form.priority.data
        source.peer_id = None  # re-resolve on next collection
        session.commit()
    flash("Source updated.", "success")
    return redirect(url_for("main.sources"))


@bp.route("/sources/<int:source_id>/toggle", methods=["POST"])
@login_required
def source_toggle(source_id: int):
    with g.session as session:
        source = session.get(Source, source_id)
        if source is not None:
            source.is_active = not source.is_active
            session.commit()
            emit("source_updated", {"source_id": source_id, "is_active": source.is_active})
    return redirect(url_for("main.sources"))


@bp.route("/sources/<int:source_id>/delete", methods=["POST"])
@login_required
def source_delete(source_id: int):
    with g.session as session:
        source = session.get(Source, source_id)
        if source is None:
            flash("Source not found.", "error")
            session.rollback()
            return redirect(url_for("main.sources"))
        session.delete(source)  # cascades to routes, messages, jobs
        session.commit()
    flash("Source removed.", "success")
    return redirect(url_for("main.sources"))


@bp.route("/sources/<int:source_id>/test", methods=["POST"])
@login_required
def source_test(source_id: int):
    with g.session as session:
        source = session.get(Source, source_id)
        if source is None:
            flash("Source not found.", "error")
            session.rollback()
            return redirect(url_for("main.sources"))
        identifier = source.username or (str(source.peer_id) if source.peer_id else None)
        result = runtime.telethon.test_connection(identifier) if identifier else {"ok": False, "error": "no identifier"}
    if result.get("ok"):
        flash(f"Connected. Channel title: {result.get('title', '?')}", "success")
    else:
        flash(f"Connection failed: {redact_text(result.get('error', 'unknown error'))}", "error")
    return redirect(url_for("main.sources"))


@bp.route("/sources/<int:source_id>/rescan", methods=["POST"])
@login_required
def source_rescan(source_id: int):
    with g.session as session:
        source = session.get(Source, source_id)
        if source is not None:
            source.last_checked_at = None
            session.commit()
    emit("source_updated", {"source_id": source_id, "rescan": True})
    flash("Source queued for immediate re-check.", "success")
    return redirect(url_for("main.sources"))


# ------------------------------------------------------------ destinations
@bp.route("/destinations")
@login_required
def destinations():
    with g.session as session:
        all_destinations = session.scalars(select(Destination).order_by(Destination.id)).all()
    return render_template(
        "destinations.html",
        destinations=all_destinations,
        form=DestinationForm(),
        bot_configured=runtime.bot_api is not None,
    )


@bp.route("/destinations/add", methods=["POST"])
@login_required
def destination_add():
    form = DestinationForm()
    if not form.validate_on_submit():
        flash("Invalid input.", "error")
        return redirect(url_for("main.destinations"))
    try:
        chat_id = normalize_chat_id(form.chat_id.data)
    except ValueError as exc:
        flash(f"Invalid destination chat ID: {exc}", "error")
        return redirect(url_for("main.destinations"))
    with g.session as session:
        repo = DestinationRepository(session)
        if repo.find_by_chat_id(chat_id) is not None:
            flash("This destination already exists.", "error")
            session.rollback()
            return redirect(url_for("main.destinations"))
        destination = repo.create(
            chat_id=chat_id,
            name=form.name.data.strip(),
            footer_template=form.footer_template.data.strip() or None,
            publish_delay_seconds=form.publish_delay_seconds.data,
            rate_limit_max=form.rate_limit_max.data,
            rate_limit_window_seconds=form.rate_limit_window_seconds.data,
        )
        session.commit()
        ActivityRepository(session).log("destination_added", {"destination_id": destination.id, "chat_id": chat_id})
        session.commit()
    emit("destination_updated", {"destination_id": destination.id})
    flash(f"Destination {chat_id} added.", "success")
    return redirect(url_for("main.destinations"))


@bp.route("/destinations/<int:destination_id>/edit", methods=["POST"])
@login_required
def destination_edit(destination_id: int):
    form = DestinationForm()
    if not form.validate_on_submit():
        flash("Invalid input.", "error")
        return redirect(url_for("main.destinations"))
    with g.session as session:
        destination = session.get(Destination, destination_id)
        if destination is None:
            flash("Destination not found.", "error")
            session.rollback()
            return redirect(url_for("main.destinations"))
        try:
            destination.chat_id = normalize_chat_id(form.chat_id.data)
        except ValueError as exc:
            flash(f"Invalid destination chat ID: {exc}", "error")
            session.rollback()
            return redirect(url_for("main.destinations"))
        destination.name = form.name.data.strip()
        destination.footer_template = form.footer_template.data.strip() or None
        destination.publish_delay_seconds = form.publish_delay_seconds.data
        destination.rate_limit_max = form.rate_limit_max.data
        destination.rate_limit_window_seconds = form.rate_limit_window_seconds.data
        session.commit()
    flash("Destination updated.", "success")
    return redirect(url_for("main.destinations"))


@bp.route("/destinations/<int:destination_id>/toggle", methods=["POST"])
@login_required
def destination_toggle(destination_id: int):
    with g.session as session:
        destination = session.get(Destination, destination_id)
        if destination is not None:
            destination.is_active = not destination.is_active
            session.commit()
            emit("destination_updated", {"destination_id": destination_id, "is_active": destination.is_active})
    return redirect(url_for("main.destinations"))


@bp.route("/destinations/<int:destination_id>/delete", methods=["POST"])
@login_required
def destination_delete(destination_id: int):
    with g.session as session:
        destination = session.get(Destination, destination_id)
        if destination is None:
            flash("Destination not found.", "error")
            session.rollback()
            return redirect(url_for("main.destinations"))
        session.delete(destination)
        session.commit()
    flash("Destination removed.", "success")
    return redirect(url_for("main.destinations"))


@bp.route("/destinations/<int:destination_id>/test", methods=["POST"])
@login_required
def destination_test(destination_id: int):
    if runtime.bot_api is None:
        flash("Bot token is not configured.", "error")
        return redirect(url_for("main.destinations"))
    with g.session as session:
        destination = session.get(Destination, destination_id)
        if destination is None:
            flash("Destination not found.", "error")
            session.rollback()
            return redirect(url_for("main.destinations"))
        try:
            chat = runtime.bot_api.get_chat(destination.chat_id)
            me = runtime.bot_api.get_me()
            member = runtime.bot_api.get_chat_member(destination.chat_id, me["id"])
            status = member.get("status", "unknown")
            admin_ok = status in ("administrator", "creator")
            if admin_ok:
                flash(f"OK: bot can publish to {chat.get('title', destination.chat_id)}.", "success")
            else:
                flash(f"Bot is a member but NOT an administrator (status: {status}). Publishing will fail.", "error")
        except Exception as exc:
            message, reference = public_error("Destination test")
            log_sensitive_error(logger, "destination_test", exc, reference)
            flash(message, "error")
    return redirect(url_for("main.destinations"))


# ----------------------------------------------------------------- routing
def _route_form(session) -> RouteForm:
    form = RouteForm()
    sources = session.scalars(select(Source).order_by(Source.id)).all()
    destinations = session.scalars(select(Destination).order_by(Destination.id)).all()
    form.source_id.choices = [
        (source.id, f"{source.title or source.username or f'Source #{source.id}'} (#{source.id})")
        for source in sources
    ]
    form.destination_id.choices = [
        (destination.id, f"{destination.name or destination.chat_id} ({destination.chat_id})")
        for destination in destinations
    ]
    return form


@bp.route("/routing")
@login_required
def routing():
    with g.session as session:
        form = _route_form(session)
        # Eager-load source/destination so the template can dereference them
        # after this request-scoped session has been closed.
        all_routes = session.scalars(
            select(Route)
            .options(selectinload(Route.source), selectinload(Route.destination))
            .order_by(Route.id)
        ).all()
        from app.repositories import SettingsRepository

        global_thresholds = SettingsRepository(session).get("ad.thresholds", {"review": 35, "reject": 60})
        routes_view = []
        for route in all_routes:
            thresholds = None
            if route.ad_thresholds_json:
                try:
                    parsed = json.loads(route.ad_thresholds_json)
                    if isinstance(parsed, dict):
                        thresholds = (parsed.get("review"), parsed.get("reject"))
                except ValueError:
                    pass
            routes_view.append((route, thresholds))
    return render_template(
        "routing.html",
        routes=routes_view,
        global_thresholds=global_thresholds,
        form=form,
    )


@bp.route("/routing/add", methods=["POST"])
@login_required
def routing_add():
    with g.session as session:
        form = _route_form(session)
        if not form.validate_on_submit():
            flash("Select a valid source and destination.", "error")
            return redirect(url_for("main.routing"))
        source_id = form.source_id.data
        destination_id = form.destination_id.data
        thresholds = None
        if form.review_threshold.data is not None or form.reject_threshold.data is not None:
            if (
                form.review_threshold.data is None
                or form.reject_threshold.data is None
                or form.review_threshold.data > form.reject_threshold.data
            ):
                flash("Enter both thresholds with review less than or equal to reject.", "error")
                return redirect(url_for("main.routing"))
            thresholds = {"review": form.review_threshold.data, "reject": form.reject_threshold.data}
        exists = session.scalar(
            select(Route).where(Route.source_id == source_id, Route.destination_id == destination_id)
        )
        if exists is not None:
            flash("This route already exists.", "error")
            session.rollback()
            return redirect(url_for("main.routing"))
        source = session.get(Source, source_id)
        destination = session.get(Destination, destination_id)
        source_identifier = source.username or (f"-100{source.peer_id}" if source.peer_id else "")
        try:
            if source_identifier and normalize_chat_id(source_identifier) == destination.chat_id:
                flash("Source and destination cannot be the same chat.", "error")
                session.rollback()
                return redirect(url_for("main.routing"))
        except ValueError:
            pass
        route = RouteRepository(session).create(
            source_id=source_id,
            destination_id=destination_id,
            ad_thresholds_json=json.dumps(thresholds) if thresholds else None,
        )
        session.commit()
        ActivityRepository(session).log(
            "route_added", {"route_id": route.id, "source_id": source_id, "destination_id": destination_id}
        )
        session.commit()
    emit("route_updated", {"route_id": route.id})
    flash("Route created.", "success")
    return redirect(url_for("main.routing"))


@bp.route("/routing/<int:route_id>/toggle", methods=["POST"])
@login_required
def routing_toggle(route_id: int):
    with g.session as session:
        route = session.get(Route, route_id)
        if route is not None:
            route.is_active = not route.is_active
            session.commit()
            emit("route_updated", {"route_id": route_id, "is_active": route.is_active})
    return redirect(url_for("main.routing"))


@bp.route("/routing/<int:route_id>/delete", methods=["POST"])
@login_required
def routing_delete(route_id: int):
    with g.session as session:
        route = session.get(Route, route_id)
        if route is not None:
            session.delete(route)
            session.commit()
    flash("Route removed.", "success")
    return redirect(url_for("main.routing"))


@bp.route("/routing/<int:route_id>/thresholds", methods=["POST"])
@login_required
def routing_thresholds(route_id: int):
    review_t = request.form.get("review_threshold", type=int)
    reject_t = request.form.get("reject_threshold", type=int)
    with g.session as session:
        route = session.get(Route, route_id)
        if route is not None:
            if review_t is not None and reject_t is not None and 0 <= review_t <= reject_t:
                route.ad_thresholds_json = json.dumps({"review": review_t, "reject": reject_t})
                session.commit()
                flash("Route thresholds updated.", "success")
            else:
                flash("Invalid thresholds (0 <= review <= reject).", "error")
                session.rollback()
    return redirect(url_for("main.routing"))


@bp.route("/routing/<int:route_id>/default-replacements", methods=["POST"])
@login_required
def routing_default_replacements(route_id: int):
    """Create the standard replacement rule: source username -> destination chat."""
    with g.session as session:
        route = session.get(Route, route_id)
        if route is None:
            flash("Route not found.", "error")
            session.rollback()
            return redirect(url_for("main.routing"))
        source = session.get(Source, route.source_id)
        destination = session.get(Destination, route.destination_id)
        if source is None or destination is None or not source.username:
            flash("Source username or destination missing.", "error")
            session.rollback()
            return redirect(url_for("main.routing"))
        repo = ReplacementRuleRepository(session)
        existing = [
            r
            for r in repo.active_for_scope("route", route.id)
            if r.source_identifier.lstrip("@").lower() == source.username.lower()
        ]
        if existing:
            flash("A replacement rule for this source already exists.", "error")
            session.rollback()
            return redirect(url_for("main.routing"))
        session.add(
            ReplacementRule(
                scope="route",
                scope_id=route.id,
                source_identifier="@" + source.username.lstrip("@"),
                destination_identifier=destination.chat_id if destination.chat_id.startswith("@") else "@" + destination.chat_id.lstrip("@"),
                name="Identity replacement",
                operation="replace",
                match_type="identifier",
                priority=0,
                is_active=True,
            )
        )
        session.commit()
    flash("Default replacement rule created.", "success")
    return redirect(url_for("main.routing"))


# ------------------------------------------------------------------- queue
def _queue_jobs(session, status_filter: str) -> list[QueueJob]:
    """Latest queue jobs for the given status filter (or all of them)."""
    options = (selectinload(QueueJob.message), selectinload(QueueJob.destination))
    stmt = select(QueueJob).options(*options).order_by(QueueJob.id.desc()).limit(200)
    if status_filter:
        stmt = stmt.where(QueueJob.status == status_filter)
    return list(session.scalars(stmt).all())


@bp.route("/queue")
@login_required
def queue():
    status_filter = request.args.get("status", "")
    with g.session as session:
        # Eager-load the message/destination relationships the template uses.
        jobs = _queue_jobs(session, status_filter)
        counts = QueueJobRepository(session).counts()
    return render_template(
        "queue.html",
        jobs=jobs,
        counts=counts,
        status_filter=status_filter,
        publishing_enabled=runtime.publishing_enabled,
    )


@bp.route("/queue/data")
@login_required
def queue_data():
    """Server-rendered row fragment for the live-updating queue table."""
    status_filter = request.args.get("status", "")
    with g.session as session:
        jobs = _queue_jobs(session, status_filter)
        counts = QueueJobRepository(session).counts()
    response = make_response(
        render_template(
            "queue_rows.html",
            jobs=jobs,
            counts=counts,
            status_filter=status_filter,
            publishing_enabled=runtime.publishing_enabled,
        )
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.route("/queue/<int:job_id>/retry", methods=["POST"])
@login_required
def queue_retry(job_id: int):
    with g.session as session:
        result = processing_pipeline.requeue_dead_job(session, job_id)
        AuditRepository(session).log("job_retry", actor=current_user.username, target_type="queue_job", target_id=str(job_id))
        session.commit()
    if result == "ok":
        flash("Job re-queued.", "success")
    elif result == "manual_confirm_required":
        flash("This publish is uncertain; confirm manually instead of retrying.", "error")
    else:
        flash("Job not found.", "error")
    return redirect(url_for("main.queue"))


@bp.route("/queue/<int:job_id>/confirm-published", methods=["POST"])
@login_required
def queue_confirm_published(job_id: int):
    raw = request.form.get("message_ids", "")
    try:
        message_ids = [int(part.strip()) for part in raw.replace(",", " ").split() if part.strip()]
    except ValueError:
        message_ids = []
    with g.session as session:
        result = processing_pipeline.confirm_manual_publish(session, job_id, message_ids)
        session.commit()
    if result == "ok":
        flash("Job confirmed as published.", "success")
    elif result == "missing_ids":
        flash("Enter the Telegram message IDs before confirming.", "error")
    elif result == "invalid_state":
        flash("Only uncertain jobs can be confirmed here.", "error")
    else:
        flash("Job not found.", "error")
    return redirect(url_for("main.queue"))


@bp.route("/queue/<int:job_id>/reject-published", methods=["POST"])
@login_required
def queue_reject_published(job_id: int):
    with g.session as session:
        result = processing_pipeline.reject_manual_publish(session, job_id)
        session.commit()
    if result == "ok":
        flash("Uncertain publish marked as not sent; job re-queued.", "success")
    elif result == "invalid_state":
        flash("Only uncertain jobs can be cleared here.", "error")
    else:
        flash("Job not found.", "error")
    return redirect(url_for("main.queue"))


@bp.route("/queue/<int:job_id>/cancel", methods=["POST"])
@login_required
def queue_cancel(job_id: int):
    with g.session as session:
        result = processing_pipeline.cancel_job(session, job_id)
        AuditRepository(session).log("job_cancel", actor=current_user.username, target_type="queue_job", target_id=str(job_id))
        session.commit()
    if result == "ok":
        flash("Job cancelled.", "success")
    elif result == "already_published":
        flash("Job was already published.", "error")
    else:
        flash("Job not found.", "error")
    return redirect(url_for("main.queue"))


@bp.route("/queue/pause", methods=["POST"])
@login_required
def queue_pause():
    from app.repositories import SettingsRepository

    with g.session as session:
        SettingsRepository(session).set("queue.publishing_enabled", False)
        session.commit()
    emit("settings_updated", {"publishing_enabled": False})
    flash("Publishing paused.", "success")
    return redirect(url_for("main.queue"))


@bp.route("/queue/resume", methods=["POST"])
@login_required
def queue_resume():
    from app.repositories import SettingsRepository

    with g.session as session:
        SettingsRepository(session).set("queue.publishing_enabled", True)
        session.commit()
    emit("settings_updated", {"publishing_enabled": True})
    flash("Publishing resumed.", "success")
    return redirect(url_for("main.queue"))


# ------------------------------------------------------------------ review
@bp.route("/review")
@login_required
def review():
    with g.session as session:
        open_reviews = ReviewRepository(session).open_reviews()
        items = []
        for review in open_reviews:
            message = session.get(Message, review.message_id)
            if message is None:
                continue
            detection = session.scalar(
                select(AdDetection)
                .where(AdDetection.message_id == message.id)
                .order_by(AdDetection.id.desc())
                .limit(1)
            )
            items.append(
                {
                    "review": review,
                    "message": message,
                    "detection": detection,
                    "reasons": json.loads(detection.reasons_json) if detection and detection.reasons_json else [],
                }
            )
        # Render while the session is open so template access to ORM objects
        # cannot trigger detached-instance lazy loads.
        return render_template(
            "review.html", items=items, learn_form=LearnRuleForm(), edit_form=ReviewEditForm()
        )


@bp.route("/review/<int:review_id>/approve", methods=["POST"])
@login_required
def review_approve(review_id: int):
    with g.session as session:
        result = processing_pipeline.approve_review(session, review_id, current_user.username)
        AuditRepository(session).log("review_approve", actor=current_user.username, target_type="review", target_id=str(review_id))
        session.commit()
    if result == "not_found":
        flash("Review not found or already decided.", "error")
    elif result == "queued":
        flash("Post approved and queued for publishing.", "success")
    else:
        flash("Post approved but no eligible route was available.", "error")
    return redirect(url_for("main.review"))


@bp.route("/review/<int:review_id>/reject", methods=["POST"])
@login_required
def review_reject(review_id: int):
    with g.session as session:
        result = processing_pipeline.reject_review(session, review_id, current_user.username)
        AuditRepository(session).log("review_reject", actor=current_user.username, target_type="review", target_id=str(review_id))
        session.commit()
    if result == "not_found":
        flash("Review not found.", "error")
    else:
        flash("Post rejected.", "success")
    return redirect(url_for("main.review"))


@bp.route("/review/<int:review_id>/edit", methods=["POST"])
@login_required
def review_edit(review_id: int):
    form = ReviewEditForm()
    if not form.validate_on_submit():
        flash("Invalid text.", "error")
        return redirect(url_for("main.review"))
    with g.session as session:
        result = processing_pipeline.approve_review_with_edit(
            session, review_id, current_user.username, form.text.data
        )
        session.commit()
    if result == "rejected":
        flash("Edited text still fails advertisement detection; post rejected.", "error")
    elif result == "not_found":
        flash("Review not found or already decided.", "error")
    else:
        flash("Post edited, re-analyzed, and queued.", "success")
    return redirect(url_for("main.review"))


@bp.route("/review/<int:review_id>/learn", methods=["POST"])
@login_required
def review_learn(review_id: int):
    form = LearnRuleForm()
    if not form.validate_on_submit():
        flash("Invalid rule.", "error")
        return redirect(url_for("main.review"))
    with g.session as session:
        result = processing_pipeline.learn_rule_from_review(
            session, review_id, form.rule.data, form.value.data.strip()
        )
        session.commit()
    if result == "ok":
        flash("Detection rule saved.", "success")
    else:
        flash("Could not save rule.", "error")
    return redirect(url_for("main.review"))
