from copy import copy
import re

from datetime import date, datetime, timedelta
import uuid

import pymysql
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.http import FileResponse, JsonResponse
from django.utils import timezone

from .api import ApiError, endpoint, parse_json
from .models import SalesLedgerArchive, SalesLedgerRecord, SalesLedgerMonth, SalesPartnerName
from .pdam_sales import sales_query


def _parse_month(value):
    try:
        return datetime.strptime(value, "%Y-%m").date().replace(day=1)
    except (TypeError, ValueError) as exc:
        raise ApiError("month는 YYYY-MM 형식이어야 합니다.", fields={"month": "형식을 확인해 주세요."}) from exc


def _archive_name(archive):
    name = archive.file.name.rsplit("/", 1)[-1]
    default = f"매출관리대장_{archive.year}년_연간보관"
    if re.fullmatch(rf"{re.escape(default)}_[A-Za-z0-9]{{7}}\.xlsx", name):
        return f"{default}.xlsx"
    return name


@endpoint(["GET", "POST", "PATCH", "DELETE"])
def ledger_archives(request):
    if request.method == "GET":
        items = [
            {
                "year": archive.year,
                "name": _archive_name(archive),
                "updatedAt": archive.updated_at.isoformat(),
            }
            for archive in SalesLedgerArchive.objects.order_by("-year")
        ]
        return JsonResponse({"items": items})
    if request.method in {"PATCH", "DELETE"}:
        try:
            year = int(request.GET.get("year", ""))
            archive = SalesLedgerArchive.objects.get(year=year)
        except (TypeError, ValueError, SalesLedgerArchive.DoesNotExist) as exc:
            raise ApiError("해당 연도 보관 파일이 없습니다.", status=404, code="not_found") from exc
        if request.method == "DELETE":
            archive.file.delete(save=False)
            archive.delete()
            return JsonResponse({"deleted": year})
        data = parse_json(request)
        name = str(data.get("name", "")).strip()
        if not name:
            raise ApiError("파일 이름을 입력해 주세요.")
        if not name.lower().endswith(".xlsx"):
            name += ".xlsx"
        old_name = archive.file.name
        new_name = f"sales-ledger-archives/{name}"
        if old_name != new_name:
            if archive.file.storage.exists(new_name):
                raise ApiError("이미 사용 중인 파일 이름입니다.")
            with archive.file.open("rb") as source:
                saved_name = archive.file.storage.save(new_name, source)
            archive.file.name = saved_name
            archive.save(update_fields=["file", "updated_at"])
            archive.file.storage.delete(old_name)
        else:
            archive.save(update_fields=["updated_at"])
        return JsonResponse({"year": year, "name": archive.file.name.rsplit("/", 1)[-1]})
    try:
        year = int(request.POST.get("year", ""))
    except (TypeError, ValueError) as exc:
        raise ApiError("year는 연도 숫자여야 합니다.", fields={"year": "형식을 확인해 주세요."}) from exc
    uploaded = request.FILES.get("file")
    if not uploaded:
        raise ApiError("엑셀 파일을 첨부해 주세요.", fields={"file": "필수 항목입니다."})
    archive, _ = SalesLedgerArchive.objects.get_or_create(year=year)
    old_name = archive.file.name
    target = f"sales-ledger-archives/매출관리대장_{year}년_연간보관.xlsx"
    storage = archive.file.storage
    if storage.exists(target):
        storage.delete(target)
    archive.file.name = storage.save(target, uploaded)
    archive.save(update_fields=["file", "updated_at"])
    if old_name and old_name != archive.file.name:
        storage.delete(old_name)
    return JsonResponse({"year": archive.year, "name": archive.file.name.rsplit("/", 1)[-1]})


@endpoint(["GET"])
def ledger_archive_download(request, year):
    try:
        archive = SalesLedgerArchive.objects.get(year=year)
    except SalesLedgerArchive.DoesNotExist as exc:
        raise ApiError("해당 연도 보관 파일이 없습니다.", status=404, code="not_found") from exc
    response = FileResponse(archive.file.open("rb"), as_attachment=True, filename=f"매출관리대장_{year}년_연간보관.xlsx")
    return response


