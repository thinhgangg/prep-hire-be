from __future__ import annotations

import logging
import re
from urllib.parse import unquote
import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.security import AuthenticatedUser, get_current_user_dep, rate_limit
from app.services.evidence_storage import evidence_storage

logger = logging.getLogger(__name__)

router = APIRouter(tags=["AI Service Proxy"])

_HOP_BY_HOP_HEADERS = {
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "keep-alive",
    "content-encoding",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "upgrade",
    "cookie",
}

# Never allow external clients to spoof gateway identity headers
_STRIP_CLIENT_HEADERS = {
    "x-internal-service-key",
    "x-user-id",
    "x-user-role",
    "x-user-email",
}

_shared_client: httpx.AsyncClient | None = None


def get_proxy_client() -> httpx.AsyncClient:
    global _shared_client
    if _shared_client is None or _shared_client.is_closed:
        _shared_client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=10.0, read=120.0, write=30.0, pool=10.0),
            limits=httpx.Limits(max_keepalive_connections=20, max_connections=50),
        )
    return _shared_client


_get_proxy_client = get_proxy_client


async def close_proxy_client() -> None:
    global _shared_client
    if _shared_client is not None and not _shared_client.is_closed:
        await _shared_client.aclose()
    _shared_client = None


_STAFF_ROLES = {"ADMIN", "HR"}
_USER_SESSIONS_RE = re.compile(r"^users/(\d+)/sessions$", re.IGNORECASE)
_DELETE_SESSION_RE = re.compile(r"^sessions/([^/]+)$", re.IGNORECASE)
_STAFF_ONLY_INTERVIEW_PATHS = (
    re.compile(r"^sessions$", re.IGNORECASE),
    re.compile(r"^sessions/[^/]+/expert-annotations(?:/.*)?$", re.IGNORECASE),
    re.compile(r"^sessions/[^/]+/expert-consensus(?:/.*)?$", re.IGNORECASE),
    re.compile(r"^sessions/[^/]+/review(?:/.*)?$", re.IGNORECASE),
    re.compile(r"^benchmarks(?:/.*)?$", re.IGNORECASE),
    re.compile(r"^realtime-models(?:/.*)?$", re.IGNORECASE),
)


def _sanitize_proxy_subpath(raw_path: str) -> str:
    """Normalize and reject path traversal / protocol smuggling before RBAC & forwarding."""
    if raw_path is None:
        return ""
    decoded = raw_path
    for _ in range(2):
        next_decoded = unquote(decoded)
        if next_decoded == decoded:
            break
        decoded = next_decoded

    if "\\" in decoded or "://" in decoded or any(ord(c) < 32 or ord(c) == 127 for c in decoded):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Đường dẫn yêu cầu không hợp lệ.",
        )

    parts = [seg for seg in decoded.split("/") if seg != ""]
    for seg in parts:
        if seg in {".", ".."}:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Đường dẫn yêu cầu không hợp lệ.",
            )
    trailing = "/" if raw_path.endswith("/") and parts else ""
    return "/".join(parts) + trailing


def _enforce_interview_rbac(path: str, method: str, user: AuthenticatedUser) -> None:
    clean_path = path.strip("/")
    role = user.role.upper()
    is_staff = role in _STAFF_ROLES

    # 1. GET /interview/sessions lists all users' sessions -> staff only
    if method.upper() == "GET" and clean_path.lower() == "sessions":
        if not is_staff:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Chỉ Quản trị viên hoặc Nhà tuyển dụng mới được xem toàn bộ phiên phỏng vấn.",
            )
        return

    # 2. GET /interview/users/{uid}/sessions -> owner or staff
    user_match = _USER_SESSIONS_RE.match(clean_path)
    if user_match:
        target_uid = int(user_match.group(1))
        if not is_staff and target_uid != user.user_id_num:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Bạn chỉ được xem phiên phỏng vấn của chính mình.",
            )
        return

    # 3. Staff-only management / review / benchmark / model status paths
    for pattern in _STAFF_ONLY_INTERVIEW_PATHS[1:]:
        if pattern.match(clean_path):
            if not is_staff:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Bạn không có quyền thực hiện thao tác quản trị này.",
                )
            return


