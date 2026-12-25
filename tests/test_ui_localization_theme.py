"""Regression tests for the shared shell: localization, direction and theming."""
import json
from pathlib import Path

from app.i18n import load

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = ROOT / "app" / "web" / "templates"
STATIC = ROOT / "app" / "web" / "static"


# ------------------------------------------------------------ translations

def test_locale_files_have_identical_key_sets():
    fa, en = load("fa"), load("en")
    assert set(fa) == set(en), (
        f"missing in en: {sorted(set(fa) - set(en))}; "
        f"missing in fa: {sorted(set(en) - set(fa))}"
    )
    assert all(isinstance(v, str) and v for v in fa.values())
    assert all(isinstance(v, str) and v for v in en.values())


def test_no_raw_translation_keys_on_login_page(client):
    body = client.get("/login").data.decode("utf-8")
    for leaked in ("login_btn", "login_subtitle", "show_password", "hide_password",
                   "language", "theme_light", "theme_dark"):
        assert f">{leaked}<" not in body, leaked


def test_english_login_page_is_translated(client):
    client.get("/lang/en")
    body = client.get("/login").data.decode("utf-8")
    assert 'lang="en"' in body
    assert 'dir="ltr"' in body
    assert "Sign in to your admin panel" in body
    assert "login_btn" not in body


def test_language_switch_stays_on_current_page(logged_in_client):
    body = logged_in_client.get("/filters").data.decode("utf-8")
    assert "/lang/en?next=/filters" in body

    response = logged_in_client.get("/lang/en?next=/filters")
    assert response.status_code == 302
    assert response.headers["Location"] == "/filters"


def test_language_switch_preserves_query_string(logged_in_client):
    body = logged_in_client.get("/queue?tab=dead").data.decode("utf-8")
    assert "/lang/fa?next=/queue?tab%3Ddead" in body

    response = logged_in_client.get("/lang/fa?next=/queue?tab%3Ddead")
    assert response.status_code == 302
    assert response.headers["Location"] == "/queue?tab=dead"


def test_language_switch_rejects_external_next(client):
    response = client.get("/lang/en?next=https://evil.example")
    assert response.status_code == 302
    assert response.headers["Location"].startswith("/")
    assert "evil.example" not in response.headers["Location"]

    response = client.get("/lang/en?next=//evil.example")
    assert response.status_code == 302
    assert response.headers["Location"].startswith("/")
    assert "evil.example" not in response.headers["Location"]


# -------------------------------------------------------------- direction

def test_persian_login_page_is_rtl(client):
    client.get("/lang/fa")
    body = client.get("/login").data.decode("utf-8")
    assert 'lang="fa"' in body
    assert 'dir="rtl"' in body
    assert load("fa")["login_subtitle"] in body


def test_persian_shell_has_no_hardcoded_english_labels(logged_in_client):
    body = logged_in_client.get("/").data.decode("utf-8")
    assert ">Channel Network<" not in body
    assert load("fa")["channel_network"] in body
    for chip in ("publishing", "telegram", "queue", "review"):
        assert f">{chip}<" not in body
    assert load("fa")["publishing_paused"] in body
    assert load("fa")["telegram_disconnected"] in body


def test_authenticated_nav_uses_translation_key(logged_in_client):
    body = logged_in_client.get("/").data.decode("utf-8")
    assert f'<span class="nav-label">{load("fa")["review"]}</span>' in body
    assert 'id="nav-review-count"' in body


# ------------------------------------------------------------------ theme

def _assert_theme_switcher(body):
    assert 'data-theme-set="light"' in body
    assert 'data-theme-set="dark"' in body
    assert 'aria-label="' + load("fa")["theme"] + '"' in body


def test_theme_switcher_is_available_on_login_page(client):
    _assert_theme_switcher(client.get("/login").data.decode("utf-8"))


def test_theme_switcher_is_available_on_authenticated_pages(logged_in_client):
    _assert_theme_switcher(logged_in_client.get("/").data.decode("utf-8"))


def test_single_theme_bootstrap_script(client):
    body = client.get("/login").data.decode("utf-8")
    assert body.count("localStorage.getItem('copify-theme')") == 1