def _month_end(month):
    return date(month.year + (month.month == 12), (month.month % 12) + 1, 1) - date.resolution


def _to_date(value):
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()


def _parse_query_date(value, field):
    try:
        return _to_date(value)
    except (TypeError, ValueError) as exc:
        raise ApiError("날짜는 YYYY-MM-DD 형식이어야 합니다.", fields={field: "형식을 확인해 주세요."}) from exc


def _pdam_rows():
    """Return rows directly from the configured PDAM DB, never through HTTP."""
    query = sales_query(settings.PDAM_SALES_QUERY)
    if not query or not settings.PDAM_DB_NAME:
        return []
    if not query.lstrip().lower().startswith("select"):
        raise ApiError("PDAM_SALES_QUERY는 SELECT 문만 허용합니다.", status=500)
    try:
        connection = pymysql.connect(
            host=settings.PDAM_DB_HOST,
            port=settings.PDAM_DB_PORT,
            user=settings.PDAM_DB_USER,
            password=settings.PDAM_DB_PASSWORD,
            database=settings.PDAM_DB_NAME,
            connect_timeout=10,
            read_timeout=90,
            charset="utf8mb4",
        )
        try:
            with connection.cursor() as cursor:
                cursor.execute(query)
                names = [column[0] for column in cursor.description]
                return [dict(zip(names, values)) for values in cursor.fetchall()]
        finally:
            connection.close()
    except pymysql.MySQLError as exc:
        raise ApiError(
            "PDAM DB에 연결하지 못했습니다. .env의 접속 정보를 확인해 주세요.",
            status=503,
            code="pdam_connection_failed",
        ) from exc


def sync_pdam_sales_records():
    """Bulk-upsert PDAM rows without blocking the web server per device."""
    sources = _pdam_rows()
    source_ids = [str(item.get("source_id") or "").strip() for item in sources]
    existing = SalesLedgerRecord.objects.in_bulk(
        [source_id for source_id in source_ids if source_id], field_name="source_id"
    )
    creates, updates = [], []
    for source in sources:
        source_id = str(source.get("source_id") or "").strip()
        project_name = str(source.get("project_name") or "").strip()
        start_date = _to_date(source.get("start_date"))
        if not source_id or not project_name or start_date is None:
            continue
        pdam_status = str(source.get("status") or "").strip()
        source_category = str(source.get("category") or "").strip()
        source_fields = {
            "project_name": project_name,
            "contractor": str(source.get("contractor") or "").strip(),
            "partner": str(source.get("partner") or "").strip(),
            "elevator": str(source.get("elevator") or "").strip(),
            "start_date": start_date,
            "record_date": _to_date(source.get("record_date")) or start_date,
            "end_date": _to_date(source.get("end_date")),
            "pdam_status": pdam_status,
            "source_category": source_category,
            "source_deleted": str(source.get("is_deleted", 0)).lower() in {"1", "true"},
        }
        record = existing.get(source_id)
        if record is None:
            creates.append(SalesLedgerRecord(
                source_id=source_id,
                category=source_category if source_category in {"본사", "가맹"} else "",
                status="종료" if pdam_status == "종료" else "신규",
                **source_fields,
            ))
            continue
        previous_pdam_status = record.pdam_status
        previous_status = record.status
        changed = any(getattr(record, field) != value for field, value in source_fields.items())
        for field, value in source_fields.items():
            setattr(record, field, value)
        if pdam_status == "종료":
            record.status = "종료"
        elif previous_pdam_status == "종료":
            record.status = "진행"
        # 종료된 행에 분류가 비어 있어도 기존 본사/가맹 분류를 유지한다.
        category = source_category if source_category in {"본사", "가맹"} else record.category
        changed = changed or record.category != category or record.status != previous_status
        record.category = category
        if changed:
            updates.append(record)
    synced_at = timezone.now()
    for record in updates:
        record.updated_at = synced_at
    with transaction.atomic():
        if creates:
            SalesLedgerRecord.objects.bulk_create(creates, batch_size=500)
        if updates:
            SalesLedgerRecord.objects.bulk_update(
                updates,
                ["project_name", "contractor", "partner", "elevator", "start_date", "record_date", "end_date", "pdam_status", "source_category", "source_deleted", "status", "category", "updated_at"],
                batch_size=500,
            )
        # A device can remain in TB_DEVICE after its reports are deleted or
        # before its first report is created.  Such a device is absent from
        # the report-backed source query and must stop appearing in ERP too.
        active_source_ids = set(source_ids)
        stale = [
            record for record in SalesLedgerRecord.objects.all()
            if record.source_id.isdigit() and record.source_id not in active_source_ids
        ]
        if stale:
            stale_at = timezone.now()
            for record in stale:
                record.source_deleted = True
                record.updated_at = stale_at
            SalesLedgerRecord.objects.bulk_update(stale, ["source_deleted", "updated_at"], batch_size=500)
        elif not creates and existing:
            # Keep the refresh timestamp without rewriting every unchanged row.
            SalesLedgerRecord.objects.filter(pk=next(iter(existing.values())).pk).update(updated_at=synced_at)


