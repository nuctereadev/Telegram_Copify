# Copify — Localization, RTL/LTR and Theme Final Report

**Date:** 2026-11-28
**Commit:** `10da40f` (`fix: complete FA/EN localization, RTL/LTR layout and theme consistency`)
**Branch:** `main` (pushed to `origin/main`)

## 1. Root causes

| Area | Root cause |
|---|---|
| Dark mode | Component colours were hardcoded light values, so toggling the root theme left cards, inputs, sidebar and topbar unreadable. The theme control was absent from the login page, and duplicate inline scripts fought over the initial theme (flash of wrong theme). |
| Localization | Several translation keys were missing, user-facing strings were hardcoded in templates/JS, `/ads` and `/filters` templates were stale relative to their forms and routes, and dynamic status tokens plus `flash()`/`public_error()` messages were never translated. |
| Layout | Fixed physical offsets instead of CSS logical properties broke the mirrored RTL layout and caused clipping at narrow widths. |

## 2. What changed

- **Shared shell** (`base.html`, `style.css`, `app.js`, `login.html`): single theme bootstrap, theme control on every page including login, semantic light/dark design tokens, logical properties for RTL/LTR, localized chips/toasts and password toggle, duplicate inline scripts removed.
- **Repaired config pages**: `ads.html` and `filters.html` rebuilt against the actual route context and form fields (`thresholds_form`, `keyword_form`, `domain_form`, `username_form`, `FilterForm`), with correct endpoint names and localized select choices.
- **Dynamic message translation**: `app/web/flash_i18n.py` wraps `flash()` using the English source text as a translation key; `public_error()` in `security_utils.py` now localizes operation labels and the message template via a `public_error_template` key. Wired into `auth.py`, `routes_config.py`, `routes_main.py`, `routes_telegram.py`.
- **Status tokens**: `status_label` Jinja filter in `app/web/__init__.py` maps `status_<token>` keys.
- **Translations**: `app/i18n/fa.json` and `app/i18n/en.json` both contain **391 identical keys**.
- **Regression tests**: new `tests/test_ui_localization_theme.py`; language-aware assertions updated in `tests/test_web.py` and `tests/test_security_regressions.py`.
- **Release hygiene**: `.gitignore` rewritten as clean UTF-8 (the previous `release/` line was UTF-16-corrupted and ineffective).

## 3. Verification performed

### Automated tests
```
273 passed, 48 warnings in 77.75s
```
Full suite re-run after all code changes; no failures.

### Browser verification (real Chrome via agent-browser)
- **Language/direction**: FA → `lang="fa" dir="rtl"` with sidebar on the right; EN → `lang="en" dir="ltr"` with sidebar on the left. Theme persists independently across language switches.
- **Theme**: on the unauthenticated login page and on authenticated pages, clicking dark changes computed `body`, `card`, `input`, `sidebar` and `topbar` colours, sets `data-theme="dark"` and `localStorage.copify-theme=dark`, and survives reload. Light values confirmed before the click.
- **Page sweep**: all 13 authenticated pages render without 500 errors (`/`, `/sources`, `/destinations`, `/routing`, `/channel-network`, `/queue`, `/review`, `/ads`, `/filters`, `/replacement`, `/telegram`, `/settings`, `/logs`).

### Responsive matrix
5 viewports × 13 pages × 2 language/theme configurations = **130 checks, 0 failures**:

| Viewport | FA / light | EN / dark |
|---|---|---|
| 1920×1080 | 13/13 no overflow, no clipped text | 13/13 no overflow, no clipped text |
| 1366×768 | 13/13 | 13/13 |
| 768×1024 | 13/13 | 13/13 |
| 390×844 | 13/13 | 13/13 |
| 360×800 | 13/13 | 13/13 |

Screenshots of the 360 px FA RTL `/ads` page and the 390 px EN dark `/queue` page were generated for visual reference.

### Release package
Rebuilt from committed source only (`git archive HEAD`): **0.28 MB / 121 entries**, down from 232 MB. Verified to contain the new `flash_i18n.py`, regression tests and 391-key translation files, with no nested `.git`, no virtualenv, no `.env`, no database or session files.

## 4. Remaining limitations

- **Live Telegram end-to-end publishing was not exercised.** It requires explicit user authorization and a designated test source/destination; no real messages were sent.
- **VPS deployment/testing was not started.** Target `169.40.32.163` is known, but the SSH password must be supplied interactively and is deliberately not stored.
- During rapid automated navigation the SSE endpoint `/api/events` returned occasional `429 TOO MANY REQUESTS` from the per-user stream cap. This is expected rate limiting, not a UI defect.
- No external font CDN or bundled Persian font is used; a system Persian-friendly font stack is in place.