def test_css_has_complete_tokenized_dark_palette():
    css = (STATIC / "css" / "style.css").read_text(encoding="utf-8")
    light = css.split("[data-theme=\"dark\"]")[0]
    dark = css.split("[data-theme=\"dark\"]", 1)[1].split("}", 1)[0]

    for token in ("--bg", "--surface", "--surface-2", "--ink", "--muted", "--line",
                  "--input-bg", "--input-border", "--accent", "--accent-ink",
                  "--accent-soft", "--green", "--red", "--amber", "--gray-soft",
                  "--shadow-sm", "--shadow-md"):
        assert token in light, f"missing light token {token}"
        assert token in dark, f"missing dark token {token}"

    # Component rules must not pin light-theme colours that dark mode cannot override.
    components = css.split("/* ---------------------------------------------------------------- sidebar */", 1)[1]
    assert "background: #fff" not in components
    assert "background: #f8fafc" not in components
    assert "background: #101828" not in components
    assert "#cfd6e0" not in components


def test_css_layout_uses_logical_properties():
    css = (STATIC / "css" / "style.css").read_text(encoding="utf-8")
    assert "margin-inline-start: var(--sidebar-w)" in css
    assert "inset-inline-start: 0" in css
    assert "inset-inline-end:" in css
    assert 'text-align: start' in css
    assert "margin-left: 232px" not in css
    assert "[dir=\"rtl\"]" in css


def test_js_has_no_hardcoded_visible_status_strings():
    js = (STATIC / "js" / "app.js").read_text(encoding="utf-8")
    for hardcoded in ('"publishing: on"', '"publishing: paused"',
                      '"telegram: connected"', '"Post published to a destination"',
                      '"Review Center (', "innerHTML"):
        assert hardcoded not in js, hardcoded
    assert "data-theme-set" in js
    assert "data-password-toggle" in js


# ------------------------------------------------------- config page rendering

def test_ads_page_renders_with_correct_forms(logged_in_client):
    response = logged_in_client.get("/ads")
    assert response.status_code == 200
    body = response.data.decode("utf-8")
    fa = load("fa")
    assert fa["ads"] in body
    for field in ("review", "reject", "keyword", "weight", "domain", "username"):
        assert f'name="{field}"' in body, field
    assert "/ads/thresholds" in body
    assert "/ads/keywords/add" in body
    assert "/ads/domains/add" in body
    assert "/ads/usernames/add" in body
    assert "Promotional keyword" not in body
    assert fa["kind_keyword"] in body


def test_filters_page_renders_with_correct_forms(logged_in_client):
    response = logged_in_client.get("/filters")
    assert response.status_code == 200
    body = response.data.decode("utf-8")
    fa = load("fa")
    assert fa["filters"] in body
    for field in ("rule_type", "value", "scope", "scope_id"):
        assert f'name="{field}"' in body, field
    assert 'action="/filters/add"' in body
    assert "Keyword blacklist" not in body
    assert fa["rule_keyword_blacklist"] in body


def test_config_pages_are_ltr_and_translated_in_english(logged_in_client):
    logged_in_client.get("/lang/en")
    for path, expected in (("/ads", "Keywords"), ("/filters", "Keyword blacklist")):
        body = logged_in_client.get(path).data.decode("utf-8")
        assert 'dir="ltr"' in body
        assert expected in body
        assert "undefined" not in body


# ------------------------------------------------------------ flash messages

def test_flash_messages_follow_selected_language(client):
    client.get("/lang/fa")
    body = client.post("/login", data={"username": "admin", "password": "wrong"}).data.decode("utf-8")
    assert load("fa")["Invalid username or password."] in body
    assert "Invalid username or password." not in body

    client.get("/lang/en")
    body = client.post("/login", data={"username": "admin", "password": "wrong"}).data.decode("utf-8")
    assert "Invalid username or password." in body


def test_public_error_messages_follow_selected_language(logged_in_client, monkeypatch):
    from app.runtime import app as runtime_instance

    class DisconnectedManager:
        configured = True
        connection_status = "disconnected"
        last_connect_error = "network down"

        def ensure_connected(self):
            return False

        def get_me(self):
            return None

    monkeypatch.setattr(runtime_instance, "telethon", DisconnectedManager())

    logged_in_client.get("/lang/fa")
    body = logged_in_client.post(
        "/telegram/connect", data={"phone": "+15551234567"}, follow_redirects=True
    ).data.decode("utf-8")
    assert load("fa")["Telegram connection check"] in body
    assert "Telegram connection check failed" not in body
    assert load("fa")["public_error_template"].split("{")[0] in body
