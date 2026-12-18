from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.database import get_db
from app.deps import get_current_user, get_optional_current_user
from app.models import ErrorReport, UsageEvent, User, UserDailyActivity
from app.schemas import (
    ClientVersionOut,
    DailyActivityOut,
    DailyQuotaOut,
    ErrorReportCreate,
    InviteBindRequest,
    InviteBindResponse,
    InviteInfoOut,
    MachineInfoReport,
    PlanJobCreateRequest,
    PlanJobCreateResponse,
    PlanJobResultOut,
    PlanJobStatusOut,
    QuotaCheckOut,
    QuotaCheckRequest,
    SecretsOut,
    UsageReport,
    UserSettingsOut,
    UserSettingsPatch,
    WorkBuddyIssueReport,
    WorkBuddyLeaseOut,
)
from app.services.client_version import build_client_version_out
from app.services.daily_activity import record_daily_activity
from app.services.daily_quota import (
    assert_can_record,
    build_daily_quota,
    can_clip_drama,
    can_download_drama,
    can_plan_drama,
)
from app.services.invite_service import bind_invite_code, get_user_invite_info
from app.services.plan_jobs import create_plan_job, get_plan_job, user_facing_plan_error
from app.services.plan_secrets import ensure_user_secret
from app.services.user_machine import upsert_machine
from app.services.user_settings import get_user_settings, patch_user_settings

router = APIRouter(prefix="/api/client", tags=["client"])


@router.get("/version", response_model=ClientVersionOut)
def get_client_version(request: Request):
    """桌面端检查更新（无需登录）。优先读 release/version.json。"""
    return build_client_version_out(request)


def _quota_to_schema(quota) -> DailyQuotaOut:
    return DailyQuotaOut(
        activity_date=date.fromisoformat(quota.activity_date),
        plan_count=quota.plan_count,
        clip_count=quota.clip_count,
        download_count=quota.download_count,
        plan_limit=quota.plan_limit,
        clip_limit=quota.clip_limit,
        download_limit=quota.download_limit,
        download_enabled=quota.download_enabled,
        enabled_tabs=getattr(quota, "enabled_tabs", ["video_download", "clip_edit"]),
        planned_dramas=quota.planned_dramas,
        clipped_dramas=quota.clipped_dramas,
        downloaded_dramas=quota.downloaded_dramas,
        can_plan=quota.can_plan,
        can_clip=quota.can_clip,
        can_download=quota.can_download,
    )


