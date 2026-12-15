import tempfile
from datetime import date
from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from core.models import SalesLedgerRecord, SalesPartnerName, User


class SalesPartnerNameTests(TestCase):
    def setUp(self):
        user = User.objects.create_user(username="partner-name", password="test")
        self.client.force_login(user)
        self.record = SalesLedgerRecord.objects.create(
            source_id="name-test", project_name="상주 현장", contractor="테스트 건설",
            partner="삼창건설", start_date=date(2026, 6, 12), invoice_issuer="삼창건설",
        )

    def items(self, url):
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        return response.json()["items"]

    def test_ledger_and_statement_show_legal_names_without_changing_source(self):
        SalesPartnerName.objects.create(source_name="테스트건설", legal_name="테스트건설(주)")
        SalesPartnerName.objects.create(source_name="삼창건설", legal_name="주식회사 삼창건설")
        for url in [
            "/api/v1/sales/ledger?month=2026-09",
            "/api/v1/sales/ledger?month=2026-09&q=주식회사",
            "/api/v1/sales/statements?month=2026-09&projectName=상주 현장",
        ]:
            with self.subTest(url=url):
                item = self.items(url)[0]
                self.assertEqual(item["contractor"], "테스트건설(주)")
                self.assertEqual(item["partner"], "주식회사 삼창건설")
                self.assertEqual(item["invoiceIssuer"], "주식회사 삼창건설")
        self.record.refresh_from_db()
        self.assertEqual(self.record.partner, "삼창건설")

    def test_import_saves_only_certain_rows_when_applied(self):
        with tempfile.NamedTemporaryFile("w", suffix=".csv", encoding="utf-8-sig", delete=False) as source:
            source.write("구분,현재 DB 이름,등록증 상호(제안),건수,판정,근거 파일\n")
            source.write("협력사,삼창건설,주식회사 삼창건설,1,확실,a.jpg\n")
            source.write("협력사,다른건설,다른건설(주),1,확인 필요,b.jpg\n")
        call_command("import_partner_names", source.name, stdout=StringIO())
        self.assertEqual(SalesPartnerName.objects.count(), 0)
        call_command("import_partner_names", source.name, apply=True, stdout=StringIO())
        self.assertEqual(
            list(SalesPartnerName.objects.values_list("source_name", "legal_name")),
            [("삼창건설", "주식회사 삼창건설")],
        )
