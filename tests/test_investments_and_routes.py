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


class InvestmentsAndRoutesTests(unittest.TestCase):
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

    def test_add_stock_and_crypto_investments(self):
        stock_form = FakeForm(
            {
                "name": "Apple Inc.",
                "asset_type": "stock",
                "symbol": "AAPL",
                "unit_price": "220.50",
                "quantity": "10",
                "currency": "USD",
                "notes": "Purchased on IBKR",
            }
        )
        stock = server.add_investment(stock_form)
        self.assertEqual(stock["name"], "Apple Inc.")
        self.assertEqual(stock["asset_type"], "stock")
        self.assertEqual(stock["symbol"], "AAPL")
        self.assertEqual(stock["unit_price"], 220.50)
        self.assertEqual(stock["quantity"], 10.0)
        self.assertEqual(stock["total_worth"], 2205.0)

        crypto_form = FakeForm(
            {
                "name": "Bitcoin",
                "asset_type": "crypto",
                "symbol": "BTC",
                "unit_price": "64000.00",
                "quantity": "0.5",
                "currency": "EUR",
                "notes": "Cold wallet storage",
            }
        )
        crypto = server.add_investment(crypto_form)
        self.assertEqual(crypto["name"], "Bitcoin")
        self.assertEqual(crypto["asset_type"], "crypto")
        self.assertEqual(crypto["symbol"], "BTC")
        self.assertEqual(crypto["unit_price"], 64000.0)
        self.assertEqual(crypto["quantity"], 0.5)
        self.assertEqual(crypto["total_worth"], 32000.0)

    def test_update_and_delete_investment(self):
        form = FakeForm(
            {
                "name": "Ethereum",
                "asset_type": "crypto",
                "symbol": "ETH",
                "unit_price": "3200.00",
                "quantity": "2.0",
                "currency": "EUR",
            }
        )
        created = server.add_investment(form)

        update_form = FakeForm(
            {
                "name": "Ethereum Staked",
                "asset_type": "crypto",
                "symbol": "ETH",
                "unit_price": "3500.00",
                "quantity": "2.5",
                "currency": "EUR",
                "notes": "Lido staking",
            }
        )
        updated = server.update_investment(created["id"], update_form)
        self.assertEqual(updated["name"], "Ethereum Staked")
        self.assertEqual(updated["unit_price"], 3500.0)
        self.assertEqual(updated["quantity"], 2.5)
        self.assertEqual(updated["total_worth"], 8750.0)
        self.assertEqual(updated["notes"], "Lido staking")

        server.delete_investment(created["id"])
        rows = server.fetch_all("SELECT * FROM investments WHERE id = ?", (created["id"],))
        self.assertEqual(len(rows), 0)

    def test_category_and_apartment_deduplication(self):
        cat1 = server.add_category(FakeForm({"name": "EVN", "color": "#123456"}))
        cat2 = server.add_category(FakeForm({"name": "evn", "color": "#654321"}))
        self.assertEqual(cat1["id"], cat2["id"])
        self.assertEqual(cat2["color"], "#654321")

        apt1 = server.add_apartment(FakeForm({"name": "Majakovski 44", "address": "Street 1"}))
        apt2 = server.add_apartment(FakeForm({"name": "majakovski 44", "address": "Street 2"}))
        self.assertEqual(apt1["id"], apt2["id"])
        self.assertEqual(apt2["address"], "Street 2")

    def test_resolve_stored_file_fallback(self):
        file_name = "test_document.pdf"
        target_file = server.UPLOAD_DIR / file_name
        target_file.write_bytes(b"%PDF-1.4 Fake PDF Content")

        old_path = "/non/existent/old/path/test_document.pdf"
        resolved = server.resolve_stored_file(old_path, doc_id=None)
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved, target_file)

    def test_extract_bill_ocr_data(self):
        sample_text = """
        ЕВН МАКЕДОНИЈА АД СКОПЈЕ
        Фактура за електрична енергија
        Вкупно за плаќање: 3.450,00 ДЕН
        Рок на плаќање: 25.07.2026
        Период: 07/2026
        """
        extracted = server.extract_bill_ocr_data(sample_text, "evn_bill.pdf")
        self.assertEqual(extracted["category_name"], "EVN")
        self.assertEqual(extracted["amount_cents"], 345000)
        self.assertEqual(extracted["due_date"], "2026-07-25")
        self.assertEqual(extracted["bill_month"], "2026-07")


if __name__ == "__main__":
    unittest.main()