def sync_pdam_sales_records_if_stale():
    latest = SalesLedgerRecord.objects.order_by("-updated_at").values_list("updated_at", flat=True).first()
    if latest and timezone.now() - latest < timedelta(minutes=5):
        return
    sync_pdam_sales_records()


MONTH_FIELDS = (
    "start_date", "end_date", "billing_date", "invoice_date", "deposit_date",
    "invoice_issuer", "supply_amount", "adjustment_amount", "adjustment_reason",
    "installment", "status", "note",
)


# 매출관리대장 사용을 시작한 달. 이 달부터의 미청구 사용분만 다음 달로 넘긴다.
LEDGER_START = date(2026, 1, 1)


def _is_ended(source):
    return source.pdam_status == "종료" or source.status == "종료"


def _billing_history(source, month):
    """month 이전에 청구한 월별 내역. {월: (회차, 사용 종료일)}"""
    months = list(source.months.all())
    billed = {item.month: (item.installment, item.end_date) for item in months if item.month < month and item.billing_date}
    if source.billing_date and source.billing_date.replace(day=1) < month:
        legacy_month = source.billing_date.replace(day=1)
        if not any(item.month == legacy_month for item in months):
            billed[legacy_month] = (source.installment, None)
    return billed


def _unbilled_month(source, month):
    """month 이전 사용분 중 청구하지 않고 남은 첫 달. 없으면 None."""
    first = max(source.start_date, LEDGER_START).replace(day=1)
    billed = _billing_history(source, month)
    if billed:
        first = max(first, _month_end(max(billed)) + timedelta(days=1))
    if first >= month or (_is_ended(source) and source.end_date and source.end_date < first):
        return None
    return first


def _usage_start(source, month):
    months = {item.month: item for item in source.months.all()}
    billed = _billing_history(source, month)
    billed_end = billed[max(billed)][1] if billed else None
    pending = _unbilled_month(source, month)
    if pending:
        saved = months.get(pending)
        if saved and saved.start_date:
            return saved.start_date
    start = billed_end + timedelta(days=1) if billed_end else (pending or month)
    if start > _month_end(month):
        start = month
    return max(source.start_date, start)