def _enforce_jobs_rbac(method: str, user: AuthenticatedUser) -> None:
    if method.upper() in {"POST", "PUT", "PATCH", "DELETE"}:
        if user.role.upper() not in _STAFF_ROLES:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Chỉ Quản trị viên hoặc Nhà tuyển dụng mới được chỉnh sửa tin tuyển dụng.",
            )


async def _forward(
    ai_url: str,
    request: Request,
    current_user: AuthenticatedUser,
) -> Response:
    headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in _HOP_BY_HOP_HEADERS
        and k.lower() not in _STRIP_CLIENT_HEADERS
    }
    if settings.INTERNAL_SERVICE_SECRET:
        headers["X-Internal-Service-Key"] = settings.INTERNAL_SERVICE_SECRET
    headers["X-User-Id"] = str(current_user.user_id_num)
    headers["X-User-Role"] = current_user.role.upper()
    headers["X-User-Email"] = current_user.email or ""
    request_id = getattr(request.state, "request_id", None)
    if request_id:
        headers["X-Request-ID"] = str(request_id)

    body = await request.body()
    try:
        resp = await get_proxy_client().request(
            method=request.method,
            url=ai_url,
            params=request.query_params,
            content=body,
            headers=headers,
        )
        resp_headers = {
            k: v
            for k, v in resp.headers.items()
            if k.lower() not in _HOP_BY_HOP_HEADERS
        }
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            headers=resp_headers,
            media_type=resp.headers.get("content-type"),
        )
    except httpx.RequestError as exc:
        logger.error("AI proxy request failed for %s %s: %s", request.method, ai_url, exc)
        raise HTTPException(
            status_code=502,
            detail="Dịch vụ AI tạm thời không phản hồi. Vui lòng thử lại sau.",
        ) from exc


@router.api_route(
    "/api/v1/interview/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    dependencies=[Depends(rate_limit("ai_interview", settings.RATE_LIMIT_API_PER_MIN))],
)
async def proxy_interview(
    path: str,
    request: Request,
    current_user: AuthenticatedUser = Depends(get_current_user_dep),
):
    safe_path = _sanitize_proxy_subpath(path)
    _enforce_interview_rbac(safe_path, request.method, current_user)
    ai_url = f"{settings.AI_SERVICE_URL.rstrip('/')}/api/v1/interview/{safe_path}"
    response = await _forward(ai_url, request, current_user)
    if request.method.upper() == "DELETE" and 200 <= response.status_code < 300:
        m = _DELETE_SESSION_RE.match(safe_path.strip("/"))
        if m:
            await run_in_threadpool(evidence_storage.delete_session_video, m.group(1))
    return response


@router.api_route(
    "/api/v1/cv/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    dependencies=[Depends(rate_limit("ai_cv", settings.RATE_LIMIT_API_PER_MIN))],
)
async def proxy_cv(
    path: str,
    request: Request,
    current_user: AuthenticatedUser = Depends(get_current_user_dep),
):
    safe_path = _sanitize_proxy_subpath(path)
    ai_url = f"{settings.AI_SERVICE_URL.rstrip('/')}/api/v1/cv/{safe_path}"
    return await _forward(ai_url, request, current_user)


@router.api_route(
    "/api/v1/jobs/{path:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    dependencies=[Depends(rate_limit("ai_jobs", settings.RATE_LIMIT_API_PER_MIN))],
)
async def proxy_jobs(
    path: str,
    request: Request,
    current_user: AuthenticatedUser = Depends(get_current_user_dep),
):
    safe_path = _sanitize_proxy_subpath(path)
    _enforce_jobs_rbac(request.method, current_user)
    ai_url = f"{settings.AI_SERVICE_URL.rstrip('/')}/api/v1/jobs/{safe_path}"
    return await _forward(ai_url, request, current_user)
