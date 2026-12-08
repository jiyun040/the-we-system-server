# the-we-system API v1

기본 URL은 `http://127.0.0.1:8000/api/v1`입니다. JSON 요청에는 `Content-Type: application/json`, 인증 요청에는 `Authorization: Bearer <token>`을 사용합니다. 모든 경로는 끝 슬래시 없이 호출합니다.

오류 응답 형식:

```json
{
  "error": {
    "code": "invalid_state",
    "message": "작성 중인 문서만 상신할 수 있습니다.",
    "fields": {}
  }
}
```

## 상태와 인증

| Method | Path | 설명 |
|---|---|---|
| GET | `/health` | 서버 상태 |
| GET | `/bootstrap` | 로그인 사용자의 전체 앱 상태 복원 |
| POST | `/auth/register` | 등록된 구성원 회원가입 |
| POST | `/auth/login` | 토큰 발급 |
| POST | `/auth/logout` | 현재 토큰 폐기 |
| GET | `/auth/me` | 로그인 사용자 조회 |
| POST | `/auth/verify-password` | 현재 사용자 비밀번호 재확인 |
| POST | `/admin/verify-otp` | 관리자 OTP 확인 |

로그인 요청:

```json
{"id": "edu_manager", "password": "1234"}
```

회원가입 요청:

```json
{
  "id": "kim_hyeonjeong",
  "password": "safe-password",
  "name": "김현정",
  "department": "공무",
  "position": "대리"
}
```

서버에 등록된 구성원 정보와 이름·부서·직책이 정확히 일치해야 하며, 이미 가입한 구성원은 다시 가입할 수 없습니다. 가입 성공 응답에는 로그인 토큰이 포함되지 않습니다.

## 조직과 설정

| Method | Path | 권한 | 설명 |
|---|---|---|---|
| GET | `/organization/departments` | 사용자 | 부서와 구성원 |
| POST | `/organization/departments` | 관리자 | 부서 생성 |
| GET | `/organization/employees` | 사용자 | 직원 목록 |
| POST | `/organization/employees` | 관리자 | 직원 생성 |
| PATCH | `/organization/employees/{userId}` | 관리자 | 직원 정보·비밀번호 변경 |
| PATCH | `/organization/departments/{departmentId}` | 관리자 | 부서명 변경 |
| GET | `/settings` | 사용자 | 포털·연차·보안 설정 |
| PATCH | `/settings` | 관리자 | 설정 변경 |

## 결재 양식

| Method | Path | 권한 | 설명 |
|---|---|---|---|
| GET | `/approval-forms` | 사용자 | 활성 양식 목록 |
| POST | `/approval-forms` | 관리자 | 양식 생성 |
| GET | `/approval-forms/{formId}` | 사용자 | 양식 상세 |
| PATCH | `/approval-forms/{formId}` | 관리자 | 양식 수정 |
| DELETE | `/approval-forms/{formId}` | 관리자 | 양식 삭제 |

## 결재 문서

| Method | Path | 설명 |
|---|---|---|
| GET | `/approvals/dashboard` | 결재 대시보드 |
| GET | `/approvals/documents?status=작성중` | 접근 가능한 문서 목록 |
| POST | `/approvals/documents` | 임시 문서 생성 |
| GET | `/approvals/documents/{documentId}` | 문서 상세 |
| PATCH | `/approvals/documents/{documentId}` | 수정 가능한 문서 변경 |
| DELETE | `/approvals/documents/{documentId}` | 임시 문서 삭제 |
| POST | `/approvals/documents/{documentId}/submit` | 상신 |
| POST | `/approvals/{documentId}/approve` | 승인 |
| POST | `/approvals/{documentId}/reject` | 반려 |
| POST | `/approvals/{documentId}/cancel` | 상신 취소 |

문서 생성 최소 요청:

```json
{
  "formId": "business-draft",
  "title": "신규 업무 기안",
  "content": "승인을 요청드립니다.",
  "urgent": false,
  "departmentVisible": true,
  "linkedDocuments": [],
  "attachments": []
}
```

승인 요청:

```json
{"opinion": "내용 확인했습니다."}
```

반려 요청:

```json
{"rejectionReason": "금액 산정 근거가 필요합니다."}
```

첨부파일은 `{name, mimeType, base64Data}` 구조이며 개별 10MB 이하로 제한됩니다.

## 휴가

| Method | Path | 권한 | 설명 |
|---|---|---|---|
| GET | `/leave/requests` | 사용자 | 본인 신청 목록. 관리자는 전체 목록 |
| POST | `/leave/requests` | 사용자 | 휴가 신청 |
| GET | `/leave/summary` | 사용자 | 연차 부여·사용·대기·잔여 요약 |
| POST | `/leave/requests/{leaveId}/approve` | 관리자 | 승인 |
| POST | `/leave/requests/{leaveId}/reject` | 관리자 | 반려 |
| POST | `/leave/requests/{leaveId}/cancel` | 신청자/관리자 | 신청 취소 |
| POST | `/leave/requests/{leaveId}/acknowledge` | 신청자 | 승인 확인 처리 |
| POST | `/leave/requests/{leaveId}/acknowledge-rejection` | 휴가 열람 가능자 | 반려 알림 확인 처리(계정별). bootstrap의 `acknowledgedLeaveRejectionIds`에 반영 |

휴가 신청 요청:

```json
{
  "type": "연차",
  "startDate": "2026-09-01",
  "endDate": "2026-09-01",
  "days": 1,
  "reason": "개인 일정"
}
```

관리자는 동일한 요청에 `userId`와 `directEntry: true`를 넣어 직원 휴가를 직권 등록할 수 있습니다.

## 현재 Flutter 호환 경로

기존 앱이 이미 사용하는 다음 절대 경로도 제공합니다.

- `GET /approvals/dashboard`
- `POST /approvals/{documentId}/approve`

이 호환 경로의 익명 접근은 `.env`의 `DEV_ALLOW_ANONYMOUS=true`이면서 디버그 모드일 때만 허용됩니다.

## Flutter 연결 방식

Flutter 앱은 로그인 성공 후 반환된 토큰을 보안 저장소에 보관합니다. Dio 요청 인터셉터는 토큰을 `Authorization` 헤더에 자동으로 추가하며, 401 응답을 받으면 만료된 토큰을 삭제합니다.

로그인 또는 앱 새로고침 후 `/bootstrap`을 호출해 다음 데이터를 한 번에 동기화합니다.

- 현재 사용자와 전체 조직도
- 결재 양식과 자주 쓰는 양식
- 접근 가능한 결재 문서, 결재선과 변경 이력
- 휴가 신청과 확인 상태
- 포털 이름·로고·앱 활성화·문서 접근·연차 정책

`/bootstrap`의 결재 문서는 목록용 요약입니다. `detailOmitted: true`가 붙고, 첨부는 `base64Data`가 빈 문자열이며 `size`(바이트)만 담깁니다. `formFields`의 `data:` URL 값(자재 사진 등)도 빈 문자열로 보냅니다. 첨부 본문과 사진은 `GET /approvals/documents/{id}`로 받습니다. 모든 문서 응답에는 `updatedAt`이 포함되어, 클라이언트가 이미 받은 상세를 재사용할지 판단합니다.