def _monthly_record(source, month):
    if getattr(source, "ledger_month", None) == month:
        return source
    record = copy(source)
    record.ledger_month = month
    record.contract_start_date = source.start_date
    record.contract_end_date = source.end_date
    months = list(source.months.all())
    saved = next((item for item in months if item.month == month), None)
    history = [(item.month, item.installment, bool(item.billing_date)) for item in months if item.month < month]
    if source.billing_date and source.billing_date.replace(day=1) < month and not any(
        item.month == source.billing_date.replace(day=1) for item in months
    ):
        history.append((source.billing_date.replace(day=1), source.installment, True))
    # 직전 내역을 청구했으면 다음 회차, 청구하지 않았으면 같은 회차를 유지한다.
    next_installment = 1
    if history:
        _, last_installment, billed = max(history)
        next_installment = last_installment + 1 if billed else last_installment
    ended = _is_ended(source)
    # 청구한 사용분은 종료일 다음 날부터, 미청구 사용분은 원래 시작일부터 이어진다.
    record.start_date = _usage_start(source, month)
    record.end_date = min(source.end_date, _month_end(month)) if ended and source.end_date else _month_end(month)
    record.status = "종료" if ended and (not source.end_date or source.end_date <= _month_end(month)) else "진행" if source.start_date < month else "신규"
    if saved:
        for field in MONTH_FIELDS:
            if field not in {"start_date", "end_date", "status"}:
                setattr(record, field, getattr(saved, field))
        record.start_date = saved.start_date or record.start_date
        record.end_date = saved.end_date or record.end_date
        if ended and source.end_date:
            record.end_date = min(record.end_date, source.end_date)
        if saved.status == "종료" and record.status != "종료":
            record.status = "종료"
        if not saved.billing_date:
            record.installment = next_installment
    elif months or (source.billing_date and source.billing_date.replace(day=1) != month):
        record.billing_date = record.invoice_date = record.deposit_date = None
        record.supply_amount = record.adjustment_amount = 0
        record.adjustment_reason = ""
        record.installment = next_installment
    return record


def _name_key(value):
    return "".join(value.split())


def _legal_names():
    return {
        _name_key(source): legal
        for source, legal in SalesPartnerName.objects.values_list("source_name", "legal_name")
    }


def _legal_name(names, value):
    return names.get(_name_key(value), value)


def _data(record, month=None, names=None):
    names = _legal_names() if names is None else names
    if month is not None:
        record = _monthly_record(record, month)
    # 상호 대응표는 협력사에만 적용하고 시공사명은 그대로 둔다.
    partner = _legal_name(names, record.partner)
    issuer = record.invoice_issuer.strip() or "협력사"
    # 화면이 발행처를 협력사명과 비교하므로 협력사를 가리키면 함께 바꾼다.
    # 상호를 다시 고치기 전에 저장된 발행처 이름도 대응표를 따라 협력사로 본다.
    if _name_key(issuer) != _name_key(record.contractor) and (
        _name_key(issuer) == _name_key(record.partner)
        or _name_key(_legal_name(names, issuer)) == _name_key(partner)
    ):
        issuer = partner
    return {
        "id": str(record.pk), "projectName": record.project_name,
        "month": month.strftime("%Y-%m") if month else "",
        "contractStartDate": getattr(record, "contract_start_date", record.start_date).isoformat(),
        "contractEndDate": (getattr(record, "contract_end_date", record.end_date) or "").isoformat() if getattr(record, "contract_end_date", record.end_date) else "",
        "recordDate": (record.record_date or record.start_date).isoformat(),
        "contractor": record.contractor, "partner": partner,
        "elevator": record.elevator, "startDate": record.start_date.isoformat(),
        "endDate": record.end_date.isoformat() if record.end_date else "",
        "category": record.category, "billingDate": record.billing_date.isoformat() if record.billing_date else "",
        "invoiceDate": record.invoice_date.isoformat() if record.invoice_date else "",
        "depositDate": record.deposit_date.isoformat() if record.deposit_date else "",
        "supplyAmount": record.supply_amount, "installment": record.installment,
        "adjustmentAmount": record.adjustment_amount,
        "adjustmentReason": record.adjustment_reason,
        "status": record.status, "note": record.note,
        "invoiceIssuer": issuer,
    }


