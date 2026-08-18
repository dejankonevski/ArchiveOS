import tempfile
import unittest
import os
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace

import server


class ArchiveOSV2Tests(unittest.TestCase):
    def test_greek_utility_ocr_extracts_amount_due_date_and_consumption(self):
        result = server.extract_bill_ocr_data(
            """
            ΛΟΓΑΡΙΑΣΜΟΣ ΗΛΕΚΤΡΙΚΟΥ ΡΕΥΜΑΤΟΣ
            Συνολικό ποσό: 85,40 EUR
            Κατανάλωση 312 kWh
            Ημερομηνία λήξης: 30/08/2026
            """,
            "λογαριασμός.pdf",
        )
        self.assertEqual(result["amount_cents"], 8540)
        self.assertEqual(result["currency"], "EUR")
        self.assertEqual(result["due_date"], "2026-08-30")
        self.assertEqual(result["consumption_value"], 312.0)
        self.assertEqual(result["consumption_unit"], "kWh")

    def test_vodovod_ocr_extracts_month_and_total_cost(self):
        result = server.extract_bill_ocr_data(
            """
            ЈП ВОДОВОД И КАНАЛИЗАЦИЈА
            Достава: УЛ.МАЈАКОВСКИ БР.44/1-13 ЦЕНТАР
            Фактура/Фолио број: 95016021161395
            Период: 06/2026
            Рок на плаќање: 20/07/2026
            Вкупен износ на фактура: 210,00 ден
            Водомер (m3): 18,50
            """,
            "vodovod-june.pdf",
        )
        self.assertEqual(result["category_name"], "Vodovod")
        self.assertEqual(result["bill_month"], "2026-06")
        self.assertEqual(result["amount_cents"], 21000)
        self.assertEqual(result["due_date"], "2026-07-20")

    def test_macedonian_electricity_invoice_without_logo_is_classified_as_evn(self):
        result = server.extract_bill_ocr_data(
            """
            Фактура број: 1165296374 - 0
            Фактура за период 13.06.2026 - 15.07.2026
            Надомест за потрошена електрична енергија 1.281,04
            Надомест за пренос и дистрибуција на електрична енергија 759,66
            Износ за плаќање по фактура со рок до 06.08.2026 2.828,00
            Вкупно за плаќање 3.796,00
            """,
            "Screenshot_2026-07-28.png",
        )
        self.assertEqual(result["category_name"], "EVN")
        self.assertEqual(result["amount_cents"], 379600)
        self.assertEqual(result["due_date"], "2026-08-06")

    def test_proinvoice_filename_remains_an_invoice_category(self):
        result = server.extract_bill_ocr_data(
            "Вкупно за плаќање 6.490,00 денари.",
            "ProInvoice_7123728_090626-111634.pdf",
        )
        self.assertEqual(result["category_name"], "Invoice")

    def test_pdf_page_groups_are_complete_and_non_overlapping(self):
        self.assertEqual(server.normalize_pdf_page_groups([[1, 2], [3], [4, 5]], 5), [[1, 2], [3], [4, 5]])
        self.assertEqual(server.normalize_pdf_page_groups("", 3), [[1], [2], [3]])
        with self.assertRaises(ValueError):
            server.normalize_pdf_page_groups([[1, 2], [2, 3]], 3)

    def test_alternative_surname_matches_family_member(self):
        variants = server.member_name_variants("Ivana Konevska", "Ivana Stefanova, Ivana Petrova")
        self.assertEqual(variants, ["Ivana Konevska", "Ivana Stefanova", "Ivana Petrova"])
        with patch(
            "server.local_ml_settings",
            return_value={"provider": "disabled", "model": "", "endpoint": ""},
        ):
            suggestion = server.suggest_from_text(
                "Certificate for Ivana Stefanova",
                "childhood-certificate.pdf",
                [{"id": "wife", "full_name": "Ivana Konevska", "aliases": "Ivana Stefanova"}],
            )
        self.assertIn("wife", suggestion["suggested_member_ids"])

    @patch("server.shutil.which", return_value="/usr/bin/pdfinfo")
    @patch("server.subprocess.run")
    def test_multi_page_pdf_is_flagged_as_packet_candidate(self, run, _which):
        run.return_value = SimpleNamespace(returncode=0, stdout="Pages:           4\n", stderr="")
        candidate = server.pdf_packet_candidate(Path("packet.pdf"))
        self.assertTrue(candidate["needs_review"])
        self.assertEqual(candidate["page_count"], 4)

    def test_all_supported_tesseract_languages_are_configured(self):
        languages = set(server.configured_tesseract_languages().split("+"))
        self.assertTrue({"ell", "mkd", "eng", "sqi", "deu", "spa", "fra"} <= languages)

    def test_macedonian_document_beats_greek_gibberish_in_ocr_scoring(self):
        macedonian = """
        РЕПУБЛИКА СЕВЕРНА МАКЕДОНИЈА
        ИЗВОД ОД МАТИЧНАТА КНИГА НА УМРЕНИТЕ
        Име ЃОРЃИ
        Презиме НИКОЛОВСКИ
        ОПШТИНА СКОПЈЕ
        """
        greek_gibberish = "Τακόος Νοήπμεσα πό Τε Όρ ο ύακομο ΝΟΤΟRIV τής"
        self.assertGreater(
            server.ocr_text_quality_score(macedonian, "mkd+eng"),
            server.ocr_text_quality_score(greek_gibberish, "ell+eng"),
        )

    def test_quality_name_uses_recognized_first_and_last_name(self):
        document = {
            "full_name": "",
            "title": "Death certificate",
            "original_name": "scan.pdf",
            "extracted_json": '{"first_name":"ЃОРЃИ","last_name":"НИКОЛОВСКИ"}',
        }
        self.assertEqual(server._document_field(document, "full_name"), "ЃОРЃИ НИКОЛОВСКИ")

    def test_quality_name_can_use_clear_person_name_from_title(self):
        document = {
            "full_name": "",
            "title": "Gjorgji Nikolovski – Umreni",
            "original_name": "Gjorgji_Nikolovski_-_Umreni.pdf",
            "extracted_json": "{}",
        }
        self.assertEqual(server._document_field(document, "full_name"), "Gjorgji Nikolovski")

    def test_duplicate_similarity_normalizes_dates_and_numbers(self):
        score = server.document_similarity(
            "Σύνολο 85,40 EUR στις 30/08/2026",
            "Σύνολο 92,10 EUR στις 31/08/2026",
        )
        self.assertGreater(score, 0.8)

    def test_recurring_utility_bills_are_not_semantic_duplicates(self):
        first = {
            "document_type": "utility_bill", "title": "Utility bill - EVN", "issue_date": "Скопје, 24.09.2025",
            "ocr_text": "EVN Фактура број: 1156450692 - 3 Место и датум на издавање: Скопје, 24.09.2025",
            "extracted_json": '{"фактура_број": "1156450692 - 3"}',
        }
        second = {
            "document_type": "utility_bill", "title": "Utility bill - EVN", "issue_date": "Скопје, 24.10.2025",
            "ocr_text": "EVN Фактура број: 1157391606 - 4 Место и датум на издавање: Скопје, 24.10.2025",
            "extracted_json": '{"фактура_број": "1157391606 - 4"}',
        }
        self.assertTrue(server.semantic_duplicate_conflict(first, second))

    def test_same_amount_water_bills_for_different_homes_are_not_duplicates(self):
        first = {
            "document_type": "invoice", "title": "Vodovod June", "issue_date": "2026-06-20",
            "ocr_text": "ВОДОВОД\nДостава: УЛ. КИСЕЛА ВОДА БР.12/32\nПериод: 06/2026\nВкупен износ на фактура: 210,00 ден",
            "extracted_json": "{}",
            "original_name": "water-a.pdf",
        }
        second = {
            "document_type": "invoice", "title": "Vodovod June", "issue_date": "2026-06-20",
            "ocr_text": "ВОДОВОД\nДостава: УЛ. МАЈАКОВСКИ БР.44/1-13\nПериод: 06/2026\nВкупен износ на фактура: 210,00 ден",
            "extracted_json": "{}",
            "original_name": "water-b.pdf",
        }
        self.assertTrue(server.semantic_duplicate_conflict(first, second))

    def test_critical_review_asks_only_for_uncertain_contextual_fields(self):
        review = server.build_critical_review({
            "suggested_document_type": "birth_certificate",
            "structured_fields": {},
            "field_details": [],
            "date_candidates": ["1953-02-26", "2026-07-21"],
            "suggested_member_ids": ["member-1"],
        })
        keys = {item["key"] for item in review}
        self.assertIn("birth_date", keys)
        self.assertIn("issue_date", keys)
        self.assertIn("member_ids", keys)
        self.assertTrue(any("birth date" in item["question"].lower() for item in review))

    def test_summary_and_facts_explain_what_matters(self):
        summary, facts = server.build_document_summary({
            "suggested_title": "Blagoja birth certificate",
            "suggested_document_type": "birth_certificate",
            "structured_fields": {
                "full_name": "Blagoja Konevski",
                "birth_date": "1953-02-26",
                "issue_date": "Скопје, 24.02.2026",
            },
            "ocr_text": "BIRTH CERTIFICATE\nBlagoja Konevski\nDate of birth: 26.02.1953",
        })
        self.assertIn("birth certificate", summary)
        self.assertIn("Person: Blagoja Konevski", facts)
        self.assertIn("Birth date: 1953-02-26", summary)
        self.assertIn("Source context:", summary)
        self.assertNotIn("Скопје, 24.02.2026", summary)

    @patch("server.subprocess.run")
    def test_pdf_split_page_files_are_created_for_each_group(self, run):
        with tempfile.TemporaryDirectory() as temp_name:
            output_dir = Path(temp_name)
            source = output_dir / "packet.pdf"
            source.write_bytes(b"packet")

            def fake_run(command, **_kwargs):
                if command[0] == "pdfseparate":
                    pattern = Path(command[2])
                    for page in range(1, 5):
                        pattern.with_name(f"page-{page}.pdf").write_bytes(f"page-{page}".encode())
                elif command[0] == "pdfunite":
                    target = Path(command[-1])
                    target.write_bytes(b"".join(Path(item).read_bytes() for item in command[1:-1]))
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            run.side_effect = fake_run
            outputs = server.split_pdf_pages(source, [[1, 2], [3], [4]], output_dir)
            self.assertEqual([item.read_bytes() for item in outputs], [b"page-1page-2", b"page-3", b"page-4"])
            self.assertEqual(run.call_count, 4)

    @unittest.skipUnless(os.environ.get("ARCHIVEOS_RUN_OLLAMA_TESTS") == "1", "Set ARCHIVEOS_RUN_OLLAMA_TESTS=1 to run live Ollama integration tests")
    def test_live_ollama_returns_structured_json(self):
        status = server.local_ml_status()
        if not status.get("available"):
            self.skipTest(f"Ollama model unavailable: {status.get('status')}")
        result = server.run_local_ml_json("Return JSON with one key named status and value ready.")
        self.assertIsInstance(result, dict)
        self.assertEqual(result.get("status"), "ready")

    def test_passport_expiry_is_extracted_from_mrz_and_split_label(self):
        fields, _details, classification = server.extract_structured_fields(
            """
            Passport
            10. Date of expiry / Date d'expiration
            13.11.2032
            P<MKDKONEVSKI<<DEJAN<<<<<<<<<<<<<<<<
            M0249560<8MKD8508155M32111311508985450134<94
            """,
            "dejan-passport.png",
        )
        self.assertEqual(classification["document_type"], "passport")
        self.assertEqual(fields["expiration_date"], "2032-11-13")

    def test_identity_card_number_is_extracted_from_id_mrz(self):
        fields, _details, classification = server.extract_structured_fields(
            """
            ЛИЧНА КАРТА IDENTITY CARD
            БРОЈ НА ЛИЧНА КАРТА/ID CARD NUMBER
            M0349239
            IDMKDM0349239<21508985450134<<
            8508155M3208265MKD<<<<<<<<<<</
            KONEVSKI<<DEJAN<<<<<<<<<<<<<<<
            """,
            "dejan-id-card.pdf",
        )
        self.assertEqual(classification["document_type"], "identity_card")
        self.assertEqual(fields["document_number"], "M0349239")

    def test_greek_historical_legal_document_is_classified_without_upload_date(self):
        fields, details, classification = server.extract_structured_fields(
            "ΕΚΘΕΣΙΣ ΑΝΑΓΚΑΣΤΙΚΗΣ ΚΑΤΑΣΧΕΣΕΩΣ ΤΗΣ ΚΙΝΗΤΗΣ ΠΕΡΙΟΥΣΙΑΣ ΤΟΥ ΟΦΕΙΛΕΤΟΥ ΤΟΥ ΔΗΜΟΣΙΟΥ",
            "old-greek-certificate.jpg",
        )
        self.assertEqual(classification["document_type"], "legal_filing")
        self.assertEqual(classification["category"], "legal")
        self.assertTrue(any(item["key"] == "document_type" for item in details))
        self.assertNotIn("issue_date", fields)

    @patch("server.local_ml_settings")
    @patch("server.run_local_ml_json")
    def test_local_ml_enriches_contextual_document_fields(self, run_model, settings):
        settings.return_value = {
            "provider": "ollama",
            "model": "test-model",
            "endpoint": "http://127.0.0.1:11434/api/generate",
        }
        run_model.return_value = {
            "document_type": "birth_certificate",
            "category": "civil",
            "birth_date": "26.02.1953",
            "issue_date": "2026-07-21",
            "events": [{"type": "birth", "date": "26.02.1953", "title": "Birth", "person_name": "Blagoja Konevski"}],
        }
        result = server.suggest_from_text(
            "Birth certificate for Blagoja Konevski. Date of birth 26.02.1953.",
            "blagoja-birth.pdf",
            [],
        )
        self.assertEqual(result["ml_status"], "applied")
        self.assertEqual(result["structured_fields"]["birth_date"], "1953-02-26")
        self.assertEqual(result["structured_fields"]["ml_events"][0]["date"], "1953-02-26")

    @patch("server.local_ml_settings")
    @patch("server.run_local_ml_json")
    def test_local_ml_does_not_store_dates_missing_from_source(self, run_model, settings):
        settings.return_value = {
            "provider": "ollama",
            "model": "test-model",
            "endpoint": "http://127.0.0.1:11434/api/generate",
        }
        run_model.return_value = {
            "document_type": "birth_certificate",
            "issue_date": "2026-07-29",
            "events": [
                {
                    "type": "issued",
                    "date": "2026-07-29",
                    "title": "Certificate issued",
                    "person_name": "Blagoja Konevski",
                }
            ],
        }
        result = server.suggest_from_text(
            "Birth certificate for Blagoja Konevski. Date of birth 26.02.1953.",
            "blagoja-birth.pdf",
            [],
        )
        self.assertEqual(result["suggested_issue_date"], "")
        self.assertNotIn("ml_events", result["structured_fields"])

    def test_navigation_and_greek_theme_contracts(self):
        root = Path(server.__file__).resolve().parent
        html = (root / "index.html").read_text("utf-8")
        app = (root / "app.js").read_text("utf-8")
        nav = html.split('<nav class="nav"', 1)[1].split("</nav>", 1)[0]
        self.assertEqual(nav.count('data-view="'), 9)
        for removed in ("graph", "principles", "inbox", "stories", "risks"):
            self.assertNotIn(f'data-view="{removed}"', nav)
        self.assertIn('<option value="el">🇬🇷 Ελληνικά</option>', html)
        self.assertIn("I18N_DICTIONARY.el", app)

    def test_document_viewer_exposes_editable_critical_dates(self):
        root = Path(server.__file__).resolve().parent
        app = (root / "app.js").read_text("utf-8")
        self.assertIn("function editableDocumentDateFields(doc)", app)
        self.assertIn('id="viewerDateCorrectionForm"', app)
        self.assertIn('id="saveViewerDatesBtn"', app)
        self.assertIn('"date_of_death"', app)
        self.assertIn('"birth_date"', app)

    def test_document_library_exposes_inline_issue_date_editing(self):
        root = Path(server.__file__).resolve().parent
        html = (root / "index.html").read_text("utf-8")
        app = (root / "app.js").read_text("utf-8")
        self.assertIn("<th>People</th>", html)
        self.assertIn("doc-issue-date-inline-input", app)
        self.assertIn('form.append("issue_date", newDate)', app)
        self.assertIn("assign-doc-person-act", app)

    def test_family_vault_exposes_citizenship_dossier(self):
        root = Path(server.__file__).resolve().parent
        app = (root / "app.js").read_text("utf-8")
        styles = (root / "styles.css").read_text("utf-8")
        self.assertIn("CITIZENSHIP_DOCUMENT_TYPES", app)
        self.assertIn('"citizenship_record"', app)
        self.assertIn('"passport"', app)
        self.assertIn('"identity_card"', app)
        self.assertIn('"birth_certificate"', app)
        self.assertIn("function openCitizenshipDossier(memberId)", app)
        self.assertIn("View citizenship", app)
        self.assertIn("citizenship-record-grid", styles)
        self.assertIn("member-context-actions", styles)

    def test_bills_dashboard_is_unit_first_and_ledger_is_gated(self):
        root = Path(server.__file__).resolve().parent
        html = (root / "index.html").read_text("utf-8")
        app = (root / "app.js").read_text("utf-8")
        self.assertIn('id="dashboardUnitAnalytics"', html)
        self.assertNotIn('id="dashFinanceTrendChart"', html)
        self.assertIn('id="brBillHomes"', html)
        self.assertIn('id="brSelectedHomeDetail"', html)
        self.assertIn('id="brShowLedgerBtn"', html)
        self.assertIn("function renderProviderHistory(", app)
        self.assertIn("function billMonthlyTotals(", app)
        self.assertIn("function renderBillSparkline(", app)
        self.assertIn("function billUtilityCategory(bill)", app)
        self.assertIn("function billMonthlyMeasurements(", app)
        self.assertIn("bill-category-tabs", app)
        self.assertIn("bill-category-home-grid", app)
        self.assertIn("Cost history", app)
        self.assertIn("Usage history", app)
        self.assertIn("Compare one category across every home", html)
        self.assertNotIn("bill-apartment-comparison", app)
        self.assertIn("bill-month-matrix", app)
        self.assertIn("bill-utility-comparison", app)
        self.assertIn("function renderDashboardUnitAnalytics()", app)
        self.assertIn("state.billsLedgerExpanded = false", app)
        self.assertIn("window.setTheme = applyTheme", app)
        self.assertIn("timelineMemberList", html)
        self.assertIn("getMemberDocs", app)
        self.assertIn("documentTimelineEvents", app)
        self.assertIn("batch-title-input", app)
        self.assertIn("bills-command-bar", html)
        self.assertIn("bills-redesign", html)
        self.assertIn("brBillUploadForm", html)
        self.assertIn("renderBillsRedesign", app)
        self.assertIn("loadMoreDocuments", app)
        self.assertIn("saveViewerAssignmentsBtn", app)
        self.assertIn("timeline_person_born", app)
        self.assertIn("ml_events", app)
        self.assertIn("settingsMlProvider", html)
        self.assertIn("local_ml_status", (root / "server.py").read_text("utf-8"))
        self.assertIn("dataQualityCenter", html)
        self.assertIn("critical-review-box", html)
        self.assertIn("/api/data-quality", app)
        self.assertIn("Source evidence", app)

    def test_dashboard_home_insights_and_handover_preview_are_present(self):
        root = Path(server.__file__).resolve().parent
        html = (root / "index.html").read_text("utf-8")
        app = (root / "app.js").read_text("utf-8")
        styles = (root / "styles.css").read_text("utf-8")
        self.assertIn("Your family archive, under control.", html)
        self.assertIn("dashboard-v4-grid", html)
        self.assertIn("dashboard-v4-priority", html)
        self.assertIn("dashboard-v4-capture", html)
        self.assertIn("dashboard-v4-homes", html)
        self.assertIn("dashboard-v4-family", html)
        self.assertIn("Household costs by home", html)
        self.assertIn("01 · Priority inbox", html)
        self.assertIn("05 · Recent records", html)
        self.assertIn('id="dashboardArchiveIntelligence"', html)
        self.assertIn('id="dashboardRecentRecords"', html)
        self.assertIn('id="dashboardUploadBatchBtn"', html)
        self.assertIn('id="dashboardEmergencyBtn"', html)
        self.assertNotIn("dashboard-workflow-grid", html)
        self.assertNotIn('id="dashboardHouseholdPulse"', html)
        self.assertNotIn('id="activityList"', html)
        self.assertIn("dashboard-v4-footer", html)
        self.assertIn("function renderDashboardArchiveIntelligence()", app)
        self.assertIn("function renderDashboardRecentRecords()", app)
        self.assertIn("Six-month cost history", app)
        self.assertIn("Latest bills by category", app)
        self.assertIn("dashboard-home-insight-card", app)
        self.assertIn("dashboard-home-month-strip", app)
        self.assertIn("dashboard-home-utility-list", app)
        self.assertIn("formatDashboardCompactAmount", app)
        self.assertIn("billUtilityCategory(bill)", app)
        self.assertIn('id="emergencyPackagePreview"', html)
        self.assertIn('id="emergencyGenerateButton"', html)
        self.assertIn("Package preview", app)
        self.assertIn("selectedRecordCount", app)
        self.assertIn(".emergency-package-preview", styles)
        self.assertIn(".dashboard-v4-hero", styles)
        self.assertIn(".dashboard-v4-kpis", styles)
        self.assertIn(".dashboard-v4-readiness-ring", styles)
        self.assertIn(".dashboard-v4-recent-item", styles)
        self.assertIn("grid-template-columns: repeat(2, minmax(0, 1fr));", styles)
        self.assertIn('id="globalSearchResults"', html)
        self.assertIn("global-search-results", styles)
        self.assertIn("const searchRecords = (query)", app)
        self.assertNotIn('if (getFilteredDocuments().length) {\n      setView("documents");', app)

    def test_database_snapshot_is_valid_sqlite(self):
        original_data_dir = server.DATA_DIR
        original_db_path = server.DB_PATH
        original_backup_dir = server.BACKUP_DIR
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            try:
                server.DATA_DIR = root
                server.DB_PATH = root / "archiveos.sqlite3"
                server.BACKUP_DIR = root / "backups"
                server.init_db()
                snapshot = server.create_database_snapshot()
                self.assertTrue(snapshot.exists())
                self.assertGreater(snapshot.stat().st_size, 0)
            finally:
                server.DATA_DIR = original_data_dir
                server.DB_PATH = original_db_path
                server.BACKUP_DIR = original_backup_dir


if __name__ == "__main__":
    unittest.main()
