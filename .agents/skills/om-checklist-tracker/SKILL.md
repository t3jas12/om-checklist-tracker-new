---
name: om-checklist-tracker
description: >
  Guide for developing, testing, and operating the O&M Checklist Tracker web
  application in /home/t3ja5/O-M-Checklist-Tracker (om-checklist-tracker/).
  Use when editing Django models, views, forms, templates, static assets,
  checklist Excel/PDF import-export, DGPR solar generation analytics, automated
  email reports, the 3D India site map, or deployment/management workflows.
---

# O&M Checklist Tracker

Solar plant Operations & Maintenance (O&M) web application built with **Django 5.2** and **server-rendered HTML/CSS/vanilla JS** (no Node.js, npm, Vite, or Webpack build step). It manages daily equipment checklists, Daily Generation Performance Reports (DGPR), Liquid-Glass Solar Analytics, automated email digests, and a 3D India site map.

---

## 1. Repository Layout

- **Repo root**: `/home/t3ja5/O-M-Checklist-Tracker/`
  - `README.md` — Top-level architecture, routes, and setup notes.
  - `.github/workflows/deploy.yml` — GitHub Actions CI/CD (`Deploy Django to EC2`) triggered on `push` to `main` or `workflow_dispatch`; SSHes to `${EC2_USER}@${EC2_HOST}` with `EC2_SSH_KEY` and runs `bash ~/app/deploy.sh` (server script lives on EC2).
  - `.venv/` — Local Python `3.14.10` virtual environment.
  - `om-checklist-tracker/` — **Nested Django project root** (`manage.py` lives here). Run all `manage.py` commands from this directory.
    - `config/` — `settings.py`, `urls.py`, `wsgi.py`.
    - `checklist/`, `dgpr/`, `reports/` — Core Django apps.
    - `templates/`, `static/` — Server-rendered HTML templates, CSS, JS, GeoJSON, and vendored map libraries.
    - `requirements.txt`, `README.md`, `.gitignore`, `.env` (gitignored), `db.sqlite3` (gitignored).
    - `Trafo_Checklist_Nov_2026_Populated.xlsx` — Default sample workbook used by `import_checklist`.
    - Duplicate `.github/workflows/deploy.yml`, tracked runtime files (`server.log`, `server.err.log`, `server.pid`), and ad-hoc root helper/parser scripts (`check_site_user.py`, `check_templates.py`, `inspect_trafo.py`, `test_parser.py`, `test_pdf_extract.py`, `test_universal.py`, `verify_parser.py`).

---

## 2. Tech Stack & Runtime Configuration

Defined in `om-checklist-tracker/requirements.txt` and `om-checklist-tracker/config/settings.py`:

- **Runtime & Framework**: Python `3.14.10` (`.venv`), Django `5.2.19` (`Django>=5.2,<6.0`).
- **Database**: `dj-database-url>=2.3,<3.0` (`2.3.0`) defaulting to `sqlite:///.../om-checklist-tracker/db.sqlite3` (`conn_max_age=600`). PostgreSQL is supported via `DATABASE_URL` with `psycopg[binary]>=3.2,<4.0` (`3.3.9`).
- **WSGI & Static Files**: `gunicorn>=23.0,<24.0` (`23.0.0`) and `whitenoise>=6.8,<7.0` (`6.12.0`) with `WhiteNoiseMiddleware`, `STATICFILES_STORAGE = "whitenoise.storage.CompressedManifestStaticFilesStorage"`, `STATIC_URL = "/static/"`, `STATIC_ROOT = BASE_DIR / "staticfiles"`, `STATICFILES_DIRS = [BASE_DIR / "static"]`.
- **Spreadsheets & PDFs**:
  - `openpyxl>=3.1,<4.0` (`3.1.5` installed) — Excel import/export and Excel `DataValidation` dropdowns.
  - `reportlab>=4.2,<5.0` (`4.5.1` installed) — Landscape A4 PDF exports.
  - `pillow` (`13.0.0` installed in `.venv`, not listed explicitly in `requirements.txt`).
  - `xlrd>=2.0,<3.0` and `pdfplumber>=0.11,<1.0` are declared in `requirements.txt` for legacy `.xls` and PDF table import (with optional `soffice`/`libreoffice` CLI fallback in `checklist/services/workbook_import.py`), **but neither `xlrd` nor `pdfplumber` is currently installed in `.venv`**.
