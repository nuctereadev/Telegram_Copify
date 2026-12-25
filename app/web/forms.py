"""WTForms definitions for every panel form."""
from __future__ import annotations

from flask_wtf import FlaskForm
from wtforms import (
    BooleanField,
    IntegerField,
    PasswordField,
    SelectField,
    StringField,
    SubmitField,
    TextAreaField,
)
from wtforms.validators import DataRequired, EqualTo, Length, NumberRange, Optional, ValidationError

from app.db import SessionLocal
from app.models import Admin
from app.repositories import AdminRepository
from app.telegram.chat_ids import normalize_chat_id


def validate_telegram_identifier(form, field):
    """Reject free-form text and phone numbers without contacting Telegram.

    ``normalize_chat_id`` already supports @usernames, numeric IDs, and
    t.me links, so existing operator input remains valid.
    """
    if not field.data:
        return
    try:
        normalize_chat_id(field.data)
    except (TypeError, ValueError):
        raise ValidationError("Enter a channel username, a t.me link, or a numeric chat ID.")


class SetupForm(FlaskForm):
    username = StringField("Username", validators=[DataRequired(), Length(min=3, max=255)])
    password = PasswordField("Password", validators=[DataRequired(), Length(min=12, max=255)])
    confirm = PasswordField(
        "Confirm password", validators=[DataRequired(), EqualTo("password", message="Passwords must match")]
    )


class LoginForm(FlaskForm):
    username = StringField("Username", validators=[DataRequired()])
    password = PasswordField("Password", validators=[DataRequired()])
    remember = BooleanField("Remember me")


class SourceForm(FlaskForm):
    username = StringField(
        "Channel username or ID",
        validators=[DataRequired(), Length(max=255), validate_telegram_identifier],
    )
    monitor_interval = IntegerField(
        "Monitoring interval (seconds)", validators=[NumberRange(min=10, max=86400)], default=60
    )
    priority = IntegerField("Priority (higher first)", validators=[NumberRange(min=0, max=1000)], default=0)


class DestinationForm(FlaskForm):
    chat_id = StringField(
        "Channel ID or username",
        validators=[DataRequired(), Length(max=255), validate_telegram_identifier],
    )
    name = StringField("Name", validators=[DataRequired(), Length(max=512)])
    footer_template = TextAreaField("Footer template (optional)", validators=[Optional(), Length(max=2000)])
    publish_delay_seconds = IntegerField(
        "Delay between posts (seconds)", validators=[NumberRange(min=0, max=86400)], default=0
    )
    rate_limit_max = IntegerField(
        "Max posts per window", validators=[NumberRange(min=0, max=100000)], default=20
    )
    rate_limit_window_seconds = IntegerField(
        "Window (seconds)", validators=[NumberRange(min=60, max=604800)], default=3600
    )


class RouteForm(FlaskForm):
    source_id = SelectField("Source", coerce=int, validators=[DataRequired()])
    destination_id = SelectField("Destination", coerce=int, validators=[DataRequired()])
    review_threshold = IntegerField("Review threshold (optional)", validators=[Optional(), NumberRange(min=0, max=1000)])
    reject_threshold = IntegerField("Reject threshold (optional)", validators=[Optional(), NumberRange(min=0, max=1000)])


class ThresholdsForm(FlaskForm):
    review = IntegerField("Review threshold", validators=[NumberRange(min=0, max=1000)], default=35)
    reject = IntegerField("Reject threshold", validators=[NumberRange(min=0, max=1000)], default=60)


class KeywordForm(FlaskForm):
    keyword = StringField("Keyword", validators=[DataRequired(), Length(max=255)])
    kind = SelectField(
        "Type",
        choices=[("keyword", "Promotional keyword"), ("label", "Sponsored label"), ("cta", "Call to action"), ("excluded", "Excluded (false-positive guard)")],
    )
    weight = IntegerField("Weight", validators=[NumberRange(min=-100, max=100)], default=15)


class DomainForm(FlaskForm):
    domain = StringField("Domain", validators=[DataRequired(), Length(max=512)])
    list_type = SelectField("List", choices=[("whitelist", "Whitelist"), ("blacklist", "Blacklist")])


class UsernameForm(FlaskForm):
    username = StringField("Username", validators=[DataRequired(), Length(max=255)])
    list_type = SelectField("List", choices=[("whitelist", "Whitelist"), ("blacklist", "Blacklist")])