def _records_for_month(month, query="", status=""):
    # A month is visible only while the PDAM usage period overlaps that month.
    # Monthly rows preserve accounting fields for that period, but must not
    # resurrect a project after it ended (or before it started).
    # 사용이 끝났어도 청구하지 않은 현장은 다음 달로 넘긴다.
    carried = [
        item.pk for item in SalesLedgerRecord.objects.filter(
            source_deleted=False, end_date__gte=LEDGER_START, end_date__lt=month
        ).prefetch_related("months")
        if _unbilled_month(item, month)
    ]
    records = SalesLedgerRecord.objects.filter(
        source_deleted=False, start_date__lte=_month_end(month)
    ).filter(
        Q(end_date__isnull=True) | Q(end_date__gte=month) | Q(pk__in=carried)
    ).exclude(contractor__iregex=r"^\s*본사\s*test\s*$").distinct()
    if query:
        records = records.filter(Q(project_name__icontains=query) | Q(contractor__icontains=query) | Q(partner__icontains=query))
    if status:
        records = records.filter(status=status)
    return records.prefetch_related("months").order_by("project_name", "elevator", "id")


@endpoint(["GET", "POST"])
def ledger(request):
    if request.method == "POST":
        data = parse_json(request)
        project_name = str(data.get("projectName", "")).strip()
        if not project_name:
            raise ApiError("공사명이 필요합니다.", fields={"projectName": "필수 항목입니다."})
        try:
            start_date = _to_date(data.get("startDate"))
        except (TypeError, ValueError) as exc:
            raise ApiError("사용 시작일을 확인해 주세요.", fields={"startDate": "YYYY-MM-DD 형식이어야 합니다."}) from exc
        if start_date is None:
            raise ApiError("사용 시작일이 필요합니다.", fields={"startDate": "필수 항목입니다."})
        try:
            end_date = _to_date(data.get("endDate"))
        except (TypeError, ValueError) as exc:
            raise ApiError("사용 종료일을 확인해 주세요.", fields={"endDate": "YYYY-MM-DD 형식이어야 합니다."}) from exc
        if end_date and end_date < start_date:
            raise ApiError("사용 종료일은 시작일 이후여야 합니다.")
        try:
            billing_date = _to_date(data.get("billingDate")); invoice_date = _to_date(data.get("invoiceDate")); deposit_date = _to_date(data.get("depositDate"))
            supply_amount = int(data.get("supplyAmount", 0) or 0)
        except (TypeError, ValueError) as exc:
            raise ApiError("날짜와 공급가 형식을 확인해 주세요.") from exc
        if supply_amount < 0:
            raise ApiError("공급가는 0 이상이어야 합니다.")
        record = SalesLedgerRecord.objects.create(
            source_id=f"manual-{uuid.uuid4().hex}", project_name=project_name,
            contractor=str(data.get("contractor", "")).strip(), partner=str(data.get("partner", "")).strip(),
            elevator=str(data.get("elevator", "")).strip(), start_date=start_date, end_date=end_date,
            record_date=start_date, category=str(data.get("category", "")).strip(),
            billing_date=billing_date, invoice_date=invoice_date, deposit_date=deposit_date, supply_amount=supply_amount,
            note=str(data.get("note", "")).strip()[:500], status=str(data.get("status", "신규")),
        )
        return JsonResponse(_data(record, None), status=201)
    month = _parse_month(request.GET.get("month"))
    records = list(_records_for_month(month))
    records = [_monthly_record(item, month) for item in records]
    names = _legal_names()
    query = request.GET.get("q", "").strip().casefold()
    if query:
        records = [item for item in records if any(
            query in value.casefold()
            for value in (
                item.project_name, item.contractor, item.partner, item.note,
                _legal_name(names, item.partner),
            )
        )]
    requested_status = request.GET.get("status", "").strip()
    if requested_status:
        records = [item for item in records if item.status == requested_status]
    records.sort(key=lambda item: (item.category == "가맹", item.project_name, item.elevator))
    billed = [item for item in records if item.billing_date]
    unpaid = [item for item in billed if not item.deposit_date]
    return JsonResponse({"items": [_data(item, month, names) for item in records], "summary": {
        "supplyAmount": sum(item.supply_amount for item in records), "billCount": len(billed),
        "unbilledCount": len(records) - len(billed),
        "unissuedInvoiceCount": sum(1 for item in billed if not item.invoice_date),
        "unpaidAmount": sum(item.supply_amount for item in unpaid),
    }})


