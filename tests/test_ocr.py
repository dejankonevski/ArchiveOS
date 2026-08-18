import unittest
from unittest.mock import patch

import server


VASIL_CERTIFICATE_OCR = """РЕПУБЛИКА
СЕВЕРНА МАКЕДОНИЛА
ИЗВОД ОД МАТИЧНАТА КНИГА НА РОДЕНИ
ОПШТИНА
CKOJE
CKONJE
ГРАД
Во матичната книга на родените што се води за местото
тековен бро]
9132
за година
1977
запишано е рагането на:
Име
ВАСИЛ
Пол
Презиме
КОНЕВСКИ
МАШКИ
Ден, месец, година и час
на рагане
14 (Четиринаестти) Септември 1916
23:00
Место на рагане
ВАМВАКОФИТО,СИНТИКИ СЕРЕС , ГРЦИЛА
Државзанство
Македонско/граганин на Република Северна Македониа
Матичен бро
1409916450019
Податоци за родителите
Татко
Име
ДИМИТАР
MAPJA
Презиме (за маката и
моминско)
КОНЕВСКИ
КОНЕВСКА
РОД. КАЦУРОВА
Матичен бро
1813
1815
Живеалиште и адреса на
станот
CABEK.CEP
САВЕК,СЕР
Забелешки:
УМРЕЛ НА 2 НОЕМВРИ 1989 ГОДИНА.. МКУ СКОПЛЕ/ТЕКОВЕН БРОЛ 2674/1989 ГОДИНА
Бр.
21 ули 2026
6600
гОД.
УПРАВА ЗА ВОДЕНЬЕ НА МАТИЧНИТЕ
НИГИ - СКОЛЛЕ
2656178
(м.п)
JACP БИТИКИ
отпис на матичарот"""


class DateExtractionTests(unittest.TestCase):
    def test_iso_date(self):
        self.assertEqual(server.normalize_date("2026-07-21"), "2026-07-21")

    def test_numeric_date_formats(self):
        self.assertEqual(server.normalize_date("21.07.2026"), "2026-07-21")
        self.assertEqual(server.normalize_date("21/07/2026"), "2026-07-21")

    def test_macedonian_month(self):
        self.assertEqual(server.normalize_date("14 Септември 1916"), "1916-09-14")

    def test_parenthesized_written_day(self):
        value = "14 (Четиринаестти) Септември 1916"
        self.assertEqual(server.normalize_date(value), "1916-09-14")

    def test_degraded_july_ocr(self):
        self.assertEqual(server.normalize_date("21 ули 2026"), "2026-07-21")

    def test_invalid_date_is_rejected(self):
        self.assertIsNone(server.normalize_date("31 February 2026"))


class ClassificationTests(unittest.TestCase):
    def test_macedonian_birth_certificate(self):
        result = server.classify_document(VASIL_CERTIFICATE_OCR, "scan.pdf")
        self.assertEqual(result["document_type"], "birth_certificate")
        self.assertEqual(result["category"], "civil")
        self.assertGreaterEqual(result["confidence"], 0.9)

    def test_invoice(self):
        result = server.classify_document("INVOICE\nInvoice No INV-100", "scan.pdf")
        self.assertEqual((result["document_type"], result["category"]), ("invoice", "finance"))

    def test_utility_bill(self):
        result = server.classify_document("Electricity bill\nAmount due EUR 80.00", "scan.pdf")
        self.assertEqual((result["document_type"], result["category"]), ("utility_bill", "utility"))

    def test_contract(self):
        result = server.classify_document("CONTRACT between the parties", "scan.pdf")
        self.assertEqual((result["document_type"], result["category"]), ("contract", "legal"))

    def test_old_document_filename(self):
        result = server.classify_document("", "old_document_1974.pdf")
        self.assertEqual(result["category"], "old_documents")


