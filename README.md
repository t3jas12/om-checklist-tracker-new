# ☀️ O&M Checklist Tracker & Solar Operations Portal

![Django](https://img.shields.io/badge/Django-5.x-092E20?style=flat-square&logo=django)
![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![MapLibre](https://img.shields.io/badge/Map-deck.gl%20%2B%20MapLibre-2563EB?style=flat-square)
![Timezone](https://img.shields.io/badge/Timezone-IST%20(Asia%2FKolkata)-F59E0B?style=flat-square)

A full-stack **Operations & Maintenance (O&M)** platform for solar power plants—combining daily equipment checklists, Daily Generation & Performance Reports (**DGPR**), an interactive **3D/2D India Operations Site Map**, **Liquid-Glass Solar Analytics**, and **automated daily/weekly email reporting**.

---

## ✨ Key Features

- **🗺️ Interactive 3D/2D India Operations Site Map (`/login/`)**
  - Built with `deck.gl` & `maplibre-gl` featuring a 2D/3D toggle, India state boundaries on zoom, and a 3D sun/globe zoom-out view.
  - Dynamic site pillars & generation bars managed from **Admin Settings → 3D India Map Sites**.
- **📋 Daily O&M Checklists (`checklist`)**
  - Site-wise daily submissions for Inverters, Transformers, WMS & SCADA, and HT/LT Panels.
  - Cutoff-time tracking (`23:00 IST`), operator rewards/points, and inline admin review.
- **⚡ DGPR — Daily Generation & Performance Reports (`dgpr`)**
  - Per-site inverter generation, irradiation, net billed energy, and modules cleaned.
  - Daily **Reason for Best Performance** & **Reason for Worst Performance** remarks, plus monthly lowest-performing inverter remarks.
  - Excel/CSV bulk import & export.
- **📊 Liquid-Glass Solar Analytics (`/analytics/`, Admin-only)**
  - **Overview**: Target Achievement ring, Monthly Generation (multi-year, quarterly, half-year, and custom filters), Site Health & PR Breakdown (custom date range & multi-site checkbox filter), and Site Comparison (Plant Gen, Net Billed, Yield with MoM % delta).
  - **Generation, Compliance & Inverters**: `1d`/`7d`/`14d`/`30d`/`90d` & monthly filters, site-wise inverter donut charts, sorting (`Serial`, `Highest %`, `Lowest %`), and daily/monthly inverter remarks.
- **📧 Automated Mail Reports (`reports`)**
  - Configurable daily & weekly summary email pipeline with SMTP settings and recipient management.

---

## 🏗️ System Architecture & Data Flow

```mermaid
flowchart LR
    subgraph Users["👥 Users"]
        SU["Site User"]
        AD["Fleet Admin"]
    end

    subgraph Portal["☀️ O&M Tracker (Django)"]
        CHK["📋 Checklists\n(Inverters, Trafo, WMS, HT/LT)"]
        DGPR["⚡ DGPR\n(Gen, Irradiation, Best/Worst Remarks)"]
        MAP["🗺️ 3D/2D India Map\n(MapSite Coordinates & MWh)"]
        ANA["📊 Solar Analytics\n(Overview, Gen, Compliance, Inverters)"]
        MAIL["📧 Mail Reports\n(Daily & Weekly SMTP)"]
    end

    DB[("🗄️ Database\n(SQLite / Production DB)")]

    SU --> CHK
    SU --> DGPR
    AD --> MAP
    AD --> ANA
    AD --> MAIL
    CHK --> DB
    DGPR --> DB
    MAP --> DB
    DB --> ANA
    DB --> MAIL
```

---

## 🧭 Key Routes & Access

| Route | Module | Access | Purpose |
| :--- | :--- | :--- | :--- |
| `/login/` | `checklist` | Public | Sign-in + Interactive 3D/2D India Operations Site Map |
| `/` | `checklist` | All Users | Main O&M Dashboard & Daily Checklist Status |
| `/dgpr/` | `dgpr` | All Users | Daily DGPR Entry, Best/Worst Inverter Remarks & Excel Export |
| `/analytics/` | `dgpr` / `checklist` | Admin Only | Liquid-Glass Solar Analytics (Overview, Gen, Compliance, Inverters) |
| `/reports/mail/` | `reports` | Admin Only | Automated Daily & Weekly Email Report Settings |
| `/admin-settings/` | `checklist` | Admin Only | Cutoff Time, Rewards, Credentials & 3D India Map Sites |

---

## 📁 Project Structure

```text
om-checklist-tracker-new/
├── README.md                          # Repository overview & standard documentation
└── om-checklist-tracker/              # Django project root
    ├── manage.py                      # Django CLI entrypoint
    ├── requirements.txt               # Python dependencies
    ├── config/                        # Project settings, root URLs, WSGI
    │   ├── settings.py
    │   ├── urls.py
    │   └── wsgi.py
    ├── checklist/                     # Core O&M checklists, auth, admin settings & analytics views
    │   ├── models.py                  # Site, MapSite, Submission, GlobalSettings, SiteIncharge
    │   ├── views.py                   # Dashboard, login, admin settings, analytics_dashboard, analytics_data_json
    │   ├── forms.py
    │   ├── urls.py
    │   ├── services/                  # Checklist parsing & helper services
    │   ├── management/                # Custom Django management commands
    │   └── migrations/
    ├── dgpr/                          # Daily Generation & Performance Reports
    │   ├── models.py                  # DgprDailyRecord, DgprInverter, DgprInverterGeneration, DgprLowestInverterRemark
    │   ├── views.py                   # DGPR dashboard, daily entry, Excel import/export
    │   ├── forms.py
    │   ├── urls.py
    │   ├── services/
    │   │   └── analytics.py           # Solar Analytics aggregation engine
    │   └── migrations/
    ├── reports/                       # Automated daily & weekly email reporting
    │   ├── models.py                  # DailyReportSettings, DailyReportRecipient
    │   ├── views.py
    │   ├── forms.py
    │   ├── urls.py
    │   ├── services/
    │   ├── management/
    │   └── migrations/
    ├── static/                        # Frontend assets
    │   ├── app.css                    # Core application styles
    │   ├── css/                       # Liquid-glass analytics & component styles
    │   ├── js/
    │   │   ├── solar-analytics.js     # Analytics dashboard & charts
    │   │   └── ...                    # 3D/2D India Site Map & UI scripts
    │   ├── data/                      # GeoJSON / static map data
    │   └── vendor/                    # Vendored frontend libraries
    └── templates/                     # Django HTML templates
        ├── base.html
        ├── registration/              # Login & 3D India Site Map layout
        ├── checklist/                 # Dashboard, Analytics, Admin Settings, Users
        ├── dgpr/                      # DGPR daily entry & reporting templates
        ├── reports/                   # Mail report configuration templates
        └── components/                # Reusable template partials
```

---

## 🚀 Local Development Setup

1. **Navigate to the Django project root**:
   ```powershell
   cd om-checklist-tracker
   ```

2. **Activate the virtual environment & install dependencies**:
   ```powershell
   .\.venv\Scripts\activate
   pip install -r requirements.txt
   ```

3. **Apply database migrations**:
   ```powershell
   python manage.py migrate
   ```

4. **Run the development server**:
   ```powershell
   python manage.py runserver 127.0.0.1:8000
   ```
   Open **http://127.0.0.1:8000/** in your browser.

---

## ⚙️ Deployment & Operations Notes

- **Timezone**: Configured for `Asia/Kolkata` (IST).
- **Render / Gunicorn**: Set `WEB_CONCURRENCY=1` on low-memory instances to prevent worker OOM kills.
- **Database**: Uses SQLite locally (`db.sqlite3`); always run `python manage.py migrate` after pulling new changes.
