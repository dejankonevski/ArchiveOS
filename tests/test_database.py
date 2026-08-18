import json
import tempfile
import unittest
from pathlib import Path

import server


class FormItem:
    def __init__(self, name: str, value: str):
        self.name = name
        self.value = value
        self.filename = None


class FakeForm:
    def __init__(self, values: dict[str, str]):
        self.list = [FormItem(name, value) for name, value in values.items()]
        self.values = values

    def getfirst(self, key: str, default: str = "") -> str:
        return self.values.get(key, default)


class DocumentDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.original_paths = (server.DATA_DIR, server.DB_PATH, server.UPLOAD_DIR, server.PHOTO_DIR)
        server.DATA_DIR = root
        server.DB_PATH = root / "archiveos.sqlite3"
        server.UPLOAD_DIR = root / "uploads"
        server.PHOTO_DIR = root / "photos"
        server.init_db()

    def tearDown(self):
        server.DATA_DIR, server.DB_PATH, server.UPLOAD_DIR, server.PHOTO_DIR = self.original_paths
        self.temp_dir.cleanup()

    def test_document_update_preserves_structured_fields_and_clears_optional_values(self):
        structured = {f"field_{index}": f"value_{index}" for index in range(26)}
        structured.update(
            {
                "document_type": "birth_certificate",
                "category": "civil",
                "issue_date": "2026-07-21",
                "document_number": "6600",
            }
        )
        conn = server.connect()
        conn.execute(
            """
            INSERT INTO documents (
                id, workspace_id, title, category, document_type, issue_date,
                expiration_date, document_number, notes, extracted_json,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "test-document",
                server.SYSTEM_WORKSPACE,
                "Birth certificate - Test Person",
                "civil",
                "birth_certificate",
                "2026-07-21",
                "2030-01-01",
                "6600",
                "Old note",
                json.dumps(structured),
                server.now_iso(),
                server.now_iso(),
            ),
        )
        conn.commit()
        conn.close()

        form = FakeForm(
            {
                "title": "Birth certificate - Test Person",
                "category": "civil",
                "document_type": "birth_certificate",
                "issue_date": "",
                "expiration_date": "",
                "document_number": "",
                "notes": "",
                "extracted_json": json.dumps(structured),
            }
        )
        updated = server.update_document_from_form("test-document", form)

        self.assertEqual(len(updated["extracted_json"]), 30)
        self.assertEqual(updated["extracted_json"]["document_type"], "birth_certificate")
        self.assertEqual(updated["extracted_json"]["document_number"], "6600")
        self.assertEqual(updated["issue_date"], "")
        self.assertEqual(updated["expiration_date"], "")
        self.assertEqual(updated["document_number"], "")
        self.assertEqual(updated["notes"], "")

    def test_document_update_saves_manual_event_date_corrections(self):
        conn = server.connect()
        conn.execute(
            """
            INSERT INTO documents (
                id, workspace_id, title, category, document_type, issue_date,
                expiration_date, document_number, notes, extracted_json,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "death-document",
                server.SYSTEM_WORKSPACE,
                "Death certificate - Gjorgji Nikolovski",
                "civil",
                "death_certificate",
                "2026-07-21",
                None,
                "",
                "",
                json.dumps({
                    "first_name": "ЃОРЃИ",
                    "last_name": "НИКОЛОВСКИ",
                    "birth_date": "1898-01-01",
                    "date_of_death": "1988-09-17",
                }),
                server.now_iso(),
                server.now_iso(),
            ),
        )
        conn.commit()
        conn.close()

        corrected = server.update_document_from_form(
            "death-document",
            FakeForm({
                "issue_date": "2026-07-22",
                "expiration_date": "",
                "extracted_json": json.dumps({
                    "first_name": "ЃОРЃИ",
                    "last_name": "НИКОЛОВСКИ",
                    "birth_date": "1898-02-03",
                    "date_of_death": "1988-09-17",
                    "issue_date": "2026-07-22",
                }),
            }),
        )

        self.assertEqual(corrected["issue_date"], "2026-07-22")
        self.assertEqual(corrected["extracted_json"]["birth_date"], "1898-02-03")
        self.assertEqual(corrected["extracted_json"]["date_of_death"], "1988-09-17")

    def test_family_apartment_category_and_bill_flow(self):
        member = server.add_family_member(
            FakeForm(
                {
                    "full_name": "Test Person",
                    "relation": "Parent",
                    "birth_date": "1970-01-02",
                    "notes": "Test record",
                }
            )
        )
        apartment = server.add_apartment(
            FakeForm({"name": "Main home", "address": "Test Street 1", "notes": "Meter A1"})
        )
        category = server.add_category(FakeForm({"name": "Electricity", "color": "#3366cc"}))
        bill = server.add_bill(
            FakeForm(
                {
                    "apartment_id": apartment["id"],
                    "category_id": category["id"],
                    "bill_month": "2026-07",
                    "due_date": "2026-07-31",
                    "amount": "123.45",
                    "status": "open",
                    "comment": "Monthly meter reading",
                }
            )
        )
        payload = server.bootstrap_payload()

        self.assertEqual(member["full_name"], "Test Person")
        self.assertEqual(bill["amount_cents"], 12345)
        self.assertEqual(bill["apartment_name"], "Main home")
        self.assertEqual(bill["category_name"], "Electricity")
        self.assertEqual(payload["stats"]["family_members"], 1)
        self.assertEqual(len(payload["apartments"]), 1)
        self.assertEqual(len(payload["bill_categories"]), 1)
        self.assertEqual(len(payload["bills"]), 1)

    def test_uploaded_bill_document_is_promoted_to_bills_ledger(self):
        apartment = server.add_apartment(
            FakeForm({"name": "Majakovski 44/13", "address": "Majakovski 44/13"})
        )
        conn = server.connect()
        conn.execute(
            """
            INSERT INTO documents (
                id, workspace_id, title, category, document_type, issue_date,
                expiration_date, document_number, notes, extracted_json,
                original_name, stored_name, stored_path, mime_type, file_size,
                ocr_text, ocr_mode, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "uploaded-bill",
                server.SYSTEM_WORKSPACE,
                "EVN February bill",
                "utility",
                "utility_bill",
                "2026-02-24",
                "",
                "",
                "",
                "{}",
                "evn-february.pdf",
                "evn-february.pdf",
                "",
                "application/pdf",
                100,
                "EVN Фактура за електрична енергија Вкупно за плаќање: 3.450,00 ДЕН Рок на плаќање: 25.07.2026 Период: 07/2026",
                "tesseract",
                server.now_iso(),
                server.now_iso(),
            ),
        )
        conn.commit()
        conn.close()

        created = server.sync_bill_from_document("uploaded-bill")
        self.assertIsNotNone(created)
        rows = server.fetch_all("SELECT * FROM bills WHERE document_id = ?", ("uploaded-bill",))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["apartment_id"], apartment["id"])
        self.assertEqual(rows[0]["amount_cents"], 345000)

    def test_contract_is_removed_from_bills_and_user_feedback_is_stored(self):
        apartment = server.add_apartment(FakeForm({"name": "Main home"}))
        category = server.add_category(FakeForm({"name": "Electricity"}))
        conn = server.connect()
        conn.execute(
            """
            INSERT INTO documents (
                id, workspace_id, title, category, document_type, issue_date,
                expiration_date, document_number, notes, extracted_json,
                original_name, ocr_text, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "contract-document",
                server.SYSTEM_WORKSPACE,
                "Household service contract",
                "legal",
                "contract",
                "",
                "",
                "",
                "",
                "{}",
                "service-contract.pdf",
                "CONTRACT AGREEMENT between the parties. Monthly payment amount 3.450,00 MKD.",
                server.now_iso(),
                server.now_iso(),
            ),
        )
        conn.commit()
        conn.close()
        bill = server.add_bill(
            FakeForm(
                {
                    "apartment_id": apartment["id"],
                    "category_id": category["id"],
                    "bill_month": "2026-07",
                    "due_date": "2026-07-31",
                    "amount": "34.50",
                    "status": "open",
                    "document_id": "contract-document",
                }
            )
        )
        self.assertIsNotNone(bill)
        conn = server.connect()
        conn.execute("UPDATE bills SET document_id = ? WHERE id = ?", ("contract-document", bill["id"]))
        conn.commit()
        conn.close()

        self.assertIsNone(server.sync_bill_from_document("contract-document"))
        self.assertEqual(server.fetch_all("SELECT id FROM bills WHERE id = ?", (bill["id"],)), [])

        server.record_ml_feedback("contract-document", "bill_classification", {"is_bill": False, "document_type": "contract"})
        self.assertEqual(server.bill_learning_examples(1)[0]["is_bill"], False)

    def test_stale_utility_type_does_not_promote_lease_with_electricity_mentions(self):
        apartment = server.add_apartment(FakeForm({"name": "Koco Racin 32"}))
        category = server.add_category(FakeForm({"name": "EVN"}))
        conn = server.connect()
        conn.execute(
            """
            INSERT INTO documents (
                id, workspace_id, title, category, document_type, issue_date,
                expiration_date, document_number, notes, extracted_json,
                original_name, ocr_text, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "stale-lease-document",
                server.SYSTEM_WORKSPACE,
                "Utility bill - 2026-02-18",
                "general",
                "utility_bill",
                "",
                "",
                "",
                "",
                json.dumps({"document_type": "contract", "category": "legal"}),
                "contract-kisela-voda.pdf",
                "ДОГОВОР ЗА ЗАКУП. Закупецот плаќа депозит од 800 евра и ги подмирува трошоците за електрична енергија.",
                server.now_iso(),
                server.now_iso(),
            ),
        )
        conn.commit()
        conn.close()
        bill = server.add_bill(
            FakeForm(
                {
                    "apartment_id": apartment["id"],
                    "category_id": category["id"],
                    "bill_month": "2026-02",
                    "due_date": "2026-02-18",
                    "amount": "800.00",
                    "status": "open",
                    "document_id": "stale-lease-document",
                }
            )
        )
        conn = server.connect()
        conn.execute(
            "UPDATE bills SET document_id = ? WHERE id = ?",
            ("stale-lease-document", bill["id"]),
        )
        conn.commit()
        conn.close()

        self.assertEqual(server.sync_bill_documents(), 0)
        self.assertEqual(server.fetch_all("SELECT id FROM bills WHERE id = ?", (bill["id"],)), [])

    def test_delete_bill_returns_source_document_id(self):
        apartment = server.add_apartment(FakeForm({"name": "Main home"}))
        category = server.add_category(FakeForm({"name": "Water"}))
        bill = server.add_bill(
            FakeForm(
                {
                    "apartment_id": apartment["id"],
                    "category_id": category["id"],
                    "bill_month": "2026-07",
                    "due_date": "2026-07-31",
                    "amount": "12.00",
                    "status": "open",
                    "document_id": "source-document",
                }
            )
        )
        conn = server.connect()
        conn.execute("UPDATE bills SET document_id = ? WHERE id = ?", ("source-document", bill["id"]))
        conn.commit()
        conn.close()
        self.assertEqual(server.delete_bill(bill["id"]), "source-document")
        self.assertEqual(server.fetch_all("SELECT id FROM bills WHERE id = ?", (bill["id"],)), [])

    def test_bill_rejects_invalid_relationships_and_values(self):
        apartment = server.add_apartment(FakeForm({"name": "Main home"}))
        category = server.add_category(FakeForm({"name": "Water"}))

        invalid_forms = [
            FakeForm(
                {
                    "apartment_id": "missing",
                    "category_id": category["id"],
                    "bill_month": "2026-07",
                    "due_date": "2026-07-31",
                    "amount": "10",
                    "status": "open",
                }
            ),
            FakeForm(
                {
                    "apartment_id": apartment["id"],
                    "category_id": category["id"],
                    "bill_month": "July",
                    "due_date": "2026-07-31",
                    "amount": "10",
                    "status": "open",
                }
            ),
            FakeForm(
                {
                    "apartment_id": apartment["id"],
                    "category_id": category["id"],
                    "bill_month": "2026-07",
                    "due_date": "not-a-date",
                    "amount": "10",
                    "status": "open",
                }
            ),
            FakeForm(
                {
                    "apartment_id": apartment["id"],
                    "category_id": category["id"],
                    "bill_month": "2026-07",
                    "due_date": "2026-07-31",
                    "amount": "-1",
                    "status": "open",
                }
            ),
        ]
        for form in invalid_forms:
            with self.subTest(values=form.values):
                with self.assertRaises(ValueError):
                    server.add_bill(form)

    def test_home_assets_crud_flow(self):
        form = FakeForm(
            {
                "name": "Washing Machine",
                "category": "appliances",
                "serial_number": "SN-998877",
                "purchase_date": "2025-05-10",
                "warranty_expiry": "2027-05-10",
                "purchase_price": "499.99",
                "currency": "EUR",
                "location": "Laundry Room",
                "notes": "2 year extended warranty",
            }
        )
        asset = server.add_asset(form)
        self.assertEqual(asset["name"], "Washing Machine")
        self.assertEqual(asset["purchase_price"], 499.99)
        self.assertEqual(asset["warranty_expiry"], "2027-05-10")

        update_form = FakeForm({"purchase_price": "550.00", "notes": "Updated warranty"})
        updated = server.update_asset(asset["id"], update_form)
        self.assertEqual(updated["purchase_price"], 550.0)
        self.assertEqual(updated["notes"], "Updated warranty")

        payload = server.bootstrap_payload()
        self.assertEqual(len(payload["home_assets"]), 1)
        self.assertEqual(payload["home_assets"][0]["id"], asset["id"])

        server.delete_asset(asset["id"])
        payload_after = server.bootstrap_payload()
        self.assertEqual(len(payload_after["home_assets"]), 0)

    def test_ocr_key_value_and_utility_extraction(self):
        sample_ocr = """
        EVN Macedonia Bill
        Customer ID: CUST-40912
        Meter No: MTR-9821
        IBAN: MK072000000000001234
        Tax ID: 403099912345
        Subtotal: 120.00
        VAT: 21.60
        Due Date: 2026-08-15
        """
        structured, field_details, _ = server.extract_structured_fields(sample_ocr, "evn_bill.pdf")
        self.assertEqual(structured.get("issuer"), "EVN")
        self.assertEqual(structured.get("account_number"), "CUST-40912")
        self.assertEqual(structured.get("meter_number"), "MTR-9821")
        self.assertEqual(structured.get("due_date"), "2026-08-15")
        self.assertIn("MK072000000000001234", structured.get("iban", ""))

    def test_macedonian_ocr_extraction(self):
        sample_macedonian_ocr = """
        РЕПУБЛИКА СЕВЕРНА МАКЕДОНИЈА
        ИЗВОД ОД МАТИЧНА КНИГА НА РОДЕНИ
        Матичен број: 1504985450012
        Име: Дејан
        Презиме: Коневски
        Датум на раѓање: 15.04.1985
        Општина: Скопје
        ЕДБ: 4030999123456
        """
        structured, field_details, _ = server.extract_structured_fields(sample_macedonian_ocr, "izvod.pdf")
        self.assertEqual(structured.get("personal_number"), "1504985450012")
        self.assertIn("4030999123456", structured.get("tax_id", ""))

    def test_macedonian_death_certificate_extraction(self):
        sample_death_certificate = """
        Такса наплатана по Тар.бр
        од Законот
        за административі
        Д.Н.
        РЕПУБЛИКА СЕВЕРНА МАКЕДОНИ Дедокст
        ИЗВОД ОД МАТИЧНАТА КНИГА НА УМРЕНИТЕ
        ОПШТИНА
        CKONJE
        ГРАД
        CKONJE
        Во матичната книга на умрените што се води за местото
        30
        1959
        CKOJE
        Под
        тековен бро
        за година
        запишана е смртта на:
        Име
        Пол
        ДИМИТАР
        МАШКИ
        Презиме
        КОНЕВСКИ
        Ден, месец, година и
        час на смртта
        11 (Единаестти) ануари 1959
        22:00
        Место на смртта
        CKOJE
        Ден, месец, година на
        раганьето на умрениот
        15 (Петнаесетти) Август 1872
        Место на рабаето
        ВАМВАКОФИТО, СИНТИКИ СЕРЕС , ГРЦИЛА
        Матичен
        Државанство
        Последно живеалиште и
        адреса на станот
        CKOJE
        Брачна состорба
        ВДОВЕЦ
        Презиме пред
        склучуване на бракот
        КОНЕВСКИ
        Име и презиме на сопругот-та
        и презимето пред бракот
        МАРИА КОНЕВСКА
        Име и
        презиме на
        родителите
        на таткото
        ВЕЛКО КОНЕВСКИ
        на маката
        СТОЛНА КОНЕВСКА
        Забелешки:
        Бр.
        2504
        21 ули 2026
        ГОД.
        УПРАВА ЗА ВОДЕНЕ НА МАТИЧНИТЕ
        КНИГИ - СКОПЛЕ
        """
        structured, field_details, classification = server.extract_structured_fields(sample_death_certificate, "izvod_umreni.pdf")
        self.assertEqual(classification["document_type"], "death_certificate")
        self.assertEqual(structured.get("first_name"), "ДИМИТАР")
        self.assertEqual(structured.get("last_name"), "КОНЕВСКИ")
        self.assertEqual(structured.get("full_name"), "Димитар Коневски")
        self.assertEqual(structured.get("sex"), "МАШКИ")
        self.assertIn("1872", structured.get("birth_date", ""))
        self.assertIn("1959", structured.get("date_of_death", ""))
        self.assertEqual(structured.get("document_number"), "2504")

        title = server.content_based_title(sample_death_certificate, structured, classification)
        self.assertEqual(title, "Death certificate - Димитар Коневски")

    def test_marija_konevska_death_certificate_extraction(self):
        sample_marija = """
        ИЗВОД ОД МАТИЧНАТА КНИГА НА УМРЕНИТЕ
        ОПШТИНА
        CKONJE
        ГРАД
        Во матичната книга на умрените што се води за местото
        тековен бро 350 за година 1958 CKONJE
        запишана е смртта на:
        Име
        Пол
        ЖЕНСКИ
        Презиме
        КОНЕВСКА
        Ден, месец, година и час на смртта
        12 (Дванаестти) Март 1958 11:15
        Место на смртта
        Ден, месец, година на раганьето на умрениот
        1877
        Место на рагането
        ВАМВАКОФИТО,СИНТИКИ CEPEC , ГРЦИА
        Брачна состоба
        МАЖЕНА
        Презиме пред склучуванье на бракот
        КОМБУРОВ
        Име и презиме на сопругот-та и презимето пред бракот
        ДИМИТАР КОНЕВСКИ
        на таткото
        CTOJAH КОМБУРОВ
        на маката
        ВЕЛИКА КОМБУРОВА
        Бр.
        2502
        """
        structured, field_details, classification = server.extract_structured_fields(sample_marija, "Marija_Konevska_Umreni_Vamvakofyto.pdf")
        self.assertEqual(classification["document_type"], "death_certificate")
        self.assertEqual(structured.get("last_name"), "КОНЕВСКА")
        self.assertEqual(structured.get("sex"), "ЖЕНСКИ")
        self.assertEqual(structured.get("marital_status"), "МАЖЕНА")
        self.assertEqual(structured.get("maiden_name"), "КОМБУРОВ")
        self.assertIn("1958", structured.get("date_of_death", ""))
        self.assertEqual(structured.get("document_number"), "2502")
        self.assertEqual(structured.get("full_name"), "Marija Коневска")

    def test_family_member_delete_flow(self):
        form = FakeForm({"full_name": "Vasil Konevski", "relation": "Father"})
        member = server.add_family_member(form)
        self.assertEqual(member["full_name"], "Vasil Konevski")

        server.delete_family_member(member["id"])
        payload = server.bootstrap_payload()
        self.assertFalse(any(m["id"] == member["id"] for m in payload["family_members"]))


if __name__ == "__main__":
    unittest.main()