class FilterForm(FlaskForm):
    scope = SelectField(
        "Scope", choices=[("global", "Global"), ("source", "Source"), ("destination", "Destination"), ("route", "Route")]
    )
    scope_id = StringField("Scope entity ID (for non-global)", validators=[Optional()])
    rule_type = SelectField(
        "Rule type",
        choices=[
            ("keyword_redact", "Remove keywords from text (message still sent)"),
            ("keyword_blacklist", "Block messages containing keywords"),
            ("keyword_whitelist", "Keyword whitelist"),
            ("min_text_length", "Minimum text length"),
            ("max_text_length", "Maximum text length"),
            ("require_media", "Require media"),
            ("text_only", "Text only"),
            ("media_type", "Allowed media types"),
            ("url_contains", "Must contain URL"),
            ("username_contains", "Must contain username"),
            ("reject_empty_text", "Reject empty text"),
        ],
    )
    value = StringField("Value (comma-separated for lists)", validators=[DataRequired(), Length(max=2000)])


class ReplacementForm(FlaskForm):
    name = StringField("Rule name", validators=[Optional(), Length(max=255)])
    scope = SelectField(
        "Scope",
        choices=[
            ("global", "Global"),
            ("source", "Source"),
            ("destination", "Destination"),
            ("route", "Route"),
        ],
    )
    scope_id = StringField("Scope ID (source / destination / route)", validators=[Optional()])
    operation = SelectField(
        "Operation",
        choices=[
            ("replace", "Replace text"),
            ("delete", "Delete text"),
            ("delete_section", "Delete section"),
        ],
    )
    match_type = SelectField(
        "Match as",
        choices=[
            ("identifier", "Identifier (@name / t.me/...)"),
            ("phrase", "Exact phrase (Unicode-safe)"),
            ("regex", "Regex (validated)"),
            ("section", "Section boundaries"),
        ],
    )
    source_identifier = StringField("Source text / pattern", validators=[Optional(), Length(max=512)])
    destination_identifier = StringField("Replacement text", validators=[Optional(), Length(max=2000)])
    section_start = StringField("Section start", validators=[Optional(), Length(max=512)])
    section_end = StringField("Section end", validators=[Optional(), Length(max=512)])
    priority = IntegerField("Execution priority", validators=[NumberRange(min=-1000, max=1000)], default=0)
    case_sensitive = BooleanField("Case sensitive")
    is_active = BooleanField("Active", default=True)


class ReplacementPreviewForm(FlaskForm):
    text = TextAreaField("Preview text", validators=[DataRequired(), Length(max=20000)])
    entities_json = TextAreaField("Entities JSON (optional, UTF-16 offsets)", validators=[Optional()])
    scope = SelectField(
        "Rule scope",
        choices=[
            ("global", "Global"),
            ("source", "Source"),
            ("destination", "Destination"),
            ("route", "Route"),
        ],
    )
    scope_id = StringField("Scope ID (source / destination / route)", validators=[Optional()])


class SettingsForm(FlaskForm):
    footer_template = TextAreaField("Global footer template", validators=[Optional(), Length(max=2000)])
    publisher_strategy = SelectField(
        "Publishing strategy", choices=[("copy", "Copy (fastest, preserves quality)"), ("auto", "Automatic"), ("reupload", "Re-upload via download")]
    )
    global_rate_max = IntegerField("Global max posts per window", validators=[NumberRange(min=1, max=100000)], default=60)
    global_rate_window = IntegerField("Global window (seconds)", validators=[NumberRange(min=60, max=604800)], default=3600)
    max_attempts = IntegerField("Max attempts per job", validators=[NumberRange(min=1, max=20)], default=5)
    cross_source_dedupe = BooleanField("Detect similar content across different sources", default=False)
    smart_dedupe = BooleanField("Skip duplicate posts (smart detection)", default=True)
    publishing_enabled = BooleanField("Publishing enabled", default=True)
    strip_links = BooleanField("Remove links and usernames from posts", default=False)


class ReviewEditForm(FlaskForm):
    text = TextAreaField("Edited text", validators=[DataRequired(), Length(max=4096)])


class LearnRuleForm(FlaskForm):
    rule = SelectField("Rule type", choices=[("keyword", "Ad keyword"), ("domain", "Domain blacklist"), ("username", "Username blacklist")])
    value = StringField("Value", validators=[DataRequired(), Length(max=512)])


class TelegramPhoneForm(FlaskForm):
    phone = StringField("Phone number (international format, e.g. +989121234567)", validators=[DataRequired(), Length(max=32)])


class TelegramCodeForm(FlaskForm):
    # The phone is already known from the send-code step; the manager falls
    # back to its pending phone when this optional field is left blank.
    phone = StringField("Phone", validators=[Optional(), Length(max=32)])
    code = StringField("Login code", validators=[DataRequired(), Length(max=16)])
    password = PasswordField("2FA password (only if enabled)", validators=[Optional(), Length(max=255)])