@endpoint(["PATCH", "DELETE"])
def ledger_detail(request, record_id):
    try:
        record = SalesLedgerRecord.objects.get(pk=record_id)
    except SalesLedgerRecord.DoesNotExist as exc:
        raise ApiError("청구 항목을 찾을 수 없습니다.", status=404, code="not_found") from exc
    if request.method == "DELETE":
        if record.source_id.startswith("manual-"):
            record.delete()
        else:
            record.source_deleted = True
            record.save(update_fields=["source_deleted", "updated_at"])
        return JsonResponse({"deleted": str(record_id)})
    data = parse_json(request)
    month = _parse_month(data["month"]) if data.get("month") else None
    source_record = record
    if month:
        if record.start_date > _month_end(month) or (
            record.end_date and record.end_date < month and not _unbilled_month(record, month)
        ):
            raise ApiError("해당 월의 사용 항목이 아닙니다.")
        record = _monthly_record(record, month)
    category = str(data.get("category", record.category)).strip()
    if category not in {"", "본사", "가맹"}:
        raise ApiError("분류는 본사 또는 가맹만 선택할 수 있습니다.")
    try:
        installment = int(data.get("installment", record.installment) or 1)
    except (TypeError, ValueError) as exc:
        raise ApiError("회차를 숫자로 입력해 주세요.") from exc
    if installment < 1:
        raise ApiError("회차는 1회차부터 입력해 주세요.", fields={"installment": "1 이상이어야 합니다."})
    requested_status = str(data.get("status", record.status))
    if record.pdam_status == "종료" and (not month or not source_record.end_date or source_record.end_date <= _month_end(month)):
        status = "종료"
    elif requested_status in {"신규", "진행", "종료"}:
        status = requested_status
    else:
        status = "진행" if installment >= 2 else "신규"
    try:
        supply_amount = int(data.get("supplyAmount", record.supply_amount) or 0)
    except (TypeError, ValueError) as exc:
        raise ApiError("공급가를 숫자로 입력해 주세요.") from exc
    if supply_amount < 0:
        raise ApiError("공급가는 0 이상이어야 합니다.")
    try:
        adjustment_amount = int(data.get("adjustmentAmount", record.adjustment_amount) or 0)
    except (TypeError, ValueError) as exc:
        raise ApiError("조정액을 숫자로 입력해 주세요.") from exc
    if adjustment_amount < 0:
        raise ApiError("조정액은 0 이상이어야 합니다.")
    adjustment_reason = data.get("adjustmentReason", record.adjustment_reason)
    if not isinstance(adjustment_reason, str) or len(adjustment_reason.strip()) > 500:
        raise ApiError("조정사항은 500자 이내로 입력해 주세요.")
    invoice_issuer = data.get("invoiceIssuer", record.invoice_issuer)
    if not isinstance(invoice_issuer, str) or len(invoice_issuer.strip()) > 120:
        raise ApiError("계산서 발행처는 120자 이내로 입력해 주세요.", fields={"invoiceIssuer": "120자 이내 문자열이어야 합니다."})
    with transaction.atomic():
        record.invoice_issuer = invoice_issuer.strip() or "협력사"
        record.category = category
        record.billing_date = _to_date(data.get("billingDate", record.billing_date))
        record.invoice_date = _to_date(data.get("invoiceDate", record.invoice_date))
        record.deposit_date = _to_date(data.get("depositDate", record.deposit_date))
        record.supply_amount, record.installment, record.status = supply_amount, installment, status
        record.adjustment_amount = adjustment_amount
        record.adjustment_reason = adjustment_reason.strip()
        record.note = str(data.get("note", record.note)).strip()[:500]
        if month:
            for field, key in [("start_date", "startDate"), ("end_date", "endDate")]:
                value = _to_date(data.get(key)) if key in data else getattr(record, field)
                if value is None:
                    raise ApiError("사용일을 입력해 주세요.")
                setattr(record, field, value)
            if record.end_date < record.start_date:
                raise ApiError("사용 종료일은 시작일 이후여야 합니다.")
            SalesLedgerMonth.objects.update_or_create(
                record=source_record, month=month,
                defaults={field: getattr(record, field) for field in MONTH_FIELDS},
            )
            source_record.category = category
            source_record.save(update_fields=["category", "updated_at"])
        else:
            record.save()
    return JsonResponse(_data(record, month))


