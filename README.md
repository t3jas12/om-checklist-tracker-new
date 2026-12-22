# ☀️ O&M Checklist Tracker & Solar Operations Portal

![Django](https://img.shields.io/badge/Django-5.x-092E20?style=flat-square&logo=django)
![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat-square&logo=python&logoColor=white)
![MapLibre](https://img.shields.io/badge/Map-deck.gl%20%2B%20MapLibre-2563EB?style=flat-square)
![Timezone](https://img.shields.io/badge/Timezone-IST%20(Asia%2FKolkata)-F59E0B?style=flat-square)
![Android](https://img.shields.io/badge/Companion-Android%20App-3DDC84?style=flat-square&logo=android&logoColor=white)

A full-stack **Operations & Maintenance (O&M)** platform for solar power plants—combining daily equipment checklists, **Inverter PV Matrix** tracking, **Daily Generation & Performance Reports (DPGR)** with **25-year projection sheets**, **Offline Capacity (kW DC)** analytics, repeated-issue alerts, an interactive **3D/2D India Operations Site Map**, **Liquid-Glass Solar Analytics**, and **automated email reporting**.

---

## ✨ Key Features

- **🗺️ Interactive 3D/2D India Operations Site Map (`/login/`)**
  - Built with `deck.gl` & `maplibre-gl` featuring a 2D/3D toggle, India state boundaries on zoom, and a 3D sun/globe zoom-out view.
  - Dynamic site pillars & generation bars managed from **Admin Settings → 3D India Map Sites**.
- **📋 Daily O&M Checklists (`checklist`)**
  - Site-wise daily submissions for Inverters, Transformers, WMS & SCADA, and HT/LT Panels.
  - **Inverter PV Matrix**: Supports custom inverter sheet names (e.g. `LT-1 INV-1`) and automatically blanks **String Configuration** for `Spare` rows in both the portal and Excel exports.
  - **Site Status Table**: Simplified remaining-checklist count (with a minimalistic green tick `completed` badge at 0 remaining) and a theme-matched hover popover showing Done/Pending per checklist.
  - Cutoff-time tracking (`IST`), operator rewards/points, site photo gallery slideshow, and inline admin review.
- **📉 Offline Capacity (kW DC) KPI (`/api/offline-capacity/`)**
  - 4th KPI card on the Admin dashboard combining non-operational strings and offline inverters using exact `modules × module_kw` values from the Inverter PV Matrix.
  - **No double-counting**: when an entire inverter is offline, its full capacity is counted once rather than also summing its individual strings.
  - Live **Site** (`All Sites` or specific site) and **Date** (`Latest` / `Today` / custom date) filters.
- **🚨 Repeated-Issue Alerts**
  - Automatically surfaces checklist issues repeated for more than 2 days at a site with a site-wise filter and **Resolved / Not Resolved** status toggle on both Admin and Site User dashboards.
- **⚡ DPGR — Daily Generation & Performance Reports (`dgpr`)**
  - Per-site inverter generation, irradiation (GII), net billed energy, and modules cleaned.
  - **25-Year Projection Sheet Upload**: Upload site-wise `.xlsx` projection workbooks under **DPGR → Settings** to populate exact monthly Projected PR (%), Generation, and GII, with **Edit Month** and **Delete All Projections** controls.
  - Daily **Reason for Best Performance** & **Reason for Worst Performance** remarks, plus monthly lowest-performing inverter remarks.
  - Excel/CSV bulk import & export.
- **📊 Liquid-Glass Solar Analytics (`/analytics/`, Admin-only)**
  - **Defaults to MTD (Month Till Date)** with an explicit **`MTD`** button in the top range bar (`1d | 7d | 14d | 30d | MTD | 90d | Calendar`).
  - **Overview** (aligned 2×2 graph grid):
    - **Inverter Export** & **Target Achievement** ring
    - **Specific Yield**, **Average Irradiation**, & **Maximum Irradiation** (3-column KPI card with independent period/plant filters)
    - **Site Comparison** (`Gen Yield` / `Export Yield` with MoM % delta)
    - **Plant PR(%)** with `Month`, `Q1`–`Q4`, `H1`–`H2`, `Full Year`, custom dates, and multi-site filter
    - **Generation Comparison** (multi-year, quarterly, half-year, and custom filters)
  - **Generation, Compliance & Inverters**: Site-wise inverter donut charts, sorting (`Serial`, `Highest %`, `Lowest %`), 7-day compliance default, and daily/monthly inverter remarks.
- **📧 Automated Mail Reports (`reports`)**
  - Configurable daily & weekly summary email pipeline with SMTP settings and recipient management.
- **📱 Android Companion App (`android-app/`)**
  - Kotlin/Gradle Android client project alongside the Django backend.

---

## 🏗️ System Architecture & Data Flow

```mermaid
flowchart LR
    subgraph Users["👥 Users & Clients"]
        SU["Site User"]
        AD["Fleet Admin"]
        MOB["Android App"]
    end

    subgraph Portal["☀️ O&M Tracker (Django 5)"]
        CHK["📋 Checklists & PV Matrix\n(Inverters, Trafo, WMS, HT/LT)"]
        OFF["📉 Offline Capacity Engine\n(kW DC, no double-counting)"]
        ALR["🚨 Repeated-Issue Alerts\n(> 2 Days)"]
        DGPR["⚡ DPGR & Projections\n(Gen, GII, 25-Yr Targets)"]
        MAP["🗺️ 3D/2D India Map\n(MapSite Coordinates)"]
        ANA["📊 Solar Analytics\n(MTD, Overview, Gen, Inv)"]
        MAIL["📧 Mail Reports\n(Daily & Weekly SMTP)"]
    end

    DB[("🗄️ Database\n(SQLite / Production DB)")]
    XLSX[("📄 Excel Workbooks\n(Import / Export)")]

    SU --> CHK
    SU --> DGPR
    MOB --> CHK
    AD --> MAP
    AD --> ANA
    AD --> MAIL
    AD --> OFF
    CHK --> DB
    CHK --> OFF
    CHK --> ALR
    DGPR --> DB
    MAP --> DB
    DB --> ANA
    DB --> MAIL
    XLSX <--> CHK
    XLSX <--> DGPR
```

---

## 🔄 Key Workflows & Logic Flowcharts

### 1. Offline Capacity (kW DC) Calculation

```mermaid
flowchart TD
    A["Request: /api/offline-capacity/?site=...&mode=..."] --> B["Fetch INVERTER_MATRIX Submission\n(Latest, Today, or Exact Date)"]
    B --> C{"Submission\nexists?"}
    C -- No --> D["Return 0.00 kW DC\n(has_data: false)"]
    C -- Yes --> E["Iterate each Inverter in matrix_spec"]
    E --> F["Filter out Spare rows\nCompute row kW = modules × module_kw"]
    F --> G{"Entire Inverter Offline?\n(Healthiness off OR all active strings off)"}
    G -- Yes --> H["Add full Inverter kW DC ONCE\n(Prevents double-counting)"]
    G -- No --> I["Add only Non-Operational string kW DC"]
    H --> J["Sum Site & Fleet Totals"]
    I --> J
    J --> K["Return JSON to 4th Admin KPI Card"]
```

### 2. Daily O&M Checklist & Repeated-Issue Alert Lifecycle

```mermaid
flowchart TD
    A["Site User opens Dashboard"] --> B["Fill Daily Checklist / Inverter PV Matrix"]
    B --> C{"Before Daily Cutoff\n(IST)?"}
    C -- Yes --> D["Submit (is_on_time = True)"]
    C -- No --> E{"Admin Date Permission\ngranted?"}
    E -- Yes --> F["Submit Late (is_on_time = False)"]
    E -- No --> G["Locked for Today"]
    D --> H["Admin Site Status Table updates\n(0 remaining → ✓ completed)"]
    F --> H
    H --> I{"Issue repeated\n> 2 days?"}
    I -- Yes --> J["Surface in Alerts Panel\n(Admin & Site User)"]
    J --> K["Toggle Resolved / Not Resolved"]
    I -- No --> L["No Alert"]
```

### 3. DPGR & 25-Year Projection Pipeline

```mermaid
flowchart LR
    U1["Upload 25-Yr\nProjection (.xlsx)"] --> P1["parse_projection_workbook()\n(Exact monthly values)"]
    P1 --> T[("DgprMonthlyTarget\n(year, month, PR, Gen, GII)")]
    U2["Daily DPGR Entry\n(Inverter kWh, GII, Net Billed)"] --> D[("DgprDailyRecord")]
    T --> KPI["Admin KPIs & Target Achievement\n(MTD vs Projected)"]
    D --> KPI
    D --> ANA["Solar Analytics Engine\n(dgpr/services/analytics.py)"]
    T --> ANA
```

---

## 🗄️ Core Data Model

```mermaid
erDiagram
    SITE ||--o{ SUBMISSION : has
    SITE ||--o{ SITE_CHECKLIST : assigns
    SITE ||--o{ DGPR_DAILY_RECORD : logs
    SITE ||--o{ DGPR_MONTHLY_TARGET : targets
    SITE ||--o{ DGPR_INVERTER : contains
    SITE ||--o{ SITE_GALLERY_PHOTO : displays
    CHECKLIST_TEMPLATE ||--o{ CHECKLIST_ITEM : defines
    CHECKLIST_TEMPLATE ||--o{ SUBMISSION : instantiates
    SUBMISSION ||--o{ ANSWER : records
    CHECKLIST_ITEM ||--o{ ANSWER : answered_by
    DGPR_DAILY_RECORD ||--o{ DGPR_INVERTER_GENERATION : tracks
    DGPR_INVERTER ||--o{ DGPR_INVERTER_GENERATION : produces
```

---

## 🧭 Key Routes & API Endpoints

| Route | Module | Access | Purpose |
| :--- | :--- | :--- | :--- |
| `/login/` | `checklist` | Public | Sign-in + Interactive 3D/2D India Operations Site Map |
| `/` | `checklist` | All Users | Main O&M Dashboard, 4 KPI Cards, Site Status & Alerts |
| `/api/offline-capacity/` | `checklist` | Admin Only | Live Offline Capacity (kW DC) filtered by site & date |
| `/alerts/toggle/` | `checklist` | Authenticated | Toggle Resolved / Not Resolved on repeated-issue alerts |
| `/dgpr/` | `dgpr` | All Users | Daily DPGR Entry, Remarks, Settings & Excel Export |
| `/dgpr/settings/upload-projection/` | `dgpr` | Admin Only | Upload 25-year site projection workbook (`.xlsx`) |
| `/dgpr/settings/delete-projections/` | `dgpr` | Admin Only | Clear all uploaded monthly projections for a site |
| `/analytics/` | `dgpr` / `checklist` | Admin Only | Liquid-Glass Solar Analytics (MTD default, Overview, Gen, Compliance, Inverters) |
| `/api/analytics/` | `checklist` | Admin Only | JSON aggregation endpoint powering Solar Analytics |
| `/reports/mail/` | `reports` | Admin Only | Automated Daily & Weekly Email Report Settings |
| `/admin-settings/` | `checklist` | Admin Only | Cutoff Time, Rewards, Credentials, Site Gallery & 3D Map Sites |

---

## 📁 Project Structure

```text
om-checklist-tracker-new/
├── README.md                          # Repository overview & architecture documentation
├── .github/workflows/                 # CI/CD deployment & automated DB backups
│   ├── deploy.yml
│   └── backup-db.yml
├── android-app/                       # Kotlin/Gradle Android companion app
└── om-checklist-tracker/              # Django project root
    ├── manage.py                      # Django CLI entrypoint
    ├── requirements.txt               # Python dependencies
    ├── config/                        # Project settings, root URLs, WSGI
    │   ├── settings.py
    │   ├── urls.py
    │   └── wsgi.py
    ├── checklist/                     # Core O&M checklists, auth, alerts & admin dashboard
    │   ├── models.py                  # Site, MapSite, Submission, Answer, GlobalSettings, SiteGalleryPhoto
    │   ├── views.py                   # Dashboard, offline_capacity_json, analytics views, alerts
    │   ├── urls.py
    │   ├── services/
    │   │   ├── inverter_matrix.py     # Multi-sheet Inverter PV Matrix parser & exporter
    │   │   ├── offline_capacity.py    # Offline Capacity (kW DC) calculator (no double-counting)
    │   │   ├── exports.py             # Checklist Excel/PDF exports
    │   │   ├── portfolio.py           # Live portfolio summary metrics
    │   │   ├── rewards.py             # Monthly operator reward rankings
    │   │   ├── summary.py             # Submission choice summaries
    │   │   └── workbook_import.py     # Template workbook importer
    │   └── migrations/
    ├── dgpr/                          # Daily Generation & Performance Reports
    │   ├── models.py                  # DgprDailyRecord, DgprInverter, DgprMonthlyTarget
    │   ├── views.py                   # DGPR dashboard, daily entry, projections upload/delete
    │   ├── urls.py
    │   ├── services/
    │   │   ├── analytics.py           # Solar Analytics aggregation engine
    │   │   ├── calculations.py        # PR, CUF & yield formulas
    │   │   ├── projections.py         # 25-year projection workbook parser
    │   │   ├── importer.py            # DPGR Excel importer
    │   │   └── exports.py             # DPGR Excel exporter
    │   └── migrations/
    ├── reports/                       # Automated daily & weekly email reporting
    │   ├── models.py
    │   ├── views.py
    │   ├── urls.py
    │   ├── services/
    │   └── management/
    ├── static/                        # Frontend assets
    │   ├── app.css                    # Core styles (including .is-kpi-4 responsive grid)
    │   ├── css/solar-analytics.css    # Liquid-glass analytics layout (2x2 overview grid)
    │   ├── js/solar-analytics.js      # Analytics dashboard, MTD default & charts
    │   ├── data/                      # GeoJSON / static map data
    │   └── vendor/                    # Vendored frontend libraries
    └── templates/                     # Django HTML templates
        ├── base.html
        ├── registration/              # Login & 3D India Site Map layout
        ├── checklist/                 # Admin/User dashboards, Analytics, Settings, Users
        ├── dgpr/                      # DGPR daily entry, Settings & Projections UI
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

## 🌿 Git Workflow

```bash
# 1. Switch to main and pull latest changes
git checkout main
git pull origin main

# 2. Create a feature branch
git checkout -b my-feature-branch

# 3. Stage, commit, and push
git add -A
git commit -m "Describe your change"
git push -u origin my-feature-branch
```

Then open a **Pull Request** on GitHub to merge into `main`.

---

## ⚙️ Deployment & Operations Notes

- **Timezone**: Configured for `Asia/Kolkata` (IST).
- **CI/CD**: Automated deployment via `.github/workflows/deploy.yml` and scheduled DB backups via `.github/workflows/backup-db.yml`.
- **Render / Gunicorn**: Set `WEB_CONCURRENCY=1` on low-memory instances to prevent worker OOM kills.
- **Database**: Uses SQLite locally (`db.sqlite3`); always run `python manage.py migrate` after pulling new changes.