- **Time Zone & Session Security**:
  - `TIME_ZONE = "Asia/Kolkata"` (IST), `USE_I18N = True`, `USE_TZ = True`.
  - Django session auth (`LOGIN_URL = "login"`, `LOGIN_REDIRECT_URL = "dashboard"`, `LOGOUT_REDIRECT_URL = "login"`), no self-registration.
  - `checklist.middleware.SessionSecurityMiddleware` enforces a **300s (5-minute)** idle timeout (`SESSION_IDLE_TIMEOUT_SECONDS = 300`, `SESSION_COOKIE_AGE = 300`, `SESSION_SAVE_EVERY_REQUEST = True`) and sets `Cache-Control: no-store, no-cache, must-revalidate, max-age=0, private`, `Pragma: no-cache`, and `Expires: 0` on `/login/` and authenticated HTML views (paired with `pageshow`/`visibilitychange` reload guards in `templates/base.html` and `templates/registration/login.html`).
  - Security headers/flags: `SESSION_COOKIE_HTTPONLY = True`, `CSRF_COOKIE_HTTPONLY = True`, `SECURE_CONTENT_TYPE_NOSNIFF = True`, `X_FRAME_OPTIONS = "DENY"`, `SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")`.
- **Environment Variables**:
  - Django/DB: `DJANGO_SECRET_KEY`, `DJANGO_DEBUG` (default `"1"`), `DJANGO_ALLOWED_HOSTS` (default `"localhost,127.0.0.1,testserver"`), `DJANGO_CSRF_TRUSTED_ORIGINS` (defaults to `https://<host>` for non-local `ALLOWED_HOSTS`), `DATABASE_URL`.
  - Email/SMTP: `EMAIL_HOST`, `EMAIL_PORT` (`587`), `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `EMAIL_USE_TLS` (`"1"`), `EMAIL_USE_SSL` (`"0"`), `EMAIL_TIMEOUT` (`20`), `DEFAULT_FROM_EMAIL`, `EMAIL_BACKEND` (defaults to `smtp.EmailBackend` when `EMAIL_HOST` is set, else `console.EmailBackend`).
  - **Important**: `python-dotenv` is **not** installed or loaded in `manage.py`, `config/wsgi.py`, or `config/settings.py`. `settings.py` reads `os.environ` directly, so local `.env` is not auto-loaded unless exported into the shell/service environment.

---

## 3. URL Routing & Django Apps

`om-checklist-tracker/config/urls.py` mounts:
- `django-admin/` → Django built-in admin
- `dgpr/` → `dgpr.urls` (`app_name = "dgpr"`)
- `reports/` → `reports.urls` (`app_name = "reports"`)
- `""` → `checklist.urls`

### 3.1 `checklist` (`om-checklist-tracker/checklist/`)

- **Models (`checklist/models.py`)**:
  - `Site`, `SiteEquipment`, `UserSite` (1:1 operator-to-site assignment), `SiteIncharge` (named site operators/incharges sharing a `UserSite` login, with `photo_data_uri` and `site_description`, selected via `templates/checklist/_incharge_picker.html`).
  - `ChecklistTemplate` (unique `(name, version)`, `category`, `document_number`, `company`, `equipment_name`), `ChecklistItem` (`AnswerType`: `number`, `boolean`, `text`, `choices`), `SiteChecklist` (site-template assignment with `category` override and `position` ordering).
  - `Submission` (unique `(site, template, checklist_date)`, `is_on_time`, `signer_name`, `equipment_snapshot`), `Answer` (unique `(submission, item)`).
  - `GlobalSettings` (singleton `pk=1`: IST `deadline` default `17:00`, reward toggles, daily/combo points, Silver/Gold thresholds).
  - `ChecklistDatePermission` (admin backfill/refill grants; auto-expires at `GlobalSettings.deadline` on `active_until_date`).
  - `MonthlyRewardRecord` (unique `(site, year, month)` dispatch tracking).
  - `MapSite` (lat/lon + `generation_mwh` for the 3D India map; 4 defaults seeded in `checklist/migrations/0011_seed_default_map_sites.py`).
- **Core Workflows & Routes (`checklist/views.py`, `checklist/urls.py`, `checklist/forms.py`)**:
  - **Role split**: `is_admin(user)` checks `user.is_staff`; operators are restricted to their `UserSite`.
  - **Two-step submission**: `/checklist/` (`checklist_form`) validates and stores a draft in `request.session`, rendering `checklist_preview.html`; `/checklist/finalize/` (`finalize_checklist`) renders `checklist_lockin.html` and persists `Submission` + `Answer` inside `transaction.atomic()` with `select_for_update()` and server-side IST cutoff checks (`can_user_edit_checklist_date()`).
  - **Ordering**: `SiteChecklist.position == 0` allows any order; positive integers enforce sequential completion (lowest pending `position` first).
  - **Operator & Review routes**: `/`, `/login/`, `/logout/`, `/checklist/`, `/checklist/finalize/`, `/submissions/<id>/review/`, `/submissions/<id>/excel/`, `/history/`, `/history/delete/`, `/history/export/monthly/<file_type>/`, `/rewards/`.
  - **Admin & Analytics routes**: `/executive-summary/`, `/analytics/`, `/api/analytics/`, `/api/analytics/inverter-remark/`, `/admin-settings/`, `/api/map-sites/`, `/manage/users/`, `/manage/users/rewards/toggle/`, `/manage/users/<id>/edit|delete/`, `/manage/sites/...` (site CRUD, equipment, checklist assignment/category), `/manage/checklists/...` (upload, preview, edit, item add/delete, template delete), `/manage/permissions/...`, `/admin/export/monthly/<file_type>/`, `/admin/submissions/<id>/<file_type>/`.
  - **Sibling cloning & diff propagation**: Uploading/editing checklists can clone sibling templates and propagate item diffs (`_clone_sibling_checklists_on_upload`, `_apply_diff_to_sibling_templates`).
  - **Credential management**: `AdminCredentialChangeForm` in `checklist/forms.py` reserves username `deadcalm` and requires passcode verification.
- **Services, Template Tags & Commands**:
  - `checklist/services/workbook_import.py` — Strategy 1 (standard tables) and Strategy 2 (equipment/component matrix tables); parses `.xlsx`/`.xlsm`/`.ods`/`.xlsb`/`.xls`/`.xlx`/XML/HTML/CSV/TSV/PDF and extracts Excel `data_validations` dropdown options.
  - `checklist/services/summary.py` — Inverter `choices` summarization (`Operational` / `Non Operational` / `Spare`), numeric bound parsing (`check_numeric_standard`), executive summary & issues aggregation (`inspect_submission_issues`).
  - `checklist/services/exports.py` — Single-submission and monthly/date-range Excel (`openpyxl`, including `Issues & Observations Register` and `Comments & Remarks` sheets) and landscape A4 PDF (`reportlab`).
  - `checklist/services/rewards.py` — Monthly on-time checklist + DGPR reward points (`evaluate_site_monthly_rewards`, `evaluate_user_reward_history`, `evaluate_fleet_user_rankings`).
  - `checklist/templatetags/checklist_tags.py` — `strip_talf_prefix`, `operator_header_profile`, `get_item`, `get_comment`.
  - `checklist/management/commands/` — `create_admin`, `import_checklist`.

### 3.2 `dgpr` & Solar Analytics (`om-checklist-tracker/dgpr/`)

- **Access Control (`dgpr/models.py`)**: `can_access_dgpr(user, site=None)` grants access to all `is_staff` admins, and to operators only when their active `UserSite` has at least one active `DgprInverter`. Date editing checks `can_user_edit_dgpr_date()`.
- **Models (`dgpr/models.py`)**: `DgprSiteSetting` (`tariff_inr`), `DgprMonthlyTarget` (`projected_pr`, `projected_generation_kwh`, `projected_gii`), `DgprInverter` (`sr_no`, `name`, `inverter_capacity_kw`, `total_modules`, `module_wp_kw`, `dc_capacity`), `DgprDailyRecord` (`irradiation`, `net_billed`, `filled_by`, `best_inverter_reason`, `worst_inverter_reason`, `is_on_time`, `filed_at`), `DgprInverterGeneration` (`generation_kwh`, `modules_cleaned`), `DgprDatePermission`, `DgprLowestInverterRemark` (monthly remark per `(site, year, month)`).
- **Routes (`dgpr/urls.py`)**: `/dgpr/` (`dashboard`), `/dgpr/daily/save/`, `/dgpr/lowest-remark/save/`, `/dgpr/settings/save/`, `/dgpr/setup/`, `/dgpr/setup/inverter/add/`, `/dgpr/setup/inverter/<id>/delete/`, `/dgpr/import/`, `/dgpr/export/xlsx/`, `/dgpr/permissions/grant/`, `/dgpr/permissions/<id>/revoke/`.
- **Services & Tags**:
  - `dgpr/services/calculations.py` — `compute_monthly_dgpr` builds the 6 daily/monthly performance views (`GENERATION`, `KWH-KWPDC`, `Difference Vs Average`, `Gen Loss Vs Average`, `Gen. Loss Vs Top Performing Inv`, `Daily CUF`), plus `compute_dgpr_period_pulse`.
  - `dgpr/services/analytics.py` — `build_solar_analytics_payload` and `build_monthly_comparison` power `/analytics/` and `/api/analytics/` (Overview, Generation, Compliance, and Inverters tabs); `/api/analytics/inverter-remark/` is handled by `checklist/views.py:save_inverter_remark` updating `DgprLowestInverterRemark`.
  - `dgpr/services/importer.py` — `import_dgpr_generation_sheet` imports `GENERATION` and optional `Cleaning Register` sheets from Excel/CSV.
  - `dgpr/services/exports.py` — `build_dgpr_excel_bytes` generates a formula-based **8-sheet** `.xlsx` workbook (`GENERATION`, `Difference Vs Average`, `KWH-KWPDC`, `Gen Loss Vs Average`, `Gen. Loss Vs Top Performing Inv`, `Daily CUF`, `Summary`, `Cleaning Register`).
  - `dgpr/templatetags/dgpr_tags.py` — `has_dgpr_access`, `get_item`, `as_pct`.

### 3.3 `reports` (`om-checklist-tracker/reports/`)

- **Models (`reports/models.py`)**:
  - `DailyReportSettings` (singleton `pk=1`: daily `enabled`/`send_time`, `checklist_date_offset`, `dgpr_date_offset`, `weekly_enabled`/`weekly_day`/`weekly_send_time`, `monthly_enabled`/`monthly_day`/`monthly_send_time`, `include_checklist`, `include_dgpr`, `attach_checklist_excel`, `attach_dgpr_excel`, `send_when_no_submissions`).
  - `DailyReportRecipient` (`all_sites` or M2M `sites`, `receive_checklist`, `receive_dgpr`, `receive_weekly`, `receive_monthly`, `alert_only`).
  - `DailyReportLog` (`report_date`, `report_kind`, `trigger_source`, `status` — audit log & duplicate-send guard).
- **Routes, Services & Command (`reports/urls.py`, `reports/services/`, `reports/management/commands/send_daily_summary.py`)**:
  - Routes: `/reports/mail/`, `/reports/mail/preview/`, `/reports/mail/preview-weekly/`, `/reports/mail/preview-monthly/`, `/reports/mail/recipients/<id>/edit|toggle|delete/`.
  - `reports/services/digest.py` — `build_daily_digest`, `build_weekly_digest`, `build_monthly_digest`, `digest_needs_attention`.
  - `reports/services/mailer.py` — Multipart HTML/text emails (`templates/reports/*_digest_email.{html,txt}`) with inline CID sunburst logo (`static/company-logo-sunburst.png`) and optional Excel attachments.

---

## 4. Frontend, Theme, 3D India Map & Analytics UI

- **Templates (`om-checklist-tracker/templates/`)**:
  - `base.html` — Global navigation, `om-site-theme` light/dark toggle (`localStorage` + `data-theme`), and idle-timeout/BFCache guards.
  - `registration/login.html` — Loads Google Fonts (`Inter`, `JetBrains Mono`), `components/india_site_map.html`, and BFCache `pageshow` reload.
  - `checklist/*.html` — **24 HTML files**: 20 page templates (including `analytics.html` loading Google Fonts `Manrope`) and 4 partials (`_executive_site_cards.html`, `_fleet_ranking_panel.html`, `_incharge_picker.html`, `_operator_sidebar.html`).
  - `dgpr/` (`dashboard.html`, `setup.html`) and `reports/` (`mail_settings.html`, `edit_recipient.html`, `*_digest_email.{html,txt}`).
- **Static Assets (`om-checklist-tracker/static/`)**:
  - CSS: `app.css`, `css/india-site-map.css`, `css/solar-analytics.css`.
  - JS: `js/sites-config.js` (`window.INDIA_SITE_MAP_CONFIG` fallback), `js/india-site-map.js` (`IndiaSiteMap` using `deck._GlobeView` / `deck.MapView`, `GeoJsonLayer` fetching `/static/data/india-states.geojson`, `/static/data/world-land.geojson`, and `GET /api/map-sites/`), and `js/solar-analytics.js` (`SolarAnalyticsApp`: Overview/Generation/Compliance/Inverters tabs, Frost slider, theme sync, fetches `/api/analytics/` and renders inverter remarks read-only).
  - Vendored & Media: `vendor/maplibre-gl.js` (v4.7.1), `vendor/maplibre-gl.css`, `vendor/deck.gl.min.js`, `company-logo.png`, `company-logo-sunburst.png`.

---

## 5. Common Commands & Baseline

Run from `/home/t3ja5/O-M-Checklist-Tracker/om-checklist-tracker/` using `/home/t3ja5/O-M-Checklist-Tracker/.venv/bin/python`:

```bash
# System check
/home/t3ja5/O-M-Checklist-Tracker/.venv/bin/python manage.py check

# Apply migrations & collect static assets
/home/t3ja5/O-M-Checklist-Tracker/.venv/bin/python manage.py migrate
/home/t3ja5/O-M-Checklist-Tracker/.venv/bin/python manage.py collectstatic --noinput

# Run local dev server
/home/t3ja5/O-M-Checklist-Tracker/.venv/bin/python manage.py runserver

# Canonical test suite (discovers 84 tests across checklist, dgpr, reports)
/home/t3ja5/O-M-Checklist-Tracker/.venv/bin/python -B manage.py test checklist dgpr reports

# Management commands
/home/t3ja5/O-M-Checklist-Tracker/.venv/bin/python manage.py create_admin <username> [--email EMAIL] [--password PASS]
/home/t3ja5/O-M-Checklist-Tracker/.venv/bin/python manage.py import_checklist [workbook] [--site "Site Name"]
/home/t3ja5/O-M-Checklist-Tracker/.venv/bin/python manage.py send_daily_summary [--date YYYY-MM-DD] [--weekly] [--monthly] [--force] [--dry-run] [--to EMAIL]
```

**Observed test baseline & runner caveats**:
- `manage.py test checklist dgpr reports` discovers **84 tests** (`checklist/tests.py`: 64; `dgpr/tests.py`: 11; `reports/tests.py`: 9).
- In the local `.venv`, `xlrd` and `pdfplumber` are not installed, which causes 1 error (`ModuleNotFoundError: No module named 'xlrd'`) in `WmsChecklistDynamicDropdownTests.test_upload_semicolon_csv_pdf_table_xml_html_and_xls_fallback_without_libreoffice`; 2 `dgpr` tests skip when optional sample Excel fixtures are absent on disk; `WhiteNoise` emits a benign warning if `staticfiles/` has not been collected.
- Running bare `manage.py test` without app labels also imports root-level `om-checklist-tracker/test_pdf_extract.py` during discovery, executing its top-level print statement.

---

## 6. Guardrails

- **Secrets & Local State**: Never commit or expose `.env`, `db.sqlite3`, credentials, or passcode verification literals (such as fallback verification values in `checklist/forms.py`).
- **Server-Side Integrity**: Keep IST cutoff checks (`can_user_edit_checklist_date`, `can_user_edit_dgpr_date`), `UserSite`/`can_access_dgpr` role isolation, and atomic `Submission` lock-in enforced server-side.
- **Session & Cache Headers**: Preserve `SessionSecurityMiddleware` 300s idle timeout and `no-store` headers on `/login/` and authenticated HTML responses.
- **Static Manifest**: After editing files under `static/` when running with `WhiteNoise`, run `collectstatic` before serving production/manifest static files.
