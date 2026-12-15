from datetime import date
from types import SimpleNamespace

from django.test import SimpleTestCase

from core.management.commands.import_sales_ledger import excel_date, merge_existing, usage_period


class SalesImportTests(SimpleTestCase):
    def test_date_without_year_uses_ledger_year(self):
        self.assertEqual(excel_date("30", 2026), date(2026, 1, 30))
        self.assertEqual(excel_date("59", 2026), date(2026, 2, 28))
        self.assertEqual(excel_date("46318", 2026), date(2026, 10, 23))

    def test_cross_month_and_open_periods(self):
        self.assertEqual(usage_period("09.26~10.25", 2026, 10), (date(2026, 9, 26), date(2026, 10, 25)))
        self.assertEqual(usage_period("10.30~", 2026, 10), (date(2026, 10, 30), None))

    def test_blank_cells_keep_existing_values(self):
        saved = SimpleNamespace(start_date=date(2026, 10, 1), end_date=date(2026, 10, 31))
        values = {
            "category": "본사", "start_date": date(2026, 10, 2), "end_date": None,
            "billing_date": None, "invoice_date": None, "deposit_date": None,
            "invoice_issuer": "협력사", "supply_amount": 0, "installment": 1,
            "status": "", "note": "",
        }
        row = {"F": "10.02~", "issuer_marked": False}
        self.assertEqual(
            merge_existing(values, row, saved),
            {"category": "본사", "start_date": date(2026, 10, 2)},
        )
        # 수식 결과가 0원인 칸은 빈칸이 아니므로 반영한다.
        self.assertEqual(merge_existing(values, {**row, "J": "0"}, saved)["supply_amount"], 0)
