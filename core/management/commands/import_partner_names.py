"""상호 대조표 CSV를 매출관리 상호 대응표에 반영한다.

기본은 저장 없이 건수만 보여주며, --apply를 붙여야 저장한다.
"현재 DB 이름", "등록증 상호(제안)", "판정" 열을 읽고 기본으로 "확실"만 가져온다.
"""
import csv

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from core.models import SalesPartnerName


class Command(BaseCommand):
    help = "Import legal company names used by the sales ledger and statements."

    def add_arguments(self, parser):
        parser.add_argument("csv_path")
        parser.add_argument("--verdict", action="append", help="가져올 판정 값 (기본: 확실)")
        parser.add_argument("--apply", action="store_true")

    def handle(self, *args, **options):
        verdicts = set(options["verdict"] or ["확실"])
        names, conflicts = {}, set()
        with open(options["csv_path"], newline="", encoding="utf-8-sig") as source:
            reader = csv.DictReader(source)
            required = {"현재 DB 이름", "등록증 상호(제안)", "판정"}
            if not required <= set(reader.fieldnames or []):
                raise CommandError(f"CSV에 다음 열이 필요합니다: {', '.join(sorted(required))}")
            for row in reader:
                current = (row["현재 DB 이름"] or "").strip()
                legal = (row["등록증 상호(제안)"] or "").strip()
                if (row["판정"] or "").strip() not in verdicts or not current or not legal:
                    continue
                if names.setdefault(current, legal) != legal:
                    conflicts.add(current)
        for current in conflicts:
            del names[current]
            self.stdout.write(f"상호가 서로 달라 제외: {current}")
        if options["apply"]:
            with transaction.atomic():
                for current, legal in names.items():
                    SalesPartnerName.objects.update_or_create(
                        source_name=current, defaults={"legal_name": legal}
                    )
        action = "저장했습니다" if options["apply"] else "저장 예정입니다 (--apply로 저장)"
        self.stdout.write(self.style.SUCCESS(f"{len(names)}건을 {action}."))
