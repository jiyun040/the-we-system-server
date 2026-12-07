from calendar import monthrange

from django.http import JsonResponse

from .api import ApiError, endpoint, parse_json, require_fields
from .models import AttendanceArchive, AttendanceRecord, User

GROUPS = {"전체", "우리기술 본사", "현장직", "더우리기술"}


def validate_period(year, month, day=None):
    try:
        year, month = int(year), int(month)
        if year < 1 or not 1 <= month <= 12:
            raise ValueError
        if day is not None:
            day = int(day)
            if not 1 <= day <= monthrange(year, month)[1]:
                raise ValueError
    except (TypeError, ValueError):
        raise ApiError("연도, 월, 일자를 확인해 주세요.")
    return year, month, day


def record_data(record, include_employee=True):
    data = {"year": record.year, "month": record.month, "employeeId": record.employee.username, "day": record.day, "code": record.code}
    if include_employee:
        data.update({"employeeName": record.employee.display_name, "position": record.employee.position, "department": record.employee.department.name if record.employee.department else ""})
    return data


def can_manage(user):
    return bool(user.is_staff or user.is_superuser or user.username == "ceo")


@endpoint(["GET", "PUT", "DELETE"])
def monthly_attendance(request):
    if request.method == "GET":
        year, month, _ = validate_period(request.GET.get("year"), request.GET.get("month"))
        group = str(request.GET.get("group") or "전체").strip()
        if group not in GROUPS:
            raise ApiError("group 값을 확인해 주세요.")
        if not can_manage(request.api_user):
            rows = AttendanceRecord.objects.filter(employee=request.api_user, year=year, month=month)
        else:
            rows = AttendanceRecord.objects.filter(year=year, month=month).select_related("employee", "employee__department")
            if group != "전체":
                rows = rows.filter(employee__affiliation=group)
        return JsonResponse({"year": year, "month": month, "records": [record_data(row) for row in rows]})

    if not can_manage(request.api_user):
        raise ApiError("관리자 권한이 필요합니다.", status=403, code="permission_denied")
    data = parse_json(request)
    require_fields(data, ["year", "month", "employeeId"] + ([] if request.method == "DELETE" else ["day", "code"]))
    year, month, day = validate_period(data.get("year"), data.get("month"), data.get("day"))
    employee = User.objects.select_related("department").filter(username=str(data["employeeId"]), is_active=True).first()
    if employee is None:
        raise ApiError("직원을 찾을 수 없습니다.", status=404, code="not_found")
    if request.method == "DELETE":
        AttendanceRecord.objects.filter(year=year, month=month, employee=employee, day=day).delete()
        return JsonResponse({"success": True})
    code = str(data.get("code") or "").strip()
    if not code or len(code) > 50:
        raise ApiError("근태 코드를 확인해 주세요.")
    record, _ = AttendanceRecord.objects.update_or_create(year=year, month=month, employee=employee, day=day, defaults={"code": code})
    return JsonResponse({"success": True, "record": record_data(record, include_employee=False)})


def archive_data(archive, include_snapshot=False):
    data = {
        "id": archive.id,
        "year": archive.year,
        "group": archive.group,
        "createdBy": archive.created_by.display_name if archive.created_by else "",
        "createdAt": archive.created_at.isoformat(),
        "updatedAt": archive.updated_at.isoformat(),
    }
    if include_snapshot:
        data["snapshot"] = archive.snapshot
    return data


def validate_archive_snapshot(snapshot):
    if not isinstance(snapshot, dict):
        raise ApiError("보관할 기록부 데이터를 확인해 주세요.")
    employees = snapshot.get("employees")
    months = snapshot.get("months")
    if not isinstance(employees, list) or not isinstance(months, dict):
        raise ApiError("보관할 기록부 데이터를 확인해 주세요.")
    for key, value in months.items():
        if str(key) not in {str(month) for month in range(1, 13)} or not isinstance(value, dict):
            raise ApiError("보관할 기록부의 월 정보를 확인해 주세요.")
    return snapshot


@endpoint(["GET", "POST"])
def attendance_archives(request):
    if not can_manage(request.api_user):
        raise ApiError("관리자 권한이 필요합니다.", status=403, code="permission_denied")
    if request.method == "GET":
        return JsonResponse({"items": [archive_data(item) for item in AttendanceArchive.objects.select_related("created_by")]})
    data = parse_json(request)
    require_fields(data, ["year", "snapshot"])
    year, _, _ = validate_period(data.get("year"), 1)
    group = str(data.get("group") or "전체").strip()
    if group not in GROUPS:
        raise ApiError("group 값을 확인해 주세요.")
    snapshot = validate_archive_snapshot(data.get("snapshot"))
    archive, created = AttendanceArchive.objects.update_or_create(
        year=year,
        group=group,
        defaults={"snapshot": snapshot, "created_by": request.api_user},
    )
    return JsonResponse(archive_data(archive), status=201 if created else 200)


@endpoint(["GET", "DELETE"])
def attendance_archive_detail(request, archive_id):
    if not can_manage(request.api_user):
        raise ApiError("관리자 권한이 필요합니다.", status=403, code="permission_denied")
    archive = AttendanceArchive.objects.select_related("created_by").filter(pk=archive_id).first()
    if archive is None:
        raise ApiError("보관된 근태관리 기록부를 찾을 수 없습니다.", status=404, code="not_found")
    if request.method == "DELETE":
        archive.delete()
        return JsonResponse({"deleted": archive_id})
    return JsonResponse(archive_data(archive, include_snapshot=True))
