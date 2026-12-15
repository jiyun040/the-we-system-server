"""매출관리대장 엑셀의 월별 시트를 월별 매출 내역으로 가져온다.

기본은 저장 없이 대조 결과만 보여주며, --apply를 붙여야 저장한다.
현장명과 호기 번호가 일치하는 행만 저장하고 나머지는 --report CSV에 남긴다.
이미 있는 월 내역은 엑셀 값이 우선하되, 엑셀이 빈칸인 항목은 기존 값을 유지한다.
"""
import csv
import posixpath
import re
import zipfile
from collections import Counter, defaultdict
from datetime import date, timedelta
from xml.etree import ElementTree

from django.core.management.base import BaseCommand
from django.db import transaction

from core.models import SalesLedgerMonth, SalesLedgerRecord
from core.views_sales import _month_end

NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
RELATION_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
ISSUER_FILL = "FF92D050"


def read_sheets(path, year, months):
    """{월: [행]}. 행은 열 문자를 키로 가지며 발행처 색상 칸은 issuer에 담는다."""
    with zipfile.ZipFile(path) as book:
        def xml(name):
            return ElementTree.fromstring(book.read(name))

        shared = [
            "".join(node.text or "" for node in item.iter(f"{{{NS['m']}}}t"))
            for item in xml("xl/sharedStrings.xml").findall("m:si", NS)
        ]
        styles = xml("xl/styles.xml")
        fills = []
        for fill in styles.find("m:fills", NS):
            color = fill.find("m:patternFill/m:fgColor", NS)
            fills.append(color.get("rgb") if color is not None else None)
        style_fills = [fills[int(item.get("fillId", 0))] for item in styles.find("m:cellXfs", NS)]
        targets = {item.get("Id"): item.get("Target") for item in xml("xl/_rels/workbook.xml.rels")}
        sheets = {
            item.get("name"): posixpath.normpath(posixpath.join("/xl", targets[item.get(RELATION_ID)])).lstrip("/")
            for item in xml("xl/workbook.xml").find("m:sheets", NS)
        }
        result = {}
        for month in months:
            name = f"{month}월"
            if name not in sheets:
                continue
            rows = []
            for row in xml(sheets[name]).find("m:sheetData", NS):
                number = int(row.get("r"))
                if number == 1:
                    continue
                values, green = {"row": number}, set()
                for cell in row:
                    column = re.match("[A-Z]+", cell.get("r")).group()
                    node = cell.find("m:v", NS)
                    value = node.text if node is not None else ""
                    if cell.get("t") == "s" and value:
                        value = shared[int(value)]
                    values[column] = (value or "").strip()
                    if style_fills[int(cell.get("s", 0))] == ISSUER_FILL:
                        green.add(column)
                if values.get("A") and values.get("B"):
                    values["issuer"] = "시공사" if "C" in green and "D" not in green else "협력사"
                    values["issuer_marked"] = bool(green & {"C", "D"})
                    rows.append(values)
            result[month] = rows
        return result


def normalize(value):
    return re.sub(r"[\W_]+", "", (value or "").replace("㈜", "주").lower())


def unit_number(value):
    numbers = re.findall(r"\d+", value or "")
    if not numbers:
        return normalize(value)
    return numbers[-1] if "호기" in value else numbers[0]


# 저장 항목별 엑셀 열. 이 칸이 비어 있으면 기존 값을 덮어쓰지 않는다.
SOURCE_COLUMNS = {
    "start_date": "F", "end_date": "F", "billing_date": "G", "invoice_date": "H",
    "deposit_date": "I", "supply_amount": "J", "installment": "K", "status": "L", "note": "M",
}


def merge_existing(values, row, saved):
    """기존 월 내역에 반영할 값. 빈칸에서 온 항목은 뺀다."""
    blank = {field for field, column in SOURCE_COLUMNS.items() if not row.get(column)}
    blank |= {field for field in ("start_date", "end_date", "billing_date", "invoice_date", "deposit_date")
              if values[field] is None}
    if not row.get("issuer_marked"):
        blank.add("invoice_issuer")
    result = {field: value for field, value in values.items() if field not in blank}
    start = result.get("start_date", saved.start_date)
    end = result.get("end_date", saved.end_date)
    if start and end and end < start:
        # 한쪽만 바꾸면 기간이 뒤집히므로 기존 사용 기간을 그대로 둔다.
        result.pop("start_date", None)
        result.pop("end_date", None)
    return result


def excel_date(value, year):
    if not re.fullmatch(r"\d+(\.\d+)?", value or ""):
        return None
    serial = int(float(value))
    if serial < 60:
        # 연도 없이 입력된 칸은 1900년 1~2월 값이라 월·일만 살리고 대장 연도를 붙인다.
        return (date(1899, 12, 31) + timedelta(days=serial)).replace(year=year)
    return date(1899, 12, 30) + timedelta(days=serial)


def usage_period(text, year, month):
    """'10.01~10.31', '10.30~', '11.01~11.03/11.30~' 형식. 해석하지 못하면 (None, None)."""
    def parse(token, base_year):
        found = re.fullmatch(r"\s*(\d{1,2})\.(\d{1,2})\s*", token)
        if not found:
            return None
        try:
            return date(base_year, int(found[1]), int(found[2]))
        except ValueError:
            return None

    segments = [part.split("~") for part in text.split("/") if part]
    if not segments or any(len(part) != 2 for part in segments):
        return None, None
    start = parse(segments[0][0], year)
    if not start:
        return None, None
    if start.month > month + 1:
        start = start.replace(year=year - 1)
    end = parse(segments[-1][1], start.year)
    if end and end < start:
        end = end.replace(year=end.year + 1)
    return start, end