@endpoint(["POST"])
def partner_names(request):
    """화면에 보이는 협력사명을 앞으로 사용할 상호로 저장한다."""
    data = parse_json(request)
    values = {}
    for field in ("currentName", "legalName"):
        value = data.get(field)
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > 120:
            raise ApiError("상호는 1자 이상 120자 이내로 입력해 주세요.", fields={field: "1~120자 문자열이어야 합니다."})
        values[field] = value.strip()
    current_key, legal = _name_key(values["currentName"]), values["legalName"]
    names = _legal_names()
    partners = SalesLedgerRecord.objects.values_list("partner", flat=True).distinct()
    if not any(
        current_key in (_name_key(partner), _name_key(_legal_name(names, partner)))
        for partner in partners
    ):
        raise ApiError("등록된 협력사를 찾을 수 없습니다.", status=404, code="not_found")
    with transaction.atomic():
        has_current = False
        for row in SalesPartnerName.objects.all():
            is_current = _name_key(row.source_name) == current_key
            has_current = has_current or is_current
            if is_current or _name_key(row.legal_name) == current_key:
                row.legal_name = legal
                row.save(update_fields=["legal_name", "updated_at"])
        if not has_current:
            SalesPartnerName.objects.create(source_name=values["currentName"], legal_name=legal)
    return JsonResponse({"partner": legal})


@endpoint(["GET"])
def statements(request):
    start_date = _parse_query_date(request.GET.get("startDate"), "startDate")
    end_date = _parse_query_date(request.GET.get("endDate"), "endDate")
    if (start_date is None) != (end_date is None):
        raise ApiError("startDate와 endDate를 함께 입력해 주세요.", fields={"startDate": "두 날짜가 모두 필요합니다.", "endDate": "두 날짜가 모두 필요합니다."})
    if start_date and start_date > end_date:
        raise ApiError("종료일은 시작일보다 빠를 수 없습니다.", fields={"endDate": "날짜 범위를 확인해 주세요."})
    month = _parse_month(request.GET.get("month")) if request.GET.get("month") else (start_date.replace(day=1) if start_date else None)
    if month is None:
        raise ApiError("month 또는 startDate/endDate가 필요합니다.", fields={"month": "필수 항목입니다."})
    project_name = request.GET.get("projectName", "").strip()
    if not project_name:
        raise ApiError("공사명이 필요합니다.", fields={"projectName": "필수 항목입니다."})
    sync_pdam_sales_records_if_stale()
    if start_date:
        items = SalesLedgerRecord.objects.filter(
            source_deleted=False, project_name=project_name, start_date__lte=end_date,
        ).filter(Q(end_date__isnull=True) | Q(end_date__gte=start_date)).exclude(
            contractor__iregex=r"^\s*본사\s*test\s*$"
        ).prefetch_related("months").order_by("project_name", "elevator", "id")
    else:
        items = _records_for_month(month).filter(project_name=project_name)
    result = []
    names = _legal_names()
    for item in items:
        payload = _data(item, month, names)
        if start_date:
            payload["startDate"] = max(item.start_date, start_date).isoformat()
            payload["endDate"] = min(item.end_date or end_date, end_date).isoformat()
        result.append(payload)
    return JsonResponse({"projectName": project_name, "items": result})