class StructuredExtractionTests(unittest.TestCase):
    def setUp(self):
        self.ml_settings_patch = patch(
            "server.local_ml_settings",
            return_value={"provider": "disabled", "model": "", "endpoint": ""},
        )
        self.ml_settings_patch.start()
        self.suggestion = server.suggest_from_text(
            VASIL_CERTIFICATE_OCR,
            "Vasil_Konevski_Rodeni_Vamvakofyto.pdf",
            [],
        )
        self.fields = self.suggestion["structured_fields"]

    def tearDown(self):
        self.ml_settings_patch.stop()

    def test_vasil_core_identity_values(self):
        expected = {
            "first_name": "ВАСИЛ",
            "last_name": "КОНЕВСКИ",
            "full_name": "ВАСИЛ КОНЕВСКИ",
            "sex": "Male",
            "birth_date": "1916-09-14",
            "birth_time": "23:00",
            "personal_number": "1409916450019",
        }
        for key, value in expected.items():
            with self.subTest(key=key):
                self.assertEqual(self.fields[key], value)

    def test_vasil_title_comes_from_document_content(self):
        self.assertEqual(self.suggestion["suggested_title"], "Birth certificate - Васил Коневски")
        self.assertNotIn("Vamvakofyto", self.suggestion["suggested_title"])

    def test_vasil_birth_and_citizenship_values(self):
        self.assertEqual(self.fields["municipality"], "СКОПЈЕ")
        self.assertEqual(self.fields["city"], "СКОПЈЕ")
        self.assertIn("ВАМВАКОФИТО", self.fields["birth_place"])
        self.assertIn("ГРЦИЈА", self.fields["birth_place"])
        self.assertIn("МАКЕДОНИЈА", self.fields["citizenship"].upper())

    def test_vasil_parent_values(self):
        self.assertEqual(self.fields["father_first_name"], "ДИМИТАР")
        self.assertEqual(self.fields["father_last_name"], "КОНЕВСКИ")
        self.assertEqual(self.fields["mother_first_name"], "МАРИЈА")
        self.assertEqual(self.fields["mother_last_name"], "КОНЕВСКА")
        self.assertEqual(self.fields["mother_maiden_name"], "КАЦУРОВА")

    def test_vasil_registry_values(self):
        self.assertEqual(self.fields["registry_entry_number"], "9132")
        self.assertEqual(self.fields["registry_year"], "1977")
        self.assertEqual(self.fields["issue_date"], "2026-07-21")
        self.assertEqual(self.fields["document_number"], "6600")
        self.assertEqual(self.fields["security_serial"], "2656178")

    def test_vasil_authority_and_registrar(self):
        self.assertIn("УПРАВА ЗА ВОДЕЊЕ", self.fields["issuer"])
        self.assertIn("СКОПЈЕ", self.fields["issuer"])
        self.assertEqual(self.fields["registrar"], "ЈАСИР БИТИКИ")

    def test_birth_date_is_not_mistaken_for_issue_date(self):
        self.assertEqual(self.suggestion["suggested_issue_date"], "2026-07-21")
        self.assertNotEqual(self.suggestion["suggested_issue_date"], self.fields["birth_date"])

    def test_document_number_is_not_security_serial(self):
        self.assertEqual(self.suggestion["suggested_document_number"], "6600")
        self.assertNotEqual(self.fields["document_number"], self.fields["security_serial"])

    def test_label_word_is_not_a_document_number(self):
        text = "Birth certificate\nDate: 2024-05-18"
        suggestion = server.suggest_from_text(text, "scan.pdf", [])
        self.assertEqual(suggestion["suggested_document_number"], "")
        self.assertEqual(suggestion["suggested_issue_date"], "")

    def test_high_value_field_count(self):
        self.assertGreaterEqual(self.suggestion["detected_field_count"], 28)
        detail_keys = {detail["key"] for detail in self.suggestion["field_details"]}
        self.assertIn("birth_date", detail_keys)
        self.assertIn("mother_maiden_name", detail_keys)

    def test_invoice_fields(self):
        text = """INVOICE
Vendor: Home Energy Ltd
Invoice No: INV-2026-071
Invoice Date: 18/07/2026
Service Address: 10 Main Street
Total EUR 143.20"""
        suggestion = server.suggest_from_text(text, "energy_invoice.pdf", [])
        fields = suggestion["structured_fields"]
        self.assertEqual(suggestion["suggested_document_type"], "invoice")
        self.assertEqual(fields["invoice_number"], "INV-2026-071")
        self.assertEqual(fields["issue_date"], "2026-07-18")
        self.assertEqual(fields["amount"], "143.20")
        self.assertEqual(fields["currency"], "EUR")
        self.assertIn("INV-2026-071", suggestion["suggested_title"])

    def test_unread_document_does_not_use_filename_as_title(self):
        suggestion = server.suggest_from_text("", "private_filename_should_not_be_title.pdf", [])
        self.assertEqual(suggestion["suggested_title"], "Unread document")

    def test_identity_expiration_fields(self):
        text = """IDENTITY CARD
Full Name: Vasil Konevski
Document Number: MK123456
Date Issued: 01.02.2025
Valid Until: 01.02.2035"""
        suggestion = server.suggest_from_text(text, "id.pdf", [])
        fields = suggestion["structured_fields"]
        self.assertEqual(suggestion["suggested_document_type"], "identity_card")
        self.assertEqual(fields["document_number"], "MK123456")
        self.assertEqual(fields["issue_date"], "2025-02-01")
        self.assertEqual(fields["expiration_date"], "2035-02-01")

    def test_family_member_matching_uses_all_name_parts(self):
        family = [{"id": "member-1", "full_name": "Vasil Konevski"}]
        suggestion = server.suggest_from_text(
            "Certificate issued to Vasil\nKonevski",
            "scan.pdf",
            family,
        )
        self.assertEqual(suggestion["suggested_member_ids"], ["member-1"])


if __name__ == "__main__":
    unittest.main()