class Command(BaseCommand):
    help = "매출관리대장 엑셀을 월별 매출 내역으로 가져옵니다. (--apply 없으면 저장하지 않음)"

    def add_arguments(self, parser):
        parser.add_argument("path")
        parser.add_argument("--year", type=int, required=True)
        parser.add_argument("--months", default="1-11", help="예: 1-11")
        parser.add_argument("--apply", action="store_true", help="실제로 저장합니다.")
        parser.add_argument("--report", help="저장하지 못한 행을 적을 CSV 경로")

    def handle(self, *args, **options):
        year = options["year"]
        first, _, last = options["months"].partition("-")
        sheets = read_sheets(options["path"], year, range(int(first), int(last or first) + 1))
        by_key, sites = defaultdict(list), set()
        for record in SalesLedgerRecord.objects.filter(source_deleted=False):
            if normalize(record.contractor) == "본사test":
                continue
            by_key[(normalize(record.project_name), unit_number(record.elevator))].append(record)
            sites.add(normalize(record.project_name))

        skipped, counts, planned = [], Counter(), {}
        for month_number, rows in sheets.items():
            month = date(year, month_number, 1)
            for row in rows:
                record, reason = self._match(row, month, by_key, sites)
                if record and (record.pk, month) in planned:
                    record, reason = None, "같은 달 같은 호기가 두 번 있음"
                if not record:
                    skipped.append((month_number, row, reason))
                    continue
                planned[(record.pk, month)] = (record, row, self._values(row, year, month_number, counts))
                if record.start_date > _month_end(month):
                    counts["저장해도 해당 월에 안 보임(PDAM 사용 시작이 더 늦음)"] += 1

        existing = {(item.record_id, item.month): item for item in SalesLedgerMonth.objects.all()}
        counts["일치(저장 대상)"] = len(planned)
        counts["그중 기존 월 내역 갱신"] = len(existing.keys() & planned.keys())
        counts["저장 제외"] = len(skipped)
        for label, value in counts.items():
            self.stdout.write(f"{label}: {value}")

        if options["report"]:
            with open(options["report"], "w", newline="", encoding="utf-8-sig") as file:
                writer = csv.writer(file)
                writer.writerow(["월", "엑셀 행", "공사명", "시공사", "협력사", "기기", "사용일", "공급가", "사유"])
                for month_number, row, reason in skipped:
                    writer.writerow([month_number, row["row"], *(row.get(key, "") for key in "BCDEFJ"), reason])

        if not options["apply"]:
            self.stdout.write("저장하지 않았습니다. 저장하려면 --apply를 붙여 주세요.")
            return
        with transaction.atomic():
            for key, (record, row, values) in planned.items():
                category = values.pop("category")
                saved = existing.get(key)
                if saved:
                    values = merge_existing(values, row, saved)
                SalesLedgerMonth.objects.update_or_create(record=record, month=key[1], defaults=values)
                if category and record.category != category:
                    record.category = category
                    record.save(update_fields=["category", "updated_at"])
        self.stdout.write(self.style.SUCCESS(f"{len(planned)}건 저장했습니다."))

    def _match(self, row, month, by_key, sites):
        site = normalize(row["B"])
        candidates = by_key.get((site, unit_number(row.get("E", ""))), [])
        if not candidates:
            return None, "호기 없음" if site in sites else "현장명 없음"
        if len(candidates) > 1:
            same = [item for item in candidates if normalize(item.partner) == normalize(row.get("D", ""))] or candidates
            candidates = [
                item for item in same
                if item.start_date <= _month_end(month) and (not item.end_date or item.end_date >= month)
            ] or same
            if len(candidates) > 1:
                return None, "DB에 같은 현장·호기가 여러 건"
        return candidates[0], ""

    def _values(self, row, year, month, counts):
        start, end = usage_period(row.get("F", ""), year, month)
        if row.get("F") and not start:
            counts["사용일 해석 못함(비워 둠)"] += 1
        amount = row.get("J", "")
        note = row.get("M", "")
        try:
            amount = max(0, int(float(amount) + 0.5)) if amount else 0
        except ValueError:
            note = f"{note} (공급가 칸: {amount})".strip()
            amount = 0
        if len(note) > 500:
            counts["비고 500자 초과(잘림)"] += 1
        installment = row.get("K", "")
        status = row.get("L", "")
        category = {"본사": "본사", "본부": "본사", "부경": "가맹"}.get(row.get("N", ""), "")
        return {
            "category": category,
            "start_date": start,
            "end_date": end,
            "billing_date": excel_date(row.get("G", ""), year),
            "invoice_date": excel_date(row.get("H", ""), year),
            "deposit_date": excel_date(row.get("I", ""), year),
            "invoice_issuer": row["issuer"],
            "supply_amount": amount,
            "installment": int(float(installment)) if re.fullmatch(r"\d+(\.0)?", installment) and float(installment) >= 1 else 1,
            "status": status if status in {"신규", "진행", "종료"} else "",
            "note": note[:500],
        }
