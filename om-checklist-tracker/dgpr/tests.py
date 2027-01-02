import io
import os
import shutil
import subprocess
import tempfile
from datetime import date
from pathlib import Path

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from openpyxl import load_workbook

from checklist.models import Site, UserSite
from dgpr.models import (
    DgprDailyRecord,
    DgprInverter,
    DgprInverterGeneration,
    DgprMonthlyTarget,
    DgprSiteSetting,
)
from dgpr.services.calculations import compute_monthly_dgpr


SAMPLE_XLSX = Path("/home/t3ja5/O-M-Checklist-Tracker/DPGR October 26_DL04 Dhansa.xlsx")


class DgprSystemTests(TestCase):
    def setUp(self):
        self.dhansa = Site.objects.create(name="Dhansa DL04")
        self.jhatikara = Site.objects.create(name="Jhatikara DL09")
        self.admin = User.objects.create_superuser(username="admin_dgpr", password="strong-admin-password")
        self.operator = User.objects.create_user(username="op_dgpr", password="secure-test-password")
        UserSite.objects.create(user=self.operator, site=self.dhansa)

    def _add_default_inverters(self, site):
        configs = [
            (1, "Inverter 1", 320, 840),
            (2, "Inverter 2", 320, 812),
            (3, "Inverter 3", 320, 826),
            (4, "Inverter 4", 320, 840),
            (5, "Inverter 5", 320, 774),
        ]
        created = []
        for sr, name, ac, mods in configs:
            created.append(
                DgprInverter.objects.create(
                    site=site,
                    sr_no=sr,
                    name=name,
                    inverter_capacity_kw=ac,
                    total_modules=mods,
                    module_wp_kw=0.55,
                )
            )
        return created

    def test_admin_only_access_and_nav_button(self):
        self.assertEqual(self.client.get("/dgpr/").status_code, 302)
        self.assertEqual(self.client.get("/dgpr/setup/").status_code, 302)
        self.assertEqual(self.client.get("/dgpr/export/xlsx/").status_code, 302)

        self.client.force_login(self.operator)
        dash = self.client.get("/")
        self.assertNotContains(dash, "/dgpr/")
        self.assertEqual(self.client.get("/dgpr/").status_code, 403)
        self.assertEqual(self.client.get("/dgpr/setup/").status_code, 403)
        self.assertEqual(self.client.get("/dgpr/export/xlsx/").status_code, 403)

        self.client.force_login(self.admin)
        admin_dash = self.client.get("/")
        self.assertContains(admin_dash, 'href="/dgpr/"')

        resp = self.client.get(f"/dgpr/?site={self.jhatikara.pk}&month=2026-10")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Jhatikara DL09")
        self.assertContains(resp, "October 2026")

    def test_manual_setup_daily_filing_optional_tariff_na_and_all_6_tabs(self):
        self.client.force_login(self.admin)

        # Configure two inverters manually on Jhatikara without setting any tariff
        r1 = self.client.post(
            "/dgpr/setup/inverter/add/",
            {
                "site": self.jhatikara.pk,
                "month": "2026-10",
                "sr_no": 1,
                "name": "Inverter 1",
                "inverter_capacity_kw": 320,
                "total_modules": 840,
                "module_wp_kw": 0.55,
                "is_active": "on",
            },
        )
        self.assertEqual(r1.status_code, 302)
        r2 = self.client.post(
            "/dgpr/setup/inverter/add/",
            {
                "site": self.jhatikara.pk,
                "month": "2026-10",
                "sr_no": 2,
                "name": "Inverter 2",
                "inverter_capacity_kw": 320,
                "total_modules": 812,
                "module_wp_kw": 0.55,
                "is_active": "on",
            },
        )
        self.assertEqual(r2.status_code, 302)

        invs = list(DgprInverter.objects.filter(site=self.jhatikara).order_by("sr_no"))
        self.assertEqual(len(invs), 2)
        self.assertAlmostEqual(invs[0].dc_capacity, 462.0, places=2)
        self.assertAlmostEqual(invs[1].dc_capacity, 446.6, places=2)

        # File Oct 1 readings via POST
        save_resp = self.client.post(
            "/dgpr/daily/save/",
            {
                "site": self.jhatikara.pk,
                "month": "2026-10",
                "date": "2026-10-01",
                "irradiation": 6.678,
                "net_billed": 4400,
                f"inv_{invs[0].id}": 2309.2,
                f"inv_{invs[1].id}": 2141.0,
            },
        )
        self.assertEqual(save_resp.status_code, 302)

        # Pre-filled edit form loads stored values
        edit_resp = self.client.get(f"/dgpr/?site={self.jhatikara.pk}&month=2026-10&tab=filing&date=2026-10-01")
        self.assertEqual(edit_resp.status_code, 200)
        self.assertContains(edit_resp, "2309.2")
        self.assertContains(edit_resp, "2141.0")
        self.assertContains(edit_resp, "6.678")

        # All computed preview tabs render cleanly; loss_avg & loss_top show N/A because tariff is unset
        for tab_key in ("generation", "kwh_kwpdc", "diff_avg", "loss_avg", "loss_top", "daily_cuf", "summary"):
            resp = self.client.get(f"/dgpr/?site={self.jhatikara.pk}&month=2026-10&tab={tab_key}")
            self.assertEqual(resp.status_code, 200)
            if tab_key in ("loss_avg", "loss_top"):
                self.assertContains(resp, "N/A")

        # Site isolation check: Dhansa must have 0 records
        dhansa_report = compute_monthly_dgpr(self.dhansa, 2026, 10)
        self.assertEqual(dhansa_report["logged_days_count"], 0)
        self.assertEqual(len(dhansa_report["inverters"]), 0)

    def test_export_xlsx_formulas_and_optional_tariff_behavior(self):
        self.client.force_login(self.admin)
        invs = self._add_default_inverters(self.dhansa)
        rec = DgprDailyRecord.objects.create(
            site=self.dhansa,
            date=date(2026, 10, 1),
            irradiation=6.678,
            net_billed=11000,
            updated_by=self.admin,
        )
        for inv, val in zip(invs, [2309.2, 2141.0, 2252.2, 2217.2, 2130.9]):
            DgprInverterGeneration.objects.create(daily_record=rec, inverter=inv, generation_kwh=val)

        # 1) Export WITHOUT tariff -> Revenue cells must be "N/A"
        resp_na = self.client.get(f"/dgpr/export/xlsx/?site={self.dhansa.pk}&month=2026-10")
        self.assertEqual(resp_na.status_code, 200)
        self.assertIn("DGPR_", resp_na["Content-Disposition"])

        wb_na = load_workbook(io.BytesIO(resp_na.content), data_only=False)
        self.assertEqual(
            wb_na.sheetnames,
            [
                "GENERATION",
                "Difference Vs Average",
                "KWH-KWPDC",
                "Gen Loss Vs Average",
                "Gen. Loss Vs Top Performing Inv",
                "Daily CUF",
                "Summary",
                "Cleaning Register",
            ],
        )
        for sname in wb_na.sheetnames:
            sheet = wb_na[sname]
            self.assertIn(sname if sname != "Summary" else "Monthly DGPR Summary", str(sheet["A1"].value))
            self.assertTrue(
                any(m.min_row == 1 and m.max_row == 1 and m.min_col == 1 and m.max_col >= 8 for m in sheet.merged_cells.ranges),
                f"Expected merged Row 1 banner on {sname}",
            )

        ws1 = wb_na["GENERATION"]
        merged_strs = {str(m) for m in ws1.merged_cells.ranges}
        for r in range(9, 18):
            self.assertIn(f"A{r}:E{r}", merged_strs)
        self.assertEqual(ws1["F2"].number_format, r"d\-mmm\-yy")
        self.assertTrue(str(ws1["B2"].fill.start_color.rgb).endswith("FFFF00"))
        self.assertTrue(str(ws1["A9"].fill.start_color.rgb).endswith("FFFF00"))
        self.assertTrue(str(ws1["A17"].fill.start_color.rgb).endswith("FFFF00"))
        self.assertEqual(ws1["E3"].value, "=D3*0.55")
        self.assertEqual(ws1["A10"].value, "PR Inverter 1")
        self.assertEqual(ws1["A13"].value, "PR Inverter 4")
        self.assertEqual(ws1["A17"].value, "PR Main Meter")
        self.assertIn("=SUM(F3:AJ3)", str(ws1["AK3"].value))
        self.assertIn("F3/($E3*F$9)", str(ws1["F10"].value))
        self.assertIn("(F15-F8)/F8", str(ws1["F16"].value))
        self.assertIn("F$15/($E$8*F$9)", str(ws1["F17"].value))
        self.assertIn("AK$15/($E$8*AK$9)", str(ws1["AK17"].value))

        gen_tab = self.client.get(f"/dgpr/?site={self.dhansa.pk}&month=2026-10&tab=generation")
        self.assertEqual(gen_tab.status_code, 200)
        self.assertContains(gen_tab, "PR Main Meter")
        self.assertContains(gen_tab, "73.19%")
        expected_extremes = {
            "Difference Vs Average": ("E7", "E4"),
            "KWH-KWPDC": ("E7", "E4"),
            "Gen Loss Vs Average": ("E3", "E4"),
            "Gen. Loss Vs Top Performing Inv": ("E7", "E6"),
            "Daily CUF": ("E7", "E4"),
        }
        for sname in wb_na.sheetnames[1:6]:
            ws_sec = wb_na[sname]
            self.assertEqual(ws_sec["E2"].value, "=GENERATION!F2")
            self.assertEqual(ws_sec["E2"].number_format, r"d\-mmm\-yy")
            self.assertEqual(ws_sec["D3"].value, "=GENERATION!E3")
            self.assertTrue(str(ws_sec["E3"].value).startswith("="))
            best_cell, worst_cell = expected_extremes[sname]
            self.assertTrue(str(ws_sec[best_cell].fill.start_color.rgb).endswith("E2EFDA"))
            self.assertTrue(str(ws_sec[worst_cell].fill.start_color.rgb).endswith("FEE2E2"))
            self.assertGreater(len(ws_sec.conditional_formatting), 0)

        # Negative (< 0) non-extreme cells on Difference Vs Average & Gen Loss Vs Average are light yellow (FFF2CC)
        self.assertTrue(str(wb_na["Difference Vs Average"]["E6"].fill.start_color.rgb).endswith("FFF2CC"))
        self.assertTrue(str(wb_na["Gen Loss Vs Average"]["E6"].fill.start_color.rgb).endswith("FFF2CC"))
        # Positive non-extreme cells on those two sheets are NOT light yellow
        self.assertFalse(str(wb_na["Difference Vs Average"]["E3"].fill.start_color.rgb).endswith("FFF2CC"))
        # Gen. Loss Vs Top Performing Inv uses only best/worst highlights (not negative light yellow)
        self.assertFalse(str(wb_na["Gen. Loss Vs Top Performing Inv"]["E4"].fill.start_color.rgb).endswith("FFF2CC"))

        ws_sum = wb_na["Summary"]
        self.assertEqual(ws_sum["A4"].value, "Best Performing Inverter (CUF)")
        self.assertEqual(ws_sum["A5"].value, "Worst Performing Inverter (CUF)")
        self.assertIn("MATCH(MAX(F8:F12),F8:F12,0)", str(ws_sum["B4"].value))
        self.assertIn("MATCH(MIN(F8:F12),F8:F12,0)", str(ws_sum["B5"].value))
        self.assertIn("AVERAGE('Daily CUF'!E3:AI3)", str(ws_sum["F8"].value))
        self.assertIn("RANK(F8,$F$8:$F$12,0)", str(ws_sum["G8"].value))

        ws4_na = wb_na["Gen Loss Vs Average"]
        # 4 metadata cols + 31 days = 35 (AI), Kwh Lost=AJ(36), Revenue Lost=AK(37), Daily=AL(38), Revenue Daily=AM(39)
        self.assertEqual(ws4_na["AK2"].value.strip(), "Revenue Lost INR")
        self.assertEqual(ws4_na["AK3"].value, "N/A")
        self.assertEqual(ws4_na["AM3"].value, "N/A")

        ws5_na = wb_na["Gen. Loss Vs Top Performing Inv"]
        self.assertEqual(ws5_na["AK3"].value, "N/A")
        wb_na.close()

        # Daily Filing and Inverter Setup do NOT contain the Tariff section anymore
        filing_tab = self.client.get(f"/dgpr/?site={self.dhansa.pk}&month=2026-10&tab=filing")
        self.assertContains(filing_tab, "&tab=settings")
        self.assertNotContains(filing_tab, "Tariff:")
        self.assertNotContains(filing_tab, "Inverters &amp; Tariff Setup")

        setup_page = self.client.get(f"/dgpr/setup/?site={self.dhansa.pk}&month=2026-10")
        self.assertEqual(setup_page.status_code, 200)
        self.assertNotContains(setup_page, "Optional Tariff")
        self.assertNotContains(setup_page, 'name="tariff_inr"')

        # 2) Settings tab alongside Daily CUF has all 4 options -> Save -> Export WITH tariff
        settings_page = self.client.get(f"/dgpr/?site={self.dhansa.pk}&month=2026-10&tab=settings")
        self.assertEqual(settings_page.status_code, 200)
        self.assertContains(settings_page, "1. Tariff (INR / kWh)")
        self.assertContains(settings_page, "2. Projected PR (%)")
        self.assertContains(settings_page, "3. Projected Generation (kWh)")
        self.assertContains(settings_page, "4. Projected GII (Irradiation kWh/m²)")

        settings_post = self.client.post(
            "/dgpr/settings/save/",
            {
                "site": self.dhansa.pk,
                "month": "2026-10",
                "tariff_inr": "6.8645",
                "projected_pr": "78.5",
                "projected_generation_kwh": "310000",
                "projected_gii": "155.0",
            },
        )
        self.assertEqual(settings_post.status_code, 302)
        self.assertIn("tab=settings", settings_post["Location"])
        self.assertEqual(DgprSiteSetting.objects.get(site=self.dhansa).tariff_inr, 6.8645)
        target = DgprMonthlyTarget.objects.get(site=self.dhansa, year=2026, month=10)
        self.assertAlmostEqual(target.projected_pr, 78.5, places=2)
        self.assertAlmostEqual(target.projected_generation_kwh, 310000.0, places=1)
        self.assertAlmostEqual(target.projected_gii, 155.0, places=2)

        settings_after = self.client.get(f"/dgpr/?site={self.dhansa.pk}&month=2026-10&tab=settings")
        self.assertContains(settings_after, "78.50%")
        self.assertContains(settings_after, "310000.0")
        self.assertContains(settings_after, "155.000")

        # Web Summary tab checks: no emojis, no "Dynamic" buzzword, includes extremes & revenue comparisons
        dhansa_sum_tab = self.client.get(f"/dgpr/?site={self.dhansa.pk}&month=2026-10&tab=summary")
        self.assertEqual(dhansa_sum_tab.status_code, 200)
        self.assertNotContains(dhansa_sum_tab, "Daily Best &amp; Worst")
        self.assertNotContains(dhansa_sum_tab, "Dynamic")
        self.assertNotContains(dhansa_sum_tab, "💎")
        self.assertNotContains(dhansa_sum_tab, "🥇")
        self.assertNotContains(dhansa_sum_tab, "🥈")
        self.assertNotContains(dhansa_sum_tab, "💀")
        self.assertContains(dhansa_sum_tab, "Inverter Generation (MTD)")
        self.assertContains(dhansa_sum_tab, "Target vs Actual Inverter Generation")
        self.assertContains(dhansa_sum_tab, "Target vs Actual Meter Generation")
        self.assertContains(dhansa_sum_tab, "Target / Projected (MTD)")
        self.assertContains(dhansa_sum_tab, "Actual (MTD)")
        self.assertContains(dhansa_sum_tab, "Projected vs Actual PR (Main Meter)")
        self.assertContains(dhansa_sum_tab, "Projected vs Actual GII (Irradiation)")
        self.assertContains(dhansa_sum_tab, "Targeted vs Actual Revenue (Targeted Gen × Tariff)")
        self.assertContains(dhansa_sum_tab, "Daily Generation Extremes")
        self.assertContains(dhansa_sum_tab, "Maximum Generation Day")
        self.assertContains(dhansa_sum_tab, "Minimum Generation Day")
        self.assertContains(dhansa_sum_tab, "Meter Generation (kWh)")
        self.assertContains(dhansa_sum_tab, "10000.0 kWh")  # 310000 * 1/31
        self.assertContains(dhansa_sum_tab, "5.000 kWh/m²")  # 155 * 1/31
        self.assertContains(dhansa_sum_tab, "2127995.00")   # 310000 * 6.8645
        self.assertContains(dhansa_sum_tab, "68645.00")     # 10000 * 6.8645
        self.assertContains(dhansa_sum_tab, "75509.50")     # 11000 * 6.8645
        self.assertContains(dhansa_sum_tab, ">Best<")
        self.assertContains(dhansa_sum_tab, ">Gold<")
        self.assertContains(dhansa_sum_tab, ">Silver<")
        self.assertContains(dhansa_sum_tab, ">Worst<")

        # Sitewise Settings isolation: configuring Dhansa does not leak into Jhatikara
        jhat_sum_tab = self.client.get(f"/dgpr/?site={self.jhatikara.pk}&month=2026-10&tab=summary")
        self.assertEqual(jhat_sum_tab.status_code, 200)
        self.assertNotContains(jhat_sum_tab, "310000.0 kWh")
        self.assertContains(jhat_sum_tab, "N/A")

        resp_t = self.client.get(f"/dgpr/export/xlsx/?site={self.dhansa.pk}&month=2026-10")
        self.assertEqual(resp_t.status_code, 200)
        wb_t = load_workbook(io.BytesIO(resp_t.content), data_only=False)
        ws4_t = wb_t["Gen Loss Vs Average"]
        self.assertEqual(ws4_t["AN2"].value, "Tariff (INR/kWh)")
        self.assertAlmostEqual(ws4_t["AN3"].value, 6.8645, places=4)
        self.assertEqual(ws4_t["AK3"].value, "=AJ3*$AN$3")
        self.assertIn("$AN$3", str(ws4_t["AM3"].value))
        self.assertEqual(wb_t["Gen. Loss Vs Top Performing Inv"]["AK3"].value, "=AJ3*'Gen Loss Vs Average'!$AN$3")

        for sname in wb_t.sheetnames:
            for row in wb_t[sname].iter_rows(values_only=True):
                for cell_val in row:
                    text = str(cell_val or "")
                    self.assertNotIn("#REF!", text)
                    if sname == "Summary":
                        self.assertNotIn("Dynamic", text)
                        self.assertNotIn("Till Filled", text)
                        self.assertNotIn("Total Generation", text)
                        self.assertNotIn("Net Billed", text)
                        for em in ("💎", "🥇", "🥈", "💀"):
                            self.assertNotIn(em, text)
        ws_sum_t = wb_t["Summary"]
        self.assertEqual(ws_sum_t["E3"].value, "Inverter Generation (kWh)")
        self.assertEqual(ws_sum_t["E7"].value, "Inverter Generation (kWh)")
        self.assertEqual(ws_sum_t["C23"].value, "Target (MTD)")
        self.assertEqual(ws_sum_t["D23"].value, "Actual (MTD)")
        self.assertEqual(ws_sum_t["A25"].value, "Target vs Actual Meter Generation (kWh)")
        self.assertEqual(ws_sum_t["D30"].value, "Meter Generation (kWh)")
        wb_t.close()

        # Optional LibreOffice formula evaluation check when soffice is installed
        if shutil.which("soffice"):
            with tempfile.TemporaryDirectory() as tmpdir:
                in_path = Path(tmpdir) / "test_dgpr.xlsx"
                in_path.write_bytes(resp_t.content)
                out_dir = Path(tmpdir) / "out"
                out_dir.mkdir()
                profile_dir = Path(tmpdir) / "profile"
                proc = subprocess.run(
                    [
                        "soffice",
                        "--headless",
                        f"-env:UserInstallation=file://{profile_dir}",
                        "--convert-to",
                        "xlsx",
                        "--outdir",
                        str(out_dir),
                        str(in_path),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                eval_wb = load_workbook(out_dir / "test_dgpr.xlsx", data_only=True)
                self.assertAlmostEqual(eval_wb["GENERATION"]["E3"].value, 462.0, places=2)
                self.assertAlmostEqual(eval_wb["GENERATION"]["F8"].value, 11050.5, places=2)
                self.assertAlmostEqual(eval_wb["GENERATION"]["F10"].value, 0.748468, places=4)
                self.assertAlmostEqual(eval_wb["GENERATION"]["F17"].value, 0.731894, places=4)
                self.assertAlmostEqual(eval_wb["GENERATION"]["AK17"].value, 0.731894, places=4)
                self.assertAlmostEqual(eval_wb["KWH-KWPDC"]["E3"].value, 4.998268, places=4)
                self.assertAlmostEqual(eval_wb["Gen Loss Vs Average"]["E3"].value, 40.7689, places=2)
                self.assertAlmostEqual(eval_wb["Gen. Loss Vs Top Performing Inv"]["E3"].value, -3.40465, places=2)
                self.assertAlmostEqual(eval_wb["Daily CUF"]["E3"].value, 0.208261, places=4)
                self.assertAlmostEqual(eval_wb["Gen Loss Vs Average"]["AK3"].value, 40.7689 * 6.8645, places=1)
                self.assertEqual(eval_wb["Summary"]["B4"].value, "Inverter 5")
                self.assertAlmostEqual(eval_wb["Summary"]["F4"].value, 0.208568, places=4)
                self.assertEqual(eval_wb["Summary"]["B5"].value, "Inverter 2")
                self.assertAlmostEqual(eval_wb["Summary"]["F5"].value, 0.199750, places=4)
                self.assertEqual(eval_wb["Summary"]["H12"].value, "Best")
                self.assertEqual(eval_wb["Summary"]["H8"].value, "Gold")
                self.assertEqual(eval_wb["Summary"]["H10"].value, "Silver")
                self.assertIsNone(eval_wb["Summary"]["H11"].value)
                self.assertEqual(eval_wb["Summary"]["H9"].value, "Worst")
                # Verify formula-driven Summary comparisons on Sheet 7
                self.assertEqual(eval_wb["Summary"]["B17"].value, 1)            # Days Filled
                self.assertAlmostEqual(eval_wb["Summary"]["C24"].value, 10000.0, places=1)   # Pro-rated Target Gen
                self.assertAlmostEqual(eval_wb["Summary"]["D24"].value, 11050.5, places=1)   # Actual Inv Gen
                self.assertAlmostEqual(eval_wb["Summary"]["D25"].value, 11000.0, places=1)   # Net Billed
                self.assertAlmostEqual(eval_wb["Summary"]["C26"].value, 0.785, places=4)     # Projected PR
                self.assertAlmostEqual(eval_wb["Summary"]["D26"].value, 0.731894, places=4)  # Actual PR Main Meter
                self.assertAlmostEqual(eval_wb["Summary"]["C27"].value, 5.0, places=3)       # Pro-rated Target GII
                self.assertAlmostEqual(eval_wb["Summary"]["D27"].value, 6.678, places=3)     # Actual GII
                self.assertAlmostEqual(eval_wb["Summary"]["C28"].value, 68645.0, places=1)   # Targeted Rev (Targeted Gen * Tariff)
                self.assertAlmostEqual(eval_wb["Summary"]["D28"].value, 75509.5, places=1)   # Actual Rev
                self.assertIsNone(eval_wb["Summary"]["B29"].value)
                # Daily Generation Extremes (rows 30-32 for 5 inverters)
                self.assertEqual(eval_wb["Summary"]["A31"].value, "Maximum Generation Day")
                self.assertAlmostEqual(eval_wb["Summary"]["C31"].value, 11050.5, places=1)
                self.assertEqual(eval_wb["Summary"]["A32"].value, "Minimum Generation Day")
                self.assertAlmostEqual(eval_wb["Summary"]["C32"].value, 11050.5, places=1)
                eval_wb.close()

    def test_import_dhansa_reference_excel_matches_expected_formulas(self):
        if not SAMPLE_XLSX.exists():
            self.skipTest("Sample workbook not present on disk")

        self.client.force_login(self.admin)
        with SAMPLE_XLSX.open("rb") as fh:
            upload = SimpleUploadedFile(
                SAMPLE_XLSX.name,
                fh.read(),
                content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )

        resp = self.client.post(
            "/dgpr/import/",
            {"site": self.dhansa.pk, "month": "2026-10", "file": upload},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertIn("site=", resp["Location"])
        self.assertIn("month=2026-10", resp["Location"])

        invs = list(DgprInverter.objects.filter(site=self.dhansa).order_by("sr_no"))
        self.assertEqual(len(invs), 5)
        self.assertEqual([i.total_modules for i in invs], [840, 812, 826, 840, 774])

        report = compute_monthly_dgpr(self.dhansa, 2026, 10)
        self.assertEqual(report["logged_days_count"], 31)
        self.assertAlmostEqual(report["total_dc_capacity"], 2250.6, places=1)
        self.assertAlmostEqual(report["total_plant_gen"], 289999.8, places=1)
        self.assertAlmostEqual(report["total_irradiation"], 172.415, places=3)
        self.assertAlmostEqual(report["total_net_billed"], 287600.0, places=1)

        oct1 = report["daily"][date(2026, 10, 1)]
        self.assertAlmostEqual(oct1["plant_total"], 11050.5, places=1)
        self.assertAlmostEqual(oct1["plant_avg_sy"], 4.910024, places=4)
        self.assertAlmostEqual(oct1["days_max_sy"], 5.005638, places=4)
        self.assertAlmostEqual(oct1["net_diff"], -0.004570, places=5)

        inv1 = oct1["inverters"][invs[0].id]
        self.assertAlmostEqual(inv1["pr"], 0.748468, places=5)
        self.assertAlmostEqual(inv1["sy"], 4.998268, places=5)
        self.assertAlmostEqual(inv1["loss_vs_avg_kwh"], 40.7689, places=3)
        self.assertAlmostEqual(inv1["loss_vs_top_kwh"], -3.40465, places=3)
        self.assertAlmostEqual(inv1["cuf"], 0.208261, places=5)

        # Tariff was not configured -> monthly revenue totals must stay None ("N/A")
        self.assertIsNone(report["inv_totals"][invs[0].id]["loss_vs_avg_rev"])
        self.assertIsNone(report["inv_totals"][invs[0].id]["loss_vs_top_rev"])

    def test_import_and_export_auchandi_pr_main_meter(self):
        auchandi_xlsx = Path("/home/t3ja5/O-M-Checklist-Tracker/DPGR October 26_DL05 Auchandi.xlsx")
        if not auchandi_xlsx.exists():
            self.skipTest("Auchandi workbook not present on disk")

        auchandi = Site.objects.create(name="DL05 Auchandi")
        self.client.force_login(self.admin)
        with auchandi_xlsx.open("rb") as fh:
            upload = SimpleUploadedFile(
                auchandi_xlsx.name,
                fh.read(),
                content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )

        resp = self.client.post(
            "/dgpr/import/",
            {"site": auchandi.pk, "month": "2026-10", "file": upload},
        )
        self.assertEqual(resp.status_code, 302)

        report = compute_monthly_dgpr(auchandi, 2026, 10)
        self.assertEqual(len(report["inverters"]), 10)
        self.assertEqual(report["logged_days_count"], 31)
        self.assertAlmostEqual(report["total_dc_capacity"], 4178.11, places=2)
        self.assertAlmostEqual(report["total_plant_gen"], 491368.4, places=1)
        self.assertAlmostEqual(report["total_irradiation"], 146.241, places=3)
        self.assertAlmostEqual(report["total_net_billed"], 482100.0, places=1)
        self.assertAlmostEqual(report["daily"][date(2026, 10, 1)]["net_pr"], 0.787412674, places=6)
        self.assertAlmostEqual(report["total_net_pr"], 0.789020185, places=6)

        gen_tab = self.client.get(f"/dgpr/?site={auchandi.pk}&month=2026-10&tab=generation")
        self.assertContains(gen_tab, "PR Main Meter")
        self.assertContains(gen_tab, "78.74%")
        self.assertContains(gen_tab, "78.90%")

        exp = self.client.get(f"/dgpr/export/xlsx/?site={auchandi.pk}&month=2026-10")
        self.assertEqual(exp.status_code, 200)
        wb = load_workbook(io.BytesIO(exp.content), data_only=False)
        ws1 = wb["GENERATION"]
        self.assertEqual(ws1["A26"].value, "PR Main Meter")
        self.assertTrue(str(ws1["A26"].fill.start_color.rgb).endswith("FFFF00"))
        self.assertIn("F$24/($E$12*F$13)", str(ws1["F26"].value))
        self.assertIn("AK$24/($E$12*AK$13)", str(ws1["AK26"].value))
        wb.close()

        self.assertEqual(report["best_cuf_inverter"]["inverter"].name, "Inverter 1")
        self.assertEqual(report["worst_cuf_inverter"]["inverter"].name, "Inverter 7")
        sum_tab = self.client.get(f"/dgpr/?site={auchandi.pk}&month=2026-10&tab=summary")
        self.assertEqual(sum_tab.status_code, 200)
        self.assertContains(sum_tab, "Best Performing Inverter (CUF)")
        self.assertContains(sum_tab, "Inverter 1")
        self.assertContains(sum_tab, "16.22%")
        self.assertContains(sum_tab, "Inverter 7")
        self.assertContains(sum_tab, "15.44%")

    def test_bulk_import_uses_constant_queries_and_handles_reimport(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from dgpr.services.importer import import_dgpr_generation_sheet

        def _make_csv(offset=0.0):
            dates = [f"2026-10-{d:02d}" for d in range(1, 32)]
            lines = ["S.R. No.,Inverter No.,Inverter Capacity (KW),Total Modules,DC Capacity," + ",".join(dates)]
            for idx in range(1, 11):
                vals = [f"{2000 + idx * 10 + d + offset:.1f}" for d in range(1, 32)]
                lines.append(f"{idx},Inverter {idx},320,756,438.48," + ",".join(vals))
            lines.append("Irradiation,,,,," + ",".join("5.500" for _ in dates))
            lines.append("Net Billed,,,,," + ",".join(f"{19000 + offset:.1f}" for _ in dates))
            return ("\n".join(lines)).encode("utf-8")

        site = Site.objects.create(name="Bulk Perf Site")
        f1 = SimpleUploadedFile("oct.csv", _make_csv(0.0), content_type="text/csv")
        with CaptureQueriesContext(connection) as ctx1:
            res1 = import_dgpr_generation_sheet(site=site, uploaded_file=f1, user=self.admin)
        self.assertEqual(res1["inverters"], 10)
        self.assertEqual(res1["days"], 31)
        self.assertLessEqual(len(ctx1), 20)

        f2 = SimpleUploadedFile("oct.csv", _make_csv(5.0), content_type="text/csv")
        with CaptureQueriesContext(connection) as ctx2:
            res2 = import_dgpr_generation_sheet(site=site, uploaded_file=f2, user=self.admin)
        self.assertEqual(res2["inverters"], 10)
        self.assertEqual(res2["days"], 31)
        self.assertLessEqual(len(ctx2), 20)
        self.assertEqual(DgprInverter.objects.filter(site=site).count(), 10)
        self.assertEqual(DgprDailyRecord.objects.filter(site=site).count(), 31)
        self.assertEqual(DgprInverterGeneration.objects.filter(daily_record__site=site).count(), 310)
        rec_day1 = DgprDailyRecord.objects.get(site=site, date=date(2026, 10, 1))
        self.assertAlmostEqual(rec_day1.net_billed, 19005.0, places=1)

    def test_cleaning_register_calculations_tab_export_and_import(self):
        from dgpr.services.importer import import_dgpr_generation_sheet

        dates = [f"2026-09-{d:02d}" for d in range(1, 31)]
        lines = [
            "S.R. No.,Inverter No.,Inverter Capacity (KW),Total Modules,DC Capacity," + ",".join(dates) + ",Total",
            "1,Inverter 1,320,840,462.0," + ",".join(["2000"] * 30) + ",60000",
            "2,Inverter 2,320,812,446.6," + ",".join(["1900"] * 30) + ",57000",
            "3,Inverter 3,320,826,454.3," + ",".join(["1950"] * 30) + ",58500",
            "4,Inverter 4,320,840,462.0," + ",".join(["1920"] * 30) + ",57600",
            "5,Inverter 5,320,774,425.7," + ",".join(["1880"] * 30) + ",56400",
            "Irradiation,,,,," + ",".join(["6.0"] * 30),
            "Net Billed,,,,," + ",".join(["9500"] * 30),
            # Appended Cleaning Register block matching user reference
            "S.R. No.,Inverter No.,Inverter Capacity (KW),Total Modules,DC Capacity," + ",".join(dates) + ",Total,Cycles Completed",
        ]
        cleaning_map = {
            1: {8: 190},
            2: {1: 400, 4: 250},
            3: {1: 100, 3: 726},
            4: {11: 354},
            5: {10: 180},
        }
        specs = [(1, 840, 462.0), (2, 812, 446.6), (3, 826, 454.3), (4, 840, 462.0), (5, 774, 425.7)]
        for sr, mods, dc in specs:
            day_cells = [str(cleaning_map[sr].get(d, "")) for d in range(1, 31)]
            tot = sum(cleaning_map[sr].values())
            lines.append(f"{sr},Inverter {sr},320,{mods},{dc}," + ",".join(day_cells) + f",{tot},{tot/mods}")

        upload = SimpleUploadedFile("sep_with_cleaning.csv", "\n".join(lines).encode("utf-8"), content_type="text/csv")
        res = import_dgpr_generation_sheet(site=self.dhansa, uploaded_file=upload, user=self.admin)
        self.assertEqual(res["inverters"], 5)
        self.assertEqual(res["days"], 30)

        report = compute_monthly_dgpr(self.dhansa, 2026, 9)
        invs = report["inverters"]
        self.assertEqual(report["inv_totals"][invs[0].id]["cleaned_total"], 190)
        self.assertAlmostEqual(report["inv_totals"][invs[0].id]["cycles_completed"], 190 / 840, places=5)
        self.assertEqual(report["inv_totals"][invs[1].id]["cleaned_total"], 650)
        self.assertAlmostEqual(report["inv_totals"][invs[1].id]["cycles_completed"], 650 / 812, places=5)
        self.assertEqual(report["inv_totals"][invs[2].id]["cleaned_total"], 826)
        self.assertAlmostEqual(report["inv_totals"][invs[2].id]["cycles_completed"], 1.0, places=5)
        self.assertEqual(report["total_cleaned_modules"], 2200)
        self.assertAlmostEqual(report["total_cleaning_cycles"], 2200 / 4092, places=5)
        self.assertEqual(report["daily"][date(2026, 9, 1)]["cleaned_total"], 500)

        self.client.force_login(self.admin)
        clean_tab = self.client.get(f"/dgpr/?site={self.dhansa.pk}&month=2026-09&tab=cleaning")
        self.assertEqual(clean_tab.status_code, 200)
        self.assertContains(clean_tab, "Sheet 8: Cleaning Register")
        self.assertContains(clean_tab, "2200")
        self.assertContains(clean_tab, "0.54")
        self.assertContains(clean_tab, "1.00")

        exp = self.client.get(f"/dgpr/export/xlsx/?site={self.dhansa.pk}&month=2026-09")
        self.assertEqual(exp.status_code, 200)
        wb = load_workbook(io.BytesIO(exp.content), data_only=False)
        self.assertIn("Cleaning Register", wb.sheetnames)
        ws_clean = wb["Cleaning Register"]
        self.assertIn("Cleaning Register", str(ws_clean["A1"].value))
        self.assertEqual(ws_clean["AK2"].value, "Cycles Completed (cycles)")
        self.assertEqual(ws_clean["F4"].value, 400)  # Inverter 2 on Sep 1
        self.assertEqual(ws_clean["F5"].value, 100)  # Inverter 3 on Sep 1
        self.assertEqual(ws_clean["AJ3"].value, "=SUM(F3:AI3)")
        self.assertEqual(ws_clean["AK3"].value, '=IF(D3=0,"",AJ3/D3)')
        self.assertEqual(ws_clean["F8"].value, "=SUM(F3:F7)")
        self.assertEqual(ws_clean["AK8"].value, '=IF(D8=0,"",AJ8/D8)')
        wb.close()

    def test_operator_dgpr_daily_filing_cutoff_and_auto_expiring_missed_date_grants(self):
        from datetime import datetime, time
        from unittest.mock import patch
        from django.utils import timezone
        from checklist.models import GlobalSettings
        from dgpr.models import DgprDatePermission

        invs = self._add_default_inverters(self.dhansa)
        gs = GlobalSettings.get_solo()
        gs.deadline = time(17, 0)
        gs.save()

        # Operator sees Checklist -> DGPR -> History in nav once site has inverters, and can only access their own site
        self.client.force_login(self.operator)
        dash = self.client.get("/")
        self.assertContains(dash, 'href="/dgpr/"')
        dash_html = dash.content.decode()
        nav_chunk = dash_html[dash_html.index("<nav>"):dash_html.index("</nav>")]
        self.assertIn(">Checklist<", nav_chunk)
        self.assertNotIn(">Dashboard<", nav_chunk)
        self.assertLess(nav_chunk.index(">Checklist<"), nav_chunk.index(">DPGR<"))
        self.assertLess(nav_chunk.index(">DPGR<"), nav_chunk.index(">History<"))
        self.assertEqual(self.client.get(f"/dgpr/?site={self.jhatikara.pk}").status_code, 403)
        self.assertEqual(self.client.get("/dgpr/setup/").status_code, 403)
        self.assertEqual(self.client.post("/dgpr/settings/save/", {"site": self.dhansa.pk}).status_code, 403)
        self.assertEqual(self.client.post("/dgpr/permissions/grant/", {"site": self.dhansa.pk}).status_code, 403)

        # Operator can view derived tabs read-only for their own site
        for t in ("generation", "kwh_kwpdc", "diff_avg", "loss_avg", "loss_top", "daily_cuf", "cleaning", "summary"):
            r = self.client.get(f"/dgpr/?month=2026-11&tab={t}")
            self.assertEqual(r.status_code, 200)
        # Settings tab falls back to filing and does not expose Settings form
        settings_attempt = self.client.get("/dgpr/?month=2026-11&tab=settings")
        self.assertEqual(settings_attempt.status_code, 200)
        self.assertNotContains(settings_attempt, "Save Settings")

        before_cutoff = timezone.make_aware(datetime(2026, 11, 30, 14, 0))
        after_cutoff = timezone.make_aware(datetime(2026, 11, 30, 17, 5))

        def _payload(target_date):
            data = {
                "site": self.dhansa.pk,
                "month": target_date.strftime("%Y-%m"),
                "date": target_date.isoformat(),
                "irradiation": "5.5",
                "net_billed": "10500",
            }
            for idx, inv in enumerate(invs, start=1):
                data[f"inv_{inv.id}"] = str(2000 + idx * 50)
                data[f"clean_{inv.id}"] = "120" if idx == 1 else ""
            return data

        # 1) Before cutoff: Operator CAN file today (2026-11-30) including modules cleaned
        with patch("django.utils.timezone.localtime", return_value=before_cutoff), patch(
            "django.utils.timezone.localdate", return_value=date(2026, 11, 30)
        ):
            r_today = self.client.post("/dgpr/daily/save/", _payload(date(2026, 11, 30)))
            self.assertEqual(r_today.status_code, 302)
            rec_today = DgprDailyRecord.objects.get(site=self.dhansa, date=date(2026, 11, 30))
            self.assertEqual(rec_today.net_billed, 10500.0)
            self.assertEqual(
                DgprInverterGeneration.objects.get(daily_record=rec_today, inverter=invs[0]).modules_cleaned,
                120,
            )
            self.assertIsNone(
                DgprInverterGeneration.objects.get(daily_record=rec_today, inverter=invs[1]).modules_cleaned,
            )

            # Missed past date (2026-11-28) is BLOCKED without admin grant
            self.client.post("/dgpr/daily/save/", _payload(date(2026, 11, 28)))
            self.assertFalse(DgprDailyRecord.objects.filter(site=self.dhansa, date=date(2026, 11, 28)).exists())

        # 2) After cutoff: today (2026-11-30) is locked for operator edits
        with patch("django.utils.timezone.localtime", return_value=after_cutoff), patch(
            "django.utils.timezone.localdate", return_value=date(2026, 11, 30)
        ):
            locked_payload = _payload(date(2026, 11, 30))
            locked_payload["net_billed"] = "99999"
            self.client.post("/dgpr/daily/save/", locked_payload)
            rec_today.refresh_from_db()
            self.assertEqual(rec_today.net_billed, 10500.0)

        # 3) Admin grants missed date 2026-11-28 at 14:00 (before cutoff) -> expires at 17:00 on 2026-11-30
        self.client.force_login(self.admin)
        with patch("django.utils.timezone.localtime", return_value=before_cutoff), patch(
            "django.utils.timezone.localdate", return_value=date(2026, 11, 30)
        ):
            g_resp = self.client.post("/dgpr/permissions/grant/", {
                "site": self.dhansa.pk,
                "month": "2026-11",
                "start_date": "2026-11-28",
                "note": "Operator field outage",
            })
            self.assertEqual(g_resp.status_code, 302)
            perm = DgprDatePermission.objects.get(site=self.dhansa, start_date=date(2026, 11, 28))
            self.assertEqual(perm.active_until_date, date(2026, 11, 30))

        # Operator can now fill 2026-11-28 before 17:00 cutoff
        self.client.force_login(self.operator)
        with patch("django.utils.timezone.localtime", return_value=before_cutoff), patch(
            "django.utils.timezone.localdate", return_value=date(2026, 11, 30)
        ):
            op_view = self.client.get(f"/dgpr/?month=2026-11&tab=filing&date=2026-11-28")
            self.assertContains(op_view, "Unlocked missed dates:")
            self.client.post("/dgpr/daily/save/", _payload(date(2026, 11, 28)))
            self.assertTrue(DgprDailyRecord.objects.filter(site=self.dhansa, date=date(2026, 11, 28)).exists())

        # Once 17:00 cutoff passes, the grant auto-expires and 2026-11-28 cannot be edited anymore
        with patch("django.utils.timezone.localtime", return_value=after_cutoff), patch(
            "django.utils.timezone.localdate", return_value=date(2026, 11, 30)
        ):
            expired_payload = _payload(date(2026, 11, 28))
            expired_payload["net_billed"] = "77777"
            self.client.post("/dgpr/daily/save/", expired_payload)
            self.assertEqual(
                DgprDailyRecord.objects.get(site=self.dhansa, date=date(2026, 11, 28)).net_billed,
                10500.0,
            )

        # 4) Admin grants allow_all_past and can revoke it manually
        self.client.force_login(self.admin)
        with patch("django.utils.timezone.localtime", return_value=before_cutoff), patch(
            "django.utils.timezone.localdate", return_value=date(2026, 11, 30)
        ):
            self.client.post("/dgpr/permissions/grant/", {
                "site": self.dhansa.pk,
                "month": "2026-11",
                "allow_all_past": "on",
            })
            all_perm = DgprDatePermission.objects.filter(site=self.dhansa, allow_all_past=True).first()
            self.assertIsNotNone(all_perm)

        self.client.force_login(self.operator)
        with patch("django.utils.timezone.localtime", return_value=before_cutoff), patch(
            "django.utils.timezone.localdate", return_value=date(2026, 11, 30)
        ):
            self.client.post("/dgpr/daily/save/", _payload(date(2026, 11, 15)))
            self.assertTrue(DgprDailyRecord.objects.filter(site=self.dhansa, date=date(2026, 11, 15)).exists())

        self.client.force_login(self.admin)
        self.client.post(f"/dgpr/permissions/{all_perm.id}/revoke/", {"month": "2026-11"})
        self.client.force_login(self.operator)
        with patch("django.utils.timezone.localtime", return_value=before_cutoff), patch(
            "django.utils.timezone.localdate", return_value=date(2026, 11, 30)
        ):
            self.client.post("/dgpr/daily/save/", _payload(date(2026, 11, 14)))
            self.assertFalse(DgprDailyRecord.objects.filter(site=self.dhansa, date=date(2026, 11, 14)).exists())

    def test_admin_dgpr_multi_month_range_and_till_date_pulse(self):
        from datetime import datetime
        from unittest.mock import patch
        from django.utils import timezone

        invs = self._add_default_inverters(self.dhansa)
        total_dc = sum(inv.dc_capacity for inv in invs)
        total_mods = sum(inv.total_modules for inv in invs)

        entries = [
            (date(2026, 8, 10), 4.0, 1000.0, 1100.0, 100),
            (date(2026, 9, 15), 5.0, 2000.0, 2200.0, 200),
            (date(2026, 10, 20), 6.0, 3000.0, 3300.0, 300),
            # Future record relative to 2026-10-25: must be excluded from "Till date"
            (date(2026, 12, 5), 9.0, 9000.0, 9900.0, 900),
        ]
        for d_val, irr, net_b, inv_gen, cleaned in entries:
            rec = DgprDailyRecord.objects.create(
                site=self.dhansa, date=d_val, irradiation=irr, net_billed=net_b
            )
            DgprInverterGeneration.objects.create(
                daily_record=rec,
                inverter=invs[0],
                generation_kwh=inv_gen,
                modules_cleaned=cleaned,
            )

        now_dt = timezone.make_aware(datetime(2026, 10, 25, 11, 0))
        self.client.force_login(self.admin)

        with patch("django.utils.timezone.localtime", return_value=now_dt), patch(
            "django.utils.timezone.localdate", return_value=date(2026, 10, 25)
        ):
            # 1. Default single month (2026-10) shows October only
            single_resp = self.client.get(f"/dgpr/?site={self.dhansa.pk}&month=2026-10")
            self.assertEqual(single_resp.status_code, 200)
            self.assertContains(single_resp, "3300.0 kWh")
            self.assertContains(single_resp, "1 / 31 days logged")

            # 2. Multi-month checkbox selection (Aug + Oct, non-consecutive)
            multi_resp = self.client.get(
                f"/dgpr/?site={self.dhansa.pk}&month=2026-10&months=2026-08&months=2026-10&period_mode=multi"
            )
            self.assertEqual(multi_resp.status_code, 200)
            self.assertContains(multi_resp, "Inverter Gen (Aug 2026, Oct 2026)")
            self.assertContains(multi_resp, "4400.0 kWh")
            self.assertContains(multi_resp, "Net Billed: 4000.0 kWh")
            self.assertContains(multi_resp, "10.00 kWh/m²")
            self.assertContains(multi_resp, "2 / 62 days logged")
            self.assertContains(multi_resp, f"400 / {total_mods} modules cleaned")
            expected_multi_pr = f"{(4000.0 / (total_dc * 10.0)) * 100:.2f}%"
            self.assertContains(multi_resp, expected_multi_pr)

            # 3. Direct Month Range (Aug -> Oct = 31 + 30 + 31 = 92 days)
            range_resp = self.client.get(
                f"/dgpr/?site={self.dhansa.pk}&month=2026-10&from_month=2026-08&to_month=2026-10&period_mode=range"
            )
            self.assertEqual(range_resp.status_code, 200)
            self.assertContains(range_resp, "Inverter Gen (Aug 2026 – Oct 2026)")
            self.assertContains(range_resp, "6600.0 kWh")
            self.assertContains(range_resp, "Net Billed: 6000.0 kWh")
            self.assertContains(range_resp, "15.00 kWh/m²")
            self.assertContains(range_resp, "3 / 92 days logged")
            self.assertContains(range_resp, f"600 / {total_mods} modules cleaned")

            # 4. Till date (first recorded date 2026-08-10 through 2026-10-25 = 77 days; excludes 2026-12-05)
            till_resp = self.client.get(
                f"/dgpr/?site={self.dhansa.pk}&month=2026-10&period_mode=till_date"
            )
            self.assertEqual(till_resp.status_code, 200)
            self.assertContains(till_resp, "Inverter Gen (Till Date (Aug 2026 – 25 Oct 2026))")
            self.assertContains(till_resp, "6600.0 kWh")
            self.assertContains(till_resp, "Net Billed: 6000.0 kWh")
            self.assertContains(till_resp, "3 / 77 days logged")

        # 5. Operators remain single-month scoped and do not trigger multi-month/till-date aggregation
        self.client.force_login(self.operator)
        with patch("django.utils.timezone.localtime", return_value=now_dt), patch(
            "django.utils.timezone.localdate", return_value=date(2026, 10, 25)
        ):
            op_resp = self.client.get("/dgpr/?month=2026-10&period_mode=till_date")
            self.assertEqual(op_resp.status_code, 200)
            self.assertContains(op_resp, "3300.0 kWh")
            self.assertNotContains(op_resp, "6600.0 kWh")

    def test_analytics_map_sites_and_lowest_inverter_remark_endpoints(self):
        import json
        from checklist.models import MapSite
        from dgpr.models import DgprLowestInverterRemark

        invs = self._add_default_inverters(self.dhansa)
        rec = DgprDailyRecord.objects.create(
            site=self.dhansa, date=date(2026, 10, 20), irradiation=5.5, net_billed=10000.0
        )
        for idx, inv in enumerate(invs, start=1):
            DgprInverterGeneration.objects.create(
                daily_record=rec,
                inverter=inv,
                generation_kwh=2000.0 + idx * 100.0,
                modules_cleaned=100,
            )

        from django.template.loader import render_to_string

        # Login page (map detached) + saved 3D map component & API
        login_resp = self.client.get("/login/")
        self.assertEqual(login_resp.status_code, 200)
        self.assertNotContains(login_resp, "india-site-map")
        self.assertIn("india-site-map", render_to_string("components/india_site_map.html"))
        map_resp = self.client.get("/api/map-sites/")
        self.assertEqual(map_resp.status_code, 200)

        # Admin: Analytics dashboard, JSON API, Inverter Remark, MapSite CRUD, and lowest remark
        self.client.force_login(self.admin)
        an_page = self.client.get("/analytics/")
        self.assertEqual(an_page.status_code, 200)
        self.assertContains(an_page, "Solar Insights")

        an_json = self.client.get(f"/api/analytics/?site={self.dhansa.pk}&inv_month=2026-10")
        self.assertEqual(an_json.status_code, 200)
        payload = an_json.json()
        self.assertIn("summary", payload)
        self.assertIn("inverters_by_site", payload)

        rem_api = self.client.post(
            "/api/analytics/inverter-remark/",
            data=json.dumps({
                "site_id": self.dhansa.pk,
                "inv_month": "2026-10",
                "lowest_inverter_name": "Inverter 1",
                "remark": "String 4 breaker tripped briefly",
            }),
            content_type="application/json",
        )
        self.assertEqual(rem_api.status_code, 200)
        self.assertTrue(rem_api.json().get("ok"))
        self.assertEqual(
            DgprLowestInverterRemark.objects.get(site=self.dhansa, year=2026, month=10).remark,
            "String 4 breaker tripped briefly",
        )

        # DGPR page inline lowest inverter remark POST
        dgpr_rem = self.client.post("/dgpr/lowest-remark/save/", {
            "site": self.dhansa.pk,
            "month": "2026-10",
            "lowest_inverter_name": "Inverter 1",
            "remark": "Updated from DGPR filing tab",
        })
        self.assertEqual(dgpr_rem.status_code, 302)
        self.assertEqual(
            DgprLowestInverterRemark.objects.get(site=self.dhansa, year=2026, month=10).remark,
            "Updated from DGPR filing tab",
        )

        # Admin Settings MapSite add & delete
        add_map = self.client.post("/admin-settings/", {
            "add_map_site": "1",
            "name": "Test Rajasthan Park",
            "state": "Rajasthan",
            "latitude": "27.5396",
            "longitude": "71.9153",
            "generation_mwh": "125.5",
        })
        self.assertRedirects(add_map, "/admin-settings/")
        ms = MapSite.objects.get(name="Test Rajasthan Park")
        self.assertContains(self.client.get("/api/map-sites/"), "Test Rajasthan Park")
        del_map = self.client.post("/admin-settings/", {
            "delete_map_site": "1",
            "map_site_id": str(ms.pk),
        })
        self.assertRedirects(del_map, "/admin-settings/")
        self.assertFalse(MapSite.objects.filter(pk=ms.pk).exists())

    def test_reui_admin_navbar_and_divided_dgpr_upload_export_remarks_tabs(self):
        self._add_default_inverters(self.dhansa)

        # Admin sees grouped ReUI hover dropdowns: Monitoring, Operations, Administration, Mail Reports, DGPR
        self.client.force_login(self.admin)
        home = self.client.get("/")
        self.assertEqual(home.status_code, 200)
        html = home.content.decode()
        self.assertIn("data-reui-nav", html)
        for label in (
            "Monitoring",
            "Operations",
            "Administration",
            "Mail Reports",
            "Daily Filing &amp; Sheets",
            "Upload &amp; Setup",
            "Export Workbook",
            "Inverter Remarks",
        ):
            self.assertIn(label, html)

        # Daily Filing tab keeps header shortcuts and moves Lowest Remark out to tab=remarks
        filing = self.client.get(f"/dgpr/?site={self.dhansa.pk}&month=2026-10&tab=filing")
        self.assertEqual(filing.status_code, 200)
        self.assertContains(filing, "Upload &amp; Import")
        self.assertContains(filing, "Configure Inverters")
        self.assertContains(filing, "Export Monthly DPGR Excel")
        self.assertNotContains(filing, "Save Monthly Remark")

        # Dedicated Upload tab + separated /dgpr/setup/
        up = self.client.get(f"/dgpr/?site={self.dhansa.pk}&month=2026-10&tab=upload")
        self.assertEqual(up.status_code, 200)
        self.assertContains(up, "Upload &amp; Import DPGR Sheet")
        self.assertContains(up, "Configure Site Inverters →")

        setup = self.client.get(f"/dgpr/setup/?site={self.dhansa.pk}&month=2026-10")
        self.assertEqual(setup.status_code, 200)
        self.assertContains(setup, "Open Upload &amp; Import DPGR →")

        # Dedicated Export & Remarks tabs
        exp = self.client.get(f"/dgpr/?site={self.dhansa.pk}&month=2026-10&tab=export")
        self.assertEqual(exp.status_code, 200)
        self.assertContains(exp, "Download 8-Sheet DPGR Workbook")

        rem = self.client.get(f"/dgpr/?site={self.dhansa.pk}&month=2026-10&tab=remarks")
        self.assertEqual(rem.status_code, 200)
        self.assertContains(rem, "Monthly Lowest Performing Inverter Remark")
        self.assertContains(rem, "Saved Monthly Remarks")

        # Saving remark redirects back to tab=remarks
        post_rem = self.client.post("/dgpr/lowest-remark/save/", {
            "site": self.dhansa.pk,
            "month": "2026-10",
            "lowest_inverter_name": "Inverter 2",
            "remark": "Grid undervoltage trip",
        })
        self.assertIn("&tab=remarks", post_rem["Location"])

        # Operator keeps flat navbar (no Admin dropdowns), can view export & remarks, cannot open tab=upload
        self.client.force_login(self.operator)
        op_up = self.client.get("/dgpr/?month=2026-10&tab=upload")
        self.assertEqual(op_up.status_code, 200)
        self.assertNotContains(op_up, "data-reui-nav")
        self.assertNotContains(op_up, "Upload &amp; Import DPGR Sheet —")
        self.assertEqual(self.client.get("/dgpr/?month=2026-10&tab=export").status_code, 200)
        self.assertEqual(self.client.get("/dgpr/?month=2026-10&tab=remarks").status_code, 200)

    def test_analytics_dynamic_target_uses_logged_days_and_net_billed(self):
        self.client.force_login(self.admin)
        DgprMonthlyTarget.objects.create(
            site=self.dhansa,
            year=2026,
            month=12,
            projected_generation_kwh=31000.0,  # 1,000 kWh/day across 31 days in Dec
            projected_gii=155.0,  # 5.0 kWh/m²/day across 31 days in Dec
        )
        inv = DgprInverter.objects.create(
            site=self.dhansa,
            name="INV-1",
            sr_no=1,
            inverter_capacity_kw=500.0,
            total_modules=1000,
            module_wp_kw=0.55,
            is_active=True,
        )
        for day_num in (1, 2):
            rec = DgprDailyRecord.objects.create(
                site=self.dhansa,
                date=date(2026, 12, day_num),
                net_billed=1200.0,
                irradiation=4.5,
            )
            DgprInverterGeneration.objects.create(
                daily_record=rec,
                inverter=inv,
                generation_kwh=1500.0,
            )

        resp = self.client.get(f"/api/analytics/?range=30&site={self.dhansa.pk}")
        self.assertEqual(resp.status_code, 200)
        summary = resp.json()["summary"]
        self.assertEqual(summary["logged_days"], 2)
        self.assertEqual(summary["target_days_label"], "2/31 days")
        self.assertEqual(summary["net_billed_mwh"], 2.4)
        self.assertEqual(summary["gen_mwh"], 3.0)
        self.assertEqual(summary["target_mwh"], 2.0)
        self.assertEqual(summary["target_actual_mwh"], 2.4)
        self.assertEqual(summary["target_pct"], 120.0)
        self.assertEqual(summary["target_diff_mwh"], 0.4)
        self.assertEqual(summary["target_diff_pct"], 20.0)
        self.assertEqual(summary["target_irr_kwh_m2"], 10.0)
        self.assertEqual(summary["target_irr_actual_kwh_m2"], 9.0)
        self.assertEqual(summary["target_irr_pct"], 90.0)
        self.assertEqual(summary["target_irr_diff"], -1.0)
        self.assertEqual(summary["target_irr_diff_pct"], -10.0)

        # Static comparison chart title with dynamic filter subtitle across modes
        for params, expected_sub_part in (
            ("cmp_mode=year&cmp_year=2026", "Monthly (Full Year)"),
            ("cmp_mode=month_yoy&cmp_month=9&cmp_years=5", "Same Month Across Years · Every Sep"),
            ("cmp_mode=quarter_yoy&cmp_quarter=4&cmp_years=5", "Quarter Across Years · Q4"),
        ):
            cmp_resp = self.client.get(f"/api/analytics/?range=30&site={self.dhansa.pk}&{params}")
            self.assertEqual(cmp_resp.status_code, 200)
            cmp_obj = cmp_resp.json()["comparison"]
            self.assertEqual(cmp_obj["title"], "Generation Comparison")
            self.assertIn(expected_sub_part, cmp_obj["subtitle"])

        # When no DgprMonthlyTarget exists, Analytics returns None (no 4.2 fallback)
        DgprMonthlyTarget.objects.filter(site=self.dhansa, year=2026, month=12).delete()
        no_t_resp = self.client.get(f"/api/analytics/?range=30&site={self.dhansa.pk}")
        self.assertEqual(no_t_resp.status_code, 200)
        no_t_summary = no_t_resp.json()["summary"]
        self.assertIsNone(no_t_summary["target_mwh"])
        self.assertIsNone(no_t_summary["target_pct"])
        self.assertIsNone(no_t_summary["target_diff_mwh"])
        self.assertIsNone(no_t_summary["target_diff_pct"])
        self.assertIsNone(no_t_summary["target_irr_kwh_m2"])
        self.assertIsNone(no_t_summary["target_irr_pct"])
        self.assertIsNone(no_t_summary["target_irr_diff"])
        self.assertIsNone(no_t_summary["target_irr_diff_pct"])

        # Admin dashboard shows compact Checklist Compliance card + 3 Target-Relative KPI cards
        admin_resp = self.client.get("/")
        self.assertEqual(admin_resp.status_code, 200)
        self.assertContains(admin_resp, "pulse-card-compliance is-compact")
        self.assertContains(admin_resp, "Inverter Export vs Target (MTD)")
        self.assertContains(admin_resp, "PR Recorded vs Projected PR (MTD)")
        self.assertContains(admin_resp, "Irradiation (GII) vs Projected GII (MTD)")
        self.assertContains(admin_resp, 'id="admin-kpi-sites"')

        # Apples-to-apples: if another site has generation but NO target, Analytics & Admin only compare targeted sites
        from checklist.models import Site as _Site
        untargeted_site = _Site.objects.create(name="Untargeted Plant", active=True)
        DgprDailyRecord.objects.create(
            site=untargeted_site,
            date=date(2026, 12, 1),
            net_billed=9000.0,
            irradiation=4.0,
        )
        DgprMonthlyTarget.objects.create(
            site=self.dhansa,
            year=2026,
            month=12,
            projected_generation_kwh=31000.0,
        )
        fleet_resp = self.client.get("/api/analytics/?range=30&cmp_start=2026-12-01&cmp_end=2026-12-31")
        self.assertEqual(fleet_resp.status_code, 200)
        fleet_sum = fleet_resp.json()["summary"]
        self.assertEqual(fleet_sum["target_mwh"], 2.0)
        self.assertEqual(fleet_sum["target_actual_mwh"], 2.4)
        self.assertEqual(fleet_sum["target_pct"], 120.0)

        # Site Comparison exposes both Gen Yield (specific_yield) & Export Yield (export_yield)
        dh_site = next(s for s in fleet_resp.json()["sites"] if s["id"] == self.dhansa.pk)
        # DC capacity = 1000 * 0.55 = 550 kWp; Gen = 3000 kWh; Net Export = 2400 kWh
        self.assertEqual(dh_site["specific_yield"], round(3000.0 / 550.0, 2))
        self.assertEqual(dh_site["export_yield"], round(2400.0 / 550.0, 2))
        dh_cmp = next(s for s in fleet_resp.json()["cmp_sites"] if s["id"] == self.dhansa.pk)
        self.assertEqual(dh_cmp["specific_yield"], round(3000.0 / 550.0, 2))
        self.assertEqual(dh_cmp["export_yield"], round(2400.0 / 550.0, 2))
        self.assertIn("export_yield_delta_pct", dh_cmp)

        # Projected vs Actual comparison series: omit whichever side is unavailable
        DgprMonthlyTarget.objects.filter(site=self.dhansa, year=2026, month=12).update(
            projected_generation_kwh=31000.0,
            projected_pr=80.0,
            projected_gii=155.0,  # 155 / 31 = 5.0 kWh/m2/day
        )
        # Month 11 (Nov 2026): projected target ONLY, no actual data uploaded
        DgprMonthlyTarget.objects.create(
            site=self.dhansa,
            year=2026,
            month=11,
            projected_generation_kwh=30000.0,
            projected_pr=78.0,
            projected_gii=120.0,  # 120 / 30 = 4.0 kWh/m2/day
        )
        # Month 10 (Oct 2026): actual data ONLY, no target configured
        oct_rec = DgprDailyRecord.objects.create(
            site=self.dhansa, date=date(2026, 10, 5), net_billed=1000.0, irradiation=4.0
        )
        DgprInverterGeneration.objects.create(
            daily_record=oct_rec, inverter=inv, generation_kwh=1760.0
        )
        cmp_yr_resp = self.client.get(
            f"/api/analytics/?range=30&site={self.dhansa.pk}&cmp_mode=year&cmp_year=2026"
        )
        self.assertEqual(cmp_yr_resp.status_code, 200)
        bars_by_lbl = {b["label"]: b for b in cmp_yr_resp.json()["comparison"]["bars"]}

        # Dec has both actual and projected
        dec = bars_by_lbl["Dec"]
        self.assertEqual(dec["actual_gen_mwh"], 3.0)
        self.assertEqual(dec["projected_gen_mwh"], 31.0)
        self.assertEqual(dec["actual_net_billed_mwh"], 2.4)
        self.assertEqual(dec["projected_net_billed_mwh"], 31.0)
        self.assertEqual(dec["actual_avg_irr"], 4.5)
        self.assertEqual(dec["projected_avg_irr"], 5.0)
        self.assertEqual(dec["actual_cum_irr"], 9.0)
        self.assertEqual(dec["projected_cum_irr"], 155.0)
        self.assertEqual(dec["actual_pr_pct"], round((3000.0 / (550.0 * 9.0)) * 100.0, 1))
        self.assertEqual(dec["projected_pr_pct"], 80.0)

        # Nov has projected only (actual is None)
        nov = bars_by_lbl["Nov"]
        self.assertIsNone(nov["actual_gen_mwh"])
        self.assertIsNone(nov["actual_net_billed_mwh"])
        self.assertIsNone(nov["actual_avg_irr"])
        self.assertIsNone(nov["actual_cum_irr"])
        self.assertIsNone(nov["actual_pr_pct"])
        self.assertEqual(nov["projected_gen_mwh"], 30.0)
        self.assertEqual(nov["projected_avg_irr"], 4.0)
        self.assertEqual(nov["projected_cum_irr"], 120.0)
        self.assertEqual(nov["projected_pr_pct"], 78.0)

        # Oct has actual only (projected is None)
        oct_b = bars_by_lbl["Oct"]
        self.assertEqual(oct_b["actual_gen_mwh"], 1.76)
        self.assertEqual(oct_b["actual_net_billed_mwh"], 1.0)
        self.assertEqual(oct_b["actual_avg_irr"], 4.0)
        self.assertEqual(oct_b["actual_cum_irr"], 4.0)
        self.assertEqual(oct_b["actual_pr_pct"], round((1760.0 / (550.0 * 4.0)) * 100.0, 1))
        self.assertIsNone(oct_b["projected_gen_mwh"])
        self.assertIsNone(oct_b["projected_avg_irr"])
        self.assertIsNone(oct_b["projected_cum_irr"])
        self.assertIsNone(oct_b["projected_pr_pct"])

        # Jan has neither actual nor projected
        jan = bars_by_lbl["Jan"]
        self.assertIsNone(jan["actual_gen_mwh"])
        self.assertIsNone(jan["projected_gen_mwh"])
        self.assertIsNone(jan["actual_pr_pct"])
        self.assertIsNone(jan["projected_pr_pct"])
        self.assertIsNone(dec["actual_revenue_inr"])
        self.assertIsNone(dec["projected_revenue_inr"])

        # Revenue (₹) uses DgprSiteSetting.tariff_inr when configured
        from dgpr.models import DgprSiteSetting
        DgprSiteSetting.objects.update_or_create(site=self.dhansa, defaults={"tariff_inr": 4.5})
        rev_resp = self.client.get(
            f"/api/analytics/?range=30&site={self.dhansa.pk}&cmp_mode=year&cmp_year=2026"
        )
        self.assertEqual(rev_resp.status_code, 200)
        rev_bars = {b["label"]: b for b in rev_resp.json()["comparison"]["bars"]}
        self.assertEqual(rev_bars["Dec"]["actual_revenue_inr"], 10800.0)   # 2400 kWh * 4.5
        self.assertEqual(rev_bars["Dec"]["projected_revenue_inr"], 139500.0)  # 31000 kWh * 4.5
        self.assertIsNone(rev_bars["Nov"]["actual_revenue_inr"])
        self.assertEqual(rev_bars["Nov"]["projected_revenue_inr"], 135000.0)  # 30000 kWh * 4.5
        self.assertEqual(rev_bars["Oct"]["actual_revenue_inr"], 4500.0)    # 1000 kWh * 4.5
        self.assertIsNone(rev_bars["Oct"]["projected_revenue_inr"])

        page_resp = self.client.get("/analytics/")
        self.assertEqual(page_resp.status_code, 200)
        self.assertContains(page_resp, "solar-analytics.css?v=26")
        self.assertContains(page_resp, "solar-analytics.js?v=92")

    def test_dgpr_excel_diff_color_coding_and_dashboard_alerts(self):
        from datetime import date, timedelta
        from io import BytesIO
        from django.utils import timezone
        from openpyxl import load_workbook
        from dgpr.services.exports import build_dgpr_excel_bytes

        today = timezone.localdate()
        # Ensure inverter exists for self.dhansa
        inv = DgprInverter.objects.filter(site=self.dhansa, is_active=True).first()
        if not inv:
            inv = DgprInverter.objects.create(
                site=self.dhansa,
                sr_no=1,
                name="INV-01",
                inverter_capacity_kw=500.0,
                total_modules=1000,
                module_wp_kw=0.55,
            )

        d_normal = today - timedelta(days=3)  # -2.0% -> uncolored
        d_warn = today - timedelta(days=2)    # +3.5% -> yellow
        d_alert = today - timedelta(days=1)   # +6.0% -> red + alert

        for d, net_val in [(d_normal, 980.0), (d_warn, 1035.0), (d_alert, 1060.0)]:
            rec, _ = DgprDailyRecord.objects.update_or_create(
                site=self.dhansa,
                date=d,
                defaults={"net_billed": net_val, "irradiation": 4.5},
            )
            DgprInverterGeneration.objects.update_or_create(
                daily_record=rec,
                inverter=inv,
                defaults={"generation_kwh": 1000.0},
            )

        # Verify Excel export color coding on Sheet 1 (GENERATION)
        raw_xlsx = build_dgpr_excel_bytes(self.dhansa, d_alert.year, d_alert.month)
        wb = load_workbook(BytesIO(raw_xlsx))
        ws1 = wb["GENERATION"]

        diff_row = None
        for r in range(1, ws1.max_row + 1):
            if str(ws1.cell(r, 1).value or "").strip() == "Net Billed Vs Inverter Generation Difference":
                diff_row = r
                break
        self.assertIsNotNone(diff_row)

        def _col_for(target_date):
            for c in range(6, ws1.max_column):
                val = ws1.cell(2, c).value
                if isinstance(val, date) and val == target_date:
                    return c
            return 6 + (target_date.day - 1)

        if d_normal.month == d_alert.month:
            c_norm = _col_for(d_normal)
            self.assertNotIn((ws1.cell(diff_row, c_norm).fill.fgColor.rgb or "").upper(), ("00FFE699", "FFFFE699", "00FFC7CE", "FFFFC7CE"))
        if d_warn.month == d_alert.month:
            c_warn = _col_for(d_warn)
            self.assertTrue((ws1.cell(diff_row, c_warn).fill.fgColor.rgb or "").upper().endswith("FFE699"))
        c_alert = _col_for(d_alert)
        self.assertTrue((ws1.cell(diff_row, c_alert).fill.fgColor.rgb or "").upper().endswith("FFC7CE"))

        # Conditional formatting rules exist on diff_row
        cf_formulas = [
            f
            for cf in ws1.conditional_formatting
            if str(cf.sqref).endswith(str(diff_row))
            for rule in cf.rules
            for f in (rule.formula or [])
        ]
        self.assertTrue(any(">0.05" in f for f in cf_formulas))
        self.assertTrue(any(">0.02" in f and "<=0.05" in f for f in cf_formulas))

        # Verify Admin dashboard dropdown and DGPR alert
        self.client.force_login(self.admin)
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'id="id_alert_type"')
        self.assertContains(resp, "Checklist Alerts")
        self.assertContains(resp, "DGPR Alerts")
        self.assertContains(resp, "+6.0%")
        self.assertContains(resp, "Net Billed vs Inverter Gen")
        self.assertNotContains(resp, "+3.5%")

        # Add second active inverter so missing-inverter detection triggers
        inv2 = DgprInverter.objects.create(
            site=self.dhansa,
            sr_no=2,
            name="INV-02",
            inverter_capacity_kw=500.0,
            total_modules=1000,
            module_wp_kw=0.55,
        )
        # Add negative warning (-9.0%) and negative alert (-12.0%) days
        d_neg_warn = today - timedelta(days=5)   # -9.0% -> yellow in Excel, no alert
        d_neg_alert = today - timedelta(days=4)  # -12.0% -> red in Excel + alert
        for d, net_val in [(d_neg_warn, 910.0), (d_neg_alert, 880.0)]:
            rec, _ = DgprDailyRecord.objects.update_or_create(
                site=self.dhansa,
                date=d,
                defaults={"net_billed": net_val, "irradiation": 4.5},
            )
            DgprInverterGeneration.objects.update_or_create(
                daily_record=rec,
                inverter=inv,
                defaults={"generation_kwh": 500.0},
            )
            DgprInverterGeneration.objects.update_or_create(
                daily_record=rec,
                inverter=inv2,
                defaults={"generation_kwh": 500.0},
            )

        # Verify negative Excel fills & conditional formatting
        raw_xlsx_neg = build_dgpr_excel_bytes(self.dhansa, d_neg_alert.year, d_neg_alert.month)
        wb_neg = load_workbook(BytesIO(raw_xlsx_neg))
        ws1_neg = wb_neg["GENERATION"]
        diff_row_neg = next(
            r for r in range(1, ws1_neg.max_row + 1)
            if str(ws1_neg.cell(r, 1).value or "").strip() == "Net Billed Vs Inverter Generation Difference"
        )
        if d_neg_warn.month == d_neg_alert.month:
            c_nw = 6 + (d_neg_warn.day - 1)
            self.assertTrue((ws1_neg.cell(diff_row_neg, c_nw).fill.fgColor.rgb or "").upper().endswith("FFE699"))
        c_na = 6 + (d_neg_alert.day - 1)
        self.assertTrue((ws1_neg.cell(diff_row_neg, c_na).fill.fgColor.rgb or "").upper().endswith("FFC7CE"))
        cf_formulas_neg = [
            f
            for cf in ws1_neg.conditional_formatting
            if str(cf.sqref).endswith(str(diff_row_neg))
            for rule in cf.rules
            for f in (rule.formula or [])
        ]
        self.assertTrue(any("<-0.1" in f for f in cf_formulas_neg))
        self.assertTrue(any("<-0.08" in f for f in cf_formulas_neg))

        # Dashboard shows -12.0% alert and missing INV-02 warning on d_alert
        resp2 = self.client.get("/")
        self.assertEqual(resp2.status_code, 200)
        self.assertContains(resp2, "-12.0%")
        self.assertNotContains(resp2, "-9.0%")
        self.assertContains(resp2, "1 inverter missing reading (INV-02)")

        # Mark d_alert as Resolved with a note via /dgpr/alerts/toggle/
        toggle_resp = self.client.post(
            "/dgpr/alerts/toggle/",
            {
                "site_id": self.dhansa.pk,
                "alert_date": d_alert.isoformat(),
                "alert_type": "net_billed_diff",
                "status": "1",
                "note": "Verified missing INV-02 log",
                "next": "/",
            },
            follow=True,
        )
        self.assertEqual(toggle_resp.status_code, 200)
        self.assertContains(toggle_resp, "Verified missing INV-02 log")
        from dgpr.models import DgprAlertResolution
        res = DgprAlertResolution.objects.get(site=self.dhansa, alert_date=d_alert, alert_type="net_billed_diff")
        self.assertTrue(res.is_resolved)
        self.assertEqual(res.note, "Verified missing INV-02 log")

    def test_analytics_cleaning_impact_pre_post_and_money_saved(self):
        from datetime import date
        from dgpr.models import DgprSiteSetting

        DgprSiteSetting.objects.update_or_create(site=self.dhansa, defaults={"tariff_inr": 5.0})
        inv1 = DgprInverter.objects.create(
            site=self.dhansa, sr_no=1, name="INV-01",
            inverter_capacity_kw=500.0, total_modules=1000, module_wp_kw=0.55,
        )
        inv2 = DgprInverter.objects.create(
            site=self.dhansa, sr_no=2, name="INV-02",
            inverter_capacity_kw=500.0, total_modules=1000, module_wp_kw=0.55,
        )
        # Total DC capacity = 1100 kWp
        # Pre days: Dec 1, Dec 2 (PR ~ 70%)
        # Clean day: Dec 3 (INV-01: 400 modules, INV-02: 300 modules)
        # Post days: Dec 4, Dec 5 (PR ~ 75%)
        rows = [
            (date(2026, 12, 1), 4.0, 3080.0, 2900.0, 0, 0),
            (date(2026, 12, 2), 4.0, 3080.0, 2900.0, 0, 0),
            (date(2026, 12, 3), 4.0, 3100.0, 2950.0, 400, 300),
            (date(2026, 12, 4), 5.0, 4125.0, 3950.0, 0, 0),
            (date(2026, 12, 5), 5.0, 4125.0, 3950.0, 0, 0),
        ]
        for d, irr, gen_tot, net_b, c1, c2 in rows:
            rec, _ = DgprDailyRecord.objects.update_or_create(
                site=self.dhansa, date=d, defaults={"irradiation": irr, "net_billed": net_b}
            )
            DgprInverterGeneration.objects.update_or_create(
                daily_record=rec, inverter=inv1, defaults={"generation_kwh": gen_tot / 2.0, "modules_cleaned": c1}
            )
            DgprInverterGeneration.objects.update_or_create(
                daily_record=rec, inverter=inv2, defaults={"generation_kwh": gen_tot / 2.0, "modules_cleaned": c2}
            )

        self.client.force_login(self.admin)
        resp = self.client.get(
            f"/api/analytics/?site={self.dhansa.pk}&start_date=2026-12-01&end_date=2026-12-05&clean_window=3"
        )
        self.assertEqual(resp.status_code, 200)
        ci = resp.json()["cleaning_impact"]
        self.assertEqual(ci["window_days"], 3)
        self.assertEqual(len(ci["events"]), 1)
        ev = ci["events"][0]
        self.assertEqual(ev["date"], "2026-12-03")
        self.assertEqual(ev["total_cleaned"], 700)
        self.assertEqual([(c["name"], c["modules"]) for c in ev["cleaned_items"]], [("INV-01", 400), ("INV-02", 300)])
        self.assertEqual(ev["pre_days"], 2)
        self.assertEqual(ev["post_days"], 2)
        self.assertEqual(ev["confidence"], "high")
        self.assertEqual(ev["pre_pr"], 70.0)
        self.assertEqual(ev["post_pr"], 75.0)
        self.assertEqual(ev["pr_gain_pts"], 5.0)
        # Weather-normalized gain: 5% * 1100 kWp * 5.0 irr = 275.0 kWh/d -> * 5.0 ₹ = 1375.0 ₹/d
        self.assertEqual(ev["est_kwh_saved"], 275.0)
        self.assertEqual(ev["money_saved_inr"], 1375.0)