@router.get("/secrets", response_model=SecretsOut)
def get_secrets(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    row = ensure_user_secret(db, user.id)
    return SecretsOut(
        deepseek_keys=row.deepseek_keys or "",
        dashscope_key=row.dashscope_key or "",
        plan_decrypt_key=row.plan_decrypt_key or "",
    )


@router.post("/plan/jobs", response_model=PlanJobCreateResponse, status_code=201)
def create_plan_job_endpoint(
    body: PlanJobCreateRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    allowed, message = can_plan_drama(db, user, body.drama_name)
    if not allowed:
        raise HTTPException(status_code=403, detail=message)

    payload = {
        "project_name": body.project_name,
        "steps": body.steps,
        "ordered_files": body.ordered_files,
        "target_clips_count": body.target_clips_count,
        "max_duration_seconds": body.max_duration_seconds,
        "min_duration_seconds": body.min_duration_seconds,
        "split_ab": body.split_ab,
        "global_speed": body.global_speed,
        "plan_mode": body.plan_mode,
        "plan_strategy": body.plan_strategy,
    }
    try:
        job = create_plan_job(db, user.id, payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return PlanJobCreateResponse(job_id=job.id)


@router.get("/plan/jobs/{job_id}", response_model=PlanJobStatusOut)
def get_plan_job_status(
    job_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    job = get_plan_job(db, job_id, user.id)
    if job is None:
        raise HTTPException(status_code=404, detail="策划任务不存在")
    return PlanJobStatusOut(
        job_id=job.id,
        status=job.status,
        progress=job.progress,
        error=user_facing_plan_error(job.error),
        error_detail=job.error or "",
    )


@router.get("/plan/jobs/{job_id}/result", response_model=PlanJobResultOut)
def get_plan_job_result(
    job_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    job = get_plan_job(db, job_id, user.id)
    if job is None:
        raise HTTPException(status_code=404, detail="策划任务不存在")
    if job.status == "failed":
        raise HTTPException(
            status_code=400, detail=user_facing_plan_error(job.error)
        )
    if job.status != "done" or not job.result:
        raise HTTPException(status_code=409, detail="策划尚未完成")
    return PlanJobResultOut(job_id=job.id, **job.result)


@router.post("/usage", status_code=201)
def report_usage(
    body: UsageReport,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.services.usage_meta import (
        format_plan_drama_meta,
        normalize_plan_mode,
        parse_drama_name_from_meta,
    )

    meta = body.meta or ""
    plan_mode = normalize_plan_mode(body.plan_mode) or ""
    # 兼容旧客户端：模式写在 meta 后缀「剧名（混合）」里
    if body.event == "plan_drama":
        drama_name = parse_drama_name_from_meta(meta)
        if not plan_mode:
            from app.services.usage_meta import parse_plan_mode_from_meta

            plan_mode = parse_plan_mode_from_meta(meta) or ""
        meta = format_plan_drama_meta(drama_name, plan_mode or None) if drama_name else meta
        activity_meta = drama_name
    else:
        activity_meta = meta

    if body.event in {"plan_drama", "clip_drama", "download_drama"}:
        assert_can_record(db, user, body.event, activity_meta)

    plan_model = (body.plan_model or "").strip()[:64]
    if not plan_model and body.event in {"plan_drama", "plan", "batch_all_plan"}:
        try:
            from app.services.plan_secrets import resolve_plan_llm_config

            llm = resolve_plan_llm_config(db, user.id)
            plan_model = (llm.get("model") or "")[:64]
        except Exception:
            pass

    event = UsageEvent(
        user_id=user.id,
        event=body.event,
        success=body.success,
        duration_ms=max(0, body.duration_ms),
        meta=meta,
        plan_mode=plan_mode if body.event == "plan_drama" else "",
        plan_model=plan_model,
        transcribe_ms=max(0, body.transcribe_ms),
        plan_ms=max(0, body.plan_ms),
        render_ms=max(0, body.render_ms),
        client_version=body.client_version or "",
        encoder=(body.encoder or "")[:32],
        resolution=(body.resolution or "")[:32],
        cache_ms=max(0, body.cache_ms),
        compose_ms=max(0, body.compose_ms),
        render_engine=(body.render_engine or "")[:16],
    )
    db.add(event)
    record_daily_activity(db, user.id, body.event, activity_meta)
    db.commit()
    if body.event == "clip_drama":
        # 被邀请人剪辑达标后，邀请奖励（永久/临时额度）此时才真正生效；失败不影响用量上报
        from app.services.invite_service import maybe_qualify_invite_reward

        try:
            maybe_qualify_invite_reward(db, user.id)
        except Exception:
            db.rollback()
    return {"ok": True}


def _extract_client_ip(request: Request) -> str:
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        first = forwarded.split(",")[0].strip()
        if first:
            return first
    real_ip = request.headers.get("X-Real-IP")
    if real_ip and real_ip.strip():
        return real_ip.strip()
    if request.client and request.client.host:
        return request.client.host.strip()
    return ""


# ---------------------------------------------------------------------------
# 违规检测：WorkBuddy 凭据租约（强绑定 WorkBuddy，全池不可用直接 503，绝不回退）
# ---------------------------------------------------------------------------


def _require_content_audit_tab(user: User) -> None:
    tabs = [
        t.strip()
        for t in str(getattr(user, "enabled_tabs", "") or "").split(",")
        if t.strip()
    ]
    if "content_audit" not in tabs:
        raise HTTPException(
            status_code=403, detail="未开通「违规检测」功能权限，请联系管理员开通"
        )


def _lease_to_schema(lease: dict) -> WorkBuddyLeaseOut:
    # 显式白名单字段：绝不包含 refresh_token
    return WorkBuddyLeaseOut(
        credential_id=int(lease["credential_id"]),
        access_token=str(lease["access_token"]),
        region=str(lease.get("region") or "cn"),
        domain=str(lease.get("domain") or ""),
        uid=str(lease.get("uid") or ""),
        enterprise_id=str(lease.get("enterprise_id") or ""),
        expires_at=lease.get("expires_at"),
        model=str(lease.get("model") or "deepseek-v4.1-flash"),
    )


@router.get("/workbuddy/lease", response_model=WorkBuddyLeaseOut)
def lease_workbuddy(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """租借 WorkBuddy 检测账号（校验登录态 + content_audit Tab 权限）。"""
    _require_content_audit_tab(user)
    from app.services import workbuddy_pool

    try:
        lease = workbuddy_pool.lease_credential(db)
    except workbuddy_pool.WorkBuddyPoolUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return _lease_to_schema(lease)


@router.post("/workbuddy/report_issue", response_model=WorkBuddyLeaseOut)
def report_workbuddy_issue(
    body: WorkBuddyIssueReport,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """接收桌面端上报的 WorkBuddy 上游异常；返回下一个可用租约或 503。"""
    _require_content_audit_tab(user)
    from app.services import workbuddy_pool

    try:
        lease = workbuddy_pool.report_issue(
            db,
            credential_id=body.credential_id,
            reason=body.reason,
            upstream_code=body.upstream_code,
            detail=body.detail,
        )
    except workbuddy_pool.WorkBuddyPoolUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return _lease_to_schema(lease)


@router.post("/machine", status_code=201)
def report_machine_info(
    request: Request,
    body: MachineInfoReport,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """接收桌面端上报的机器信息（CPU/显卡/内存/机器码/IP），每用户仅保留最新一条。"""
    payload = body.model_dump()
    client_ip = _extract_client_ip(request)
    if client_ip:
        payload["ip_address"] = client_ip
    upsert_machine(db, user.id, payload)
    db.commit()
    return {"ok": True}


@router.get("/quota/today", response_model=DailyQuotaOut)
def get_today_quota(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return _quota_to_schema(build_daily_quota(db, user))


@router.post("/quota/check", response_model=QuotaCheckOut)
def check_quota(
    body: QuotaCheckRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    quota = build_daily_quota(db, user)
    if body.action == "plan":
        allowed, message = can_plan_drama(db, user, body.drama_name)
    elif body.action == "clip":
        allowed, message = can_clip_drama(db, user, body.drama_name)
    else:
        allowed, message = can_download_drama(db, user, body.drama_name)
    return QuotaCheckOut(
        allowed=allowed,
        message=message,
        quota=_quota_to_schema(quota),
    )


@router.get("/activity/today", response_model=DailyActivityOut | None)
def get_today_activity(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from app.services.daily_activity import _today

    today = _today()
    row = (
        db.query(UserDailyActivity)
        .filter(UserDailyActivity.user_id == user.id, UserDailyActivity.activity_date == today)
        .first()
    )
    if row is None:
        return None
    return DailyActivityOut.model_validate(row)


@router.get("/settings", response_model=UserSettingsOut)
def get_settings(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return get_user_settings(db, user.id)


@router.patch("/settings", response_model=UserSettingsOut)
def update_settings(
    body: UserSettingsPatch,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    patch = body.model_dump(exclude_unset=True)
    result = patch_user_settings(db, user.id, patch)
    db.commit()
    return result


@router.post("/error-reports")
def submit_error_report(
    body: ErrorReportCreate,
    user: User | None = Depends(get_optional_current_user),
    db: Session = Depends(get_db),
):
    """接收桌面端上报的真实错误信息。"""
    username = user.username if user else "未登录用户"
    report = ErrorReport(
        user_id=user.id if user else None,
        username=username,
        app_version=body.app_version,
        error_stage=body.error_stage,
        drama_name=body.drama_name,
        friendly_msg=body.friendly_msg,
        raw_error=body.raw_error,
        client_info=body.client_info,
        status="pending",
    )
    db.add(report)
    db.commit()
    db.refresh(report)
    return {"ok": True, "id": report.id}


@router.get("/invite/info", response_model=InviteInfoOut)
def get_client_invite_info(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """获取当前用户的邀请码、已邀请人数、奖励累计与规则。"""
    return get_user_invite_info(db, user)


@router.post("/invite/bind", response_model=InviteBindResponse)
def bind_client_invite(
    body: InviteBindRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """兑换绑定他人的邀请码，双方增加每日剪辑上限。"""
    return bind_invite_code(db, user, body.invite_code)
