"""自建管理后台（手写 HTML），入口 /admin。"""

from __future__ import annotations

import json
import secrets
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from sqlalchemy import desc, func, or_, select, update
from sqlalchemy.orm import Session, joinedload, sessionmaker
from starlette.applications import Starlette
from starlette.middleware.sessions import SessionMiddleware

from app.config import settings
from app.database import engine
from app.models import (
    AdminTableConfig,
    ErrorReport,
    LlmChannel,
    LlmGroup,
    PlanJob,
    UsageEvent,
    User,
    UserDailyActivity,
    UserInviteRecord,
    UserMachine,
    UserSettings,
    WorkBuddyCredential,
)
from app.auth import hash_password
from app.services import client_version as client_version_service
from app.services.invite_service import (
    ensure_user_invite_code,
    get_invite_config,
    get_user_active_invite_bonus,
    get_user_effective_clip_limit,
    set_invite_config,
)
from app.services.user_access import sync_expired_users
from app.services.plan_secrets import (
    PLAN_LLM_PRESET_CHOICES,
    PLAN_LLM_PROVIDER_DEEPSEEK,
    decode_plan_llm_preset,
    encode_plan_llm_preset,
    ensure_user_secret,
    normalize_plan_llm_model,
    normalize_plan_llm_provider,
    plan_llm_preset_label,
)
from app.services.usage_meta import PLAN_MODE_LABELS, normalize_render_engine_label
from app.services.user_machine import get_machine
from app.services.user_settings import _load_data, get_user_settings, patch_user_settings

_PAGE_SIZE = 40
_TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
_STATIC_DIR = Path(__file__).resolve().parent / "static" / "admin"
_THEME_FILE = _STATIC_DIR / "login_theme.json"
_UPLOADED_BG_FILE = _STATIC_DIR / "custom_login_bg.jpg"
templates = Jinja2Templates(directory=str(_TEMPLATE_DIR))

LOGIN_BG_PRESETS: list[dict[str, str]] = [
    {
        "key": "default",
        "name": "经典浅灰",
        "css": "background-color: #f5f7fa;",
        "preview_css": "background: #f5f7fa; border: 1px solid #dcdfe6;",
        "desc": "极简纯净，专注高效",
    },
    {
        "key": "gradient_frost",
        "name": "蓝莓霜雾",
        "css": "background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);",
        "preview_css": "background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);",
        "desc": "蓝紫梦幻渐变，现代科技感",
    },
    {
        "key": "gradient_tech",
        "name": "赛博深空",
        "css": "background: linear-gradient(135deg, #0f2027 0%, #203a43 50%, #2c5364 100%);",
        "preview_css": "background: linear-gradient(135deg, #0f2027 0%, #203a43 50%, #2c5364 100%);",
        "desc": "深色科技渐变，沉稳大气",
    },
    {
        "key": "gradient_aurora",
        "name": "极光微澜",
        "css": "background: linear-gradient(135deg, #134e5e 0%, #71b280 100%);",
        "preview_css": "background: linear-gradient(135deg, #134e5e 0%, #71b280 100%);",
        "desc": "青绿自然微光，清新典雅",
    },
    {
        "key": "gradient_ocean",
        "name": "深海雅致",
        "css": "background: linear-gradient(135deg, #2b5876 0%, #4e4376 100%);",
        "preview_css": "background: linear-gradient(135deg, #2b5876 0%, #4e4376 100%);",
        "desc": "深海靛蓝渐变，低调内敛",
    },
    {
        "key": "gradient_sunset",
        "name": "晚霞流彩",
        "css": "background: linear-gradient(135deg, #fa709a 0%, #fee140 100%);",
        "preview_css": "background: linear-gradient(135deg, #fa709a 0%, #fee140 100%);",
        "desc": "落日温暖霞光，柔和明丽",
    },
]


def _get_login_theme() -> dict[str, Any]:
    default_theme: dict[str, Any] = {
        "mode": "default",
        "preset_key": "default",
        "custom_url": "",
        "glass": True,
        "has_uploaded": _UPLOADED_BG_FILE.is_file(),
    }
    if not _THEME_FILE.is_file():
        return default_theme
    try:
        data = json.loads(_THEME_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            default_theme.update(data)
    except Exception:
        pass
    default_theme["has_uploaded"] = _UPLOADED_BG_FILE.is_file()
    return default_theme


def _save_login_theme(theme_data: dict[str, Any]) -> None:
    _STATIC_DIR.mkdir(parents=True, exist_ok=True)
    _THEME_FILE.write_text(json.dumps(theme_data, ensure_ascii=False, indent=2), encoding="utf-8")


def _get_login_bg_style(theme: dict[str, Any]) -> tuple[str, bool]:
    mode = theme.get("mode", "default")
    glass = bool(theme.get("glass", True))
    if mode == "preset":
        preset_key = theme.get("preset_key", "default")
        for p in LOGIN_BG_PRESETS:
            if p["key"] == preset_key:
                return p["css"], glass
        return "background-color: #f5f7fa;", False
    elif mode == "url":
        url = (theme.get("custom_url") or "").strip()
        if url:
            return f"background: url('{url}') center center / cover no-repeat fixed;", glass
        return "background-color: #f5f7fa;", False
    elif mode == "upload":
        if _UPLOADED_BG_FILE.is_file():
            mtime = int(_UPLOADED_BG_FILE.stat().st_mtime)
            return (
                f"background: url('/static/admin/custom_login_bg.jpg?t={mtime}') center center / cover no-repeat fixed;",
                glass,
            )
        return "background-color: #f5f7fa;", False
    else:
        return "background-color: #f5f7fa;", False


router = APIRouter(prefix="/admin")


def _drama_column_key(attr) -> str:
    """兼容列名字符串或 ColumnProperty。"""
    if isinstance(attr, str):
        return attr
    key = getattr(attr, "key", None) or getattr(attr, "name", None)
    return str(key) if key else ""


def _drama_names_text(model, attr) -> str:
    key = _drama_column_key(attr)
    if not key:
        return ""
    raw = getattr(model, key, None)
    if raw is None:
        return ""
    text = str(raw).strip()
    if not text or text == "[]":
        return ""
    try:
        data = json.loads(text)
    except (TypeError, ValueError, json.JSONDecodeError):
        return text
    if isinstance(data, list):
        names = [str(item).strip() for item in data if str(item).strip()]
        return "、".join(names)
    return text


def _session() -> Session:
    return sessionmaker(bind=engine, autoflush=False, autocommit=False)()


def get_admin_db():
    db = _session()
    try:
        yield db
    finally:
        db.close()


Db = Annotated[Session, Depends(get_admin_db)]


def _is_logged_in(request: Request) -> bool:
    return bool(request.session.get("admin"))


def _login_redirect(request: Request) -> RedirectResponse:
    nxt = request.url.path
    if request.url.query:
        nxt = f"{nxt}?{request.url.query}"
    qs = urlencode({"next": nxt}) if nxt and nxt != "/admin/login" else ""
    url = "/admin/login"
    if qs:
        url = f"{url}?{qs}"
    return RedirectResponse(url, status_code=302)


def _fmt_dt(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def _fmt_duration_ms(ms: int | None) -> str:
    if not ms or ms <= 0:
        return "—"
    sec = ms / 1000.0
    if sec < 60:
        return f"{sec:.1f}s"
    m, s = divmod(int(sec), 60)
    remainder = sec - int(sec)
    if remainder >= 0.05:
        return f"{m}m {s + remainder:.1f}s"
    return f"{m}m {s}s"


def _plan_mode_label(mode: str | None) -> str:
    key = str(mode or "").strip().lower()
    return PLAN_MODE_LABELS.get(key, key or "—")


def _keys_preview(keys: str | None) -> str:
    text = (keys or "").strip()
    if not text:
        return "未配置"
    return text if len(text) <= 32 else f"{text[:32]}…"


def _user_plan_fields(user: User) -> tuple[str, str, str, str, bool]:
    secret = user.secrets
    keys = (secret.deepseek_keys if secret else "") or ""
    dashscope = (secret.dashscope_key if secret else "") or ""
    provider = normalize_plan_llm_provider(
        getattr(secret, "plan_llm_provider", None) if secret else None
    )
    model_name = normalize_plan_llm_model(
        getattr(secret, "plan_llm_model", None) if secret else None,
        provider=provider,
    )
    preset = encode_plan_llm_preset(provider, model_name)
    label = plan_llm_preset_label(provider, model_name)
    thinking_enabled = (
        bool(getattr(secret, "plan_thinking_enabled", False)) if secret else False
    )
    return preset, label, keys, dashscope, thinking_enabled


def _nav(active: str) -> list[dict[str, str]]:
    items = [
        ("users", "/admin/users", "用户"),
        ("machines", "/admin/machines", "机器信息"),
        ("activity", "/admin/activity", "每日活动"),
        ("usage", "/admin/usage", "使用记录"),
        ("jobs", "/admin/jobs", "策划任务"),
        ("channels", "/admin/channels", "模型渠道"),
        ("workbuddy", "/admin/workbuddy", "WorkBuddy 凭据"),
        ("invites", "/admin/invites", "邀请管理"),
        ("settings", "/admin/settings", "用户配置"),
        ("errors", "/admin/errors", "错误反馈"),
        ("version", "/admin/version", "版本更新"),
        ("profile", "/admin/profile", "个人中心"),
    ]
    return [
        {"key": key, "href": href, "label": label, "active": key == active}
        for key, href, label in items
    ]


def _get_users_missing_plan_keys(db: Session) -> list[dict[str, Any]]:
    """查询所有尚未配置可用「策划 API Keys」且无法正常使用策划功能的用户。

    若系统存在默认策略组或用户已绑定有效策略组，任务将走渠道池调度，不视为缺失 Key；
    仅当用户明确处于独立单模型模式（plan_group_id == 0）或无可用策略组且未填 Key 时预警。
    """
    stmt = (
        select(User)
        .options(joinedload(User.secrets))
        .order_by(desc(User.is_active), desc(User.id))
    )
    rows = db.scalars(stmt).unique().all()
    from app.models import LlmGroup
    has_default_group = db.query(LlmGroup).filter(LlmGroup.is_default == True).first() is not None
    missing = []
    for user in rows:
        if (user.username or "").strip().lower() == "demo":
            continue
        sec = user.secrets
        gid = getattr(sec, "plan_group_id", None) if sec else None
        if gid and gid > 0:
            continue
        if gid is None and has_default_group:
            continue
        _preset, _label, keys, _dash, _thinking = _user_plan_fields(user)
        if not (keys or "").strip():
            missing.append(
                {
                    "id": user.id,
                    "username": user.username,
                    "role": user.role,
                    "is_active": user.is_active,
                    "valid_until": user.valid_until.isoformat() if user.valid_until else "永久",
                }
            )
    return missing


def _ctx(
    request: Request,
    *,
    active: str,
    db: Session | None = None,
    **extra: Any,
) -> dict[str, Any]:
    missing_plan_keys_users = []
    pending_errors_count = 0
    if db is not None:
        try:
            missing_plan_keys_users = _get_users_missing_plan_keys(db)
        except Exception:
            missing_plan_keys_users = []
        try:
            pending_errors_count = int(
                db.scalar(select(func.count(ErrorReport.id)).where(ErrorReport.status == "pending")) or 0
            )
        except Exception:
            pending_errors_count = 0
    just_logged_in = bool(request.session.pop("just_logged_in", False))
    data = {
        "request": request,
        "nav": _nav(active),
        "active": active,
        "app_name": "剪辑助手",
        "missing_plan_keys_users": missing_plan_keys_users,
        "pending_errors_count": pending_errors_count,
        "just_logged_in": just_logged_in,
        "today_date": date.today().isoformat(),
    }
    data.update(extra)
    return data


def _paginate(query_count: int, page: int) -> tuple[int, int, int]:
    total_pages = max(1, (query_count + _PAGE_SIZE - 1) // _PAGE_SIZE)
    page = max(1, min(page, total_pages))
    offset = (page - 1) * _PAGE_SIZE
    return page, total_pages, offset


def _parse_int(raw: str | None, default: int) -> int:
    try:
        return int(str(raw or "").strip())
    except (TypeError, ValueError):
        return default


def _parse_tristate(raw: str | None) -> bool | None:
    """三态开关解析：开→True、关→False、空/未知→None（表示不设置）。"""
    text = str(raw or "").strip().lower()
    if text in {"1", "true", "yes", "on", "y"}:
        return True
    if text in {"0", "false", "no", "off", "n"}:
        return False
    return None


def _parse_valid_until(raw: str | None) -> date | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


@router.get("/login", response_class=HTMLResponse)
def login_page(
    request: Request,
    next: str = "",
    error: str = "",
    preview: str = "",
):
    is_preview = preview in ("1", "true", "yes")
    if _is_logged_in(request) and not is_preview:
        return RedirectResponse("/admin/users", status_code=302)
    theme = _get_login_theme()
    bg_css, is_glass = _get_login_bg_style(theme)
    return templates.TemplateResponse(
        request,
        "admin/login.html",
        {
            "next": next,
            "error": error,
            "app_name": "剪辑助手",
            "bg_css": bg_css,
            "is_glass": is_glass,
            "is_preview": is_preview,
        },
    )


@router.post("/login")
def login_submit(
    request: Request,
    username: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
    next: Annotated[str, Form()] = "",
):
    if username == settings.admin_username and password == settings.admin_password:
        request.session["admin"] = True
        request.session["just_logged_in"] = True
        dest = (next or "").strip() or "/admin/users"
        if not dest.startswith("/admin"):
            dest = "/admin/users"
        return RedirectResponse(dest, status_code=302)
    theme = _get_login_theme()
    bg_css, is_glass = _get_login_bg_style(theme)
    return templates.TemplateResponse(
        request,
        "admin/login.html",
        {
            "next": next,
            "error": "账号或密码错误",
            "app_name": "剪辑助手",
            "bg_css": bg_css,
            "is_glass": is_glass,
        },
        status_code=401,
    )


@router.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/admin/login", status_code=302)


@router.get("", include_in_schema=False)
@router.get("/", include_in_schema=False)
def admin_home():
    return RedirectResponse("/admin/users", status_code=302)


@router.get("/users", response_class=HTMLResponse)
@router.get("/user/list", response_class=HTMLResponse)
def users_list(
    request: Request,
    db: Db,
    q: str = "",
    page: int = Query(default=1, ge=1),
):
    # 自动同步已过期的体验/限期账号：将 is_active 自动更新为 False 并失效 Token
    try:
        sync_expired_users(db)
    except Exception:
        pass

    stmt = select(User).options(
        joinedload(User.secrets),
        joinedload(User.settings),
    )
    count_stmt = select(func.count(User.id))
    keyword = q.strip()
    if keyword:
        like = f"%{keyword}%"
        stmt = stmt.where(or_(User.username.like(like), User.role.like(like)))
        count_stmt = count_stmt.where(
            or_(User.username.like(like), User.role.like(like))
        )
    total = int(db.scalar(count_stmt) or 0)
    page, total_pages, offset = _paginate(total, page)
    rows = db.scalars(
        stmt.order_by(desc(User.id)).offset(offset).limit(_PAGE_SIZE)
    ).all()
    users = []
    mode_labels = {
        "mixed": "混合模式",
        "long": "长片模式",
        "short": "短片模式",
    }
    strategy_labels = {
        "v1": "v1（经典稳定）",
        "v2": "v2（实验增强）",
        "v3": "v3（广度铺开）",
    }
    group_names = {
        g.id: g.name
        for g in db.query(LlmGroup).order_by(LlmGroup.id.asc()).all()
    }
    default_group_name = db.scalar(
        select(LlmGroup.name).where(LlmGroup.is_default == True)
    )
    for user in rows:
        preset, label, keys, _dash, _thinking = _user_plan_fields(user)
        user_settings = getattr(user, "settings", None)
        raw_settings_data = _load_data(user_settings.data if user_settings else "")
        plan_section = raw_settings_data.get("plan", {})
        plan_mode_raw = plan_section.get("mode", "mixed")
        plan_mode_label = mode_labels.get(str(plan_mode_raw).strip().lower(), "混合模式")

        secret = getattr(user, "secrets", None)
        group_id = getattr(secret, "plan_group_id", None)
        if group_id == 0:
            plan_group_label = "独立单模型"
        elif group_id:
            plan_group_label = group_names.get(group_id) or f"#{group_id}（已删除）"
        elif default_group_name:
            plan_group_label = f"{default_group_name}（系统默认）"
        else:
            plan_group_label = "系统默认（未配置）"

        strategy_raw = str(plan_section.get("mixed_strategy", "v3") or "v3").strip().lower()
        mixed_strategy_label = strategy_labels.get(strategy_raw, strategy_labels["v3"])

        users.append(
            {
                "id": user.id,
                "username": user.username,
                "password": user.plain_password or "",
                "role": user.role,
                "is_active": user.is_active,
                "download_enabled": getattr(user, "download_enabled", True),
                "valid_until": user.valid_until.isoformat() if user.valid_until else "永久",
                "plan_limit": user.daily_plan_limit,
                "clip_limit": user.daily_clip_limit,
                "download_limit": getattr(user, "daily_download_limit", 30),
                "plan_mode": plan_mode_label,
                "plan_label": label,
                "plan_group": plan_group_label,
                "mixed_strategy": mixed_strategy_label,
                "keys_preview": _keys_preview(keys),
                "keys_full": (keys or "").strip() or "未配置",
                "created_at": _fmt_dt(user.created_at),
                "preset": preset,
            }
        )
    return templates.TemplateResponse(
        request,
        "admin/users.html",
        _ctx(
            request,
            active="users",
            db=db,
            users=users,
            q=keyword,
            page=page,
            total_pages=total_pages,
            total=total,
        ),
    )


@router.post("/users/create-trial")
async def create_trial_user(request: Request, db: Db):
    if not _is_logged_in(request):
        return JSONResponse({"ok": False, "message": "未登录"}, status_code=401)

    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            body = await request.json()
        except Exception:
            body = {}
    else:
        form = await request.form()
        body = dict(form)

    trial_days_raw = body.get("trial_days", 7)
    try:
        trial_days = max(1, int(trial_days_raw))
    except (TypeError, ValueError):
        trial_days = 7

    custom_username = str(body.get("username", "") or "").strip()
    custom_password = str(body.get("password", "") or "").strip()

    try:
        daily_plan_limit = max(0, int(body.get("daily_plan_limit", 10) or 10))
    except (TypeError, ValueError):
        daily_plan_limit = 10

    try:
        daily_clip_limit = max(0, int(body.get("daily_clip_limit", 10) or 10))
    except (TypeError, ValueError):
        daily_clip_limit = 10

    try:
        daily_download_limit = max(0, int(body.get("daily_download_limit", 30) or 30))
    except (TypeError, ValueError):
        daily_download_limit = 30

    # 1. 确定用户名
    if custom_username:
        exists = db.scalar(select(User).where(User.username == custom_username))
        if exists:
            return JSONResponse(
                {"ok": False, "message": f"用户名「{custom_username}」已存在，请换一个"},
                status_code=400,
            )
        username = custom_username
    else:
        # 自动生成随机账号 trial_xxxxxx
        username = ""
        for _ in range(30):
            cand = f"trial_{secrets.token_hex(3)}"
            if not db.scalar(select(User).where(User.username == cand)):
                username = cand
                break
        if not username:
            username = f"trial_{int(datetime.now().timestamp())}"

    # 2. 确定密码
    if custom_password:
        password = custom_password
    else:
        # 自动生成 8 位安全随机密码（大小写字母与数字组合）
        chars = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        password = "".join(secrets.choice(chars) for _ in range(8))

    today = datetime.now(timezone.utc).date()
    valid_until = today + timedelta(days=trial_days)

    user = User(
        username=username,
        password_hash=hash_password(password),
        plain_password=password,
        role="user",
        is_active=True,
        valid_until=valid_until,
        daily_plan_limit=daily_plan_limit,
        daily_clip_limit=daily_clip_limit,
        daily_download_limit=daily_download_limit,
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    # 分配专属邀请码
    try:
        ensure_user_invite_code(db, user)
    except Exception:
        pass

    share_text = (
        f"【AutomatedEdit 体验账号】\n"
        f"账号：{username}\n"
        f"密码：{password}\n"
        f"体验有效期：{valid_until.isoformat()}（{trial_days}天）\n"
        f"桌面端权限：已开启"
    )

    return JSONResponse(
        {
            "ok": True,
            "message": "体验账号创建成功",
            "user": {
                "id": user.id,
                "username": user.username,
                "password": password,
                "valid_until": valid_until.isoformat(),
                "trial_days": trial_days,
                "is_active": True,
                "daily_clip_limit": daily_clip_limit,
                "daily_plan_limit": daily_plan_limit,
                "daily_download_limit": daily_download_limit,
            },
            "share_text": share_text,
        }
    )


@router.get("/users/{user_id}", response_class=HTMLResponse)
@router.get("/user/edit/{user_id}", response_class=HTMLResponse)
def user_edit_page(
    request: Request,
    user_id: int,
    db: Db,
    saved: int = 0,
    msg: str = "",
):
    user = db.scalar(
        select(User).options(joinedload(User.secrets)).where(User.id == user_id)
    )
    if user is None:
        return HTMLResponse("用户不存在", status_code=404)
    preset, _label, keys, dashscope, thinking_enabled = _user_plan_fields(user)
    raw_tabs = getattr(user, "enabled_tabs", None)
    enabled_tabs = (
        [t.strip() for t in str(raw_tabs).split(",") if t.strip()]
        if raw_tabs
        else ["video_download", "clip_edit"]
    )
    if not getattr(user, "download_enabled", True):
        enabled_tabs = [t for t in enabled_tabs if t != "video_download"]
    from app.models import LlmGroup
    llm_groups = db.query(LlmGroup).order_by(LlmGroup.id.asc()).all()
    user_secret_obj = getattr(user, "secrets", None)
    current_plan_group_id = getattr(user_secret_obj, "plan_group_id", None) if user_secret_obj else None

    inviter_username = None
    if user.invited_by_id:
        inviter_user = db.get(User, user.invited_by_id)
        if inviter_user:
            inviter_username = inviter_user.username

    invite_bonus = get_user_active_invite_bonus(db, user.id)
    effective_clip_limit = get_user_effective_clip_limit(db, user)

    return templates.TemplateResponse(
        request,
        "admin/user_edit.html",
        _ctx(
            request,
            active="users",
            db=db,
            user=user,
            enabled_tabs=enabled_tabs,
            plan_llm_preset=preset,
            deepseek_keys=keys,
            dashscope_key=dashscope,
            plan_thinking_enabled=thinking_enabled,
            plan_choices=list(PLAN_LLM_PRESET_CHOICES),
            llm_groups=llm_groups,
            current_plan_group_id=current_plan_group_id,
            inviter_username=inviter_username,
            invite_bonus=invite_bonus,
            effective_clip_limit=effective_clip_limit,
            saved=bool(saved),
            msg=msg,
            machine=_machine_to_dict(get_machine(db, user.id)),
            clip_edit=get_user_settings(db, user.id).clip_edit,
            plan=get_user_settings(db, user.id).plan,
            default_preset=f"{PLAN_LLM_PROVIDER_DEEPSEEK}|deepseek-flash",
        ),
    )


@router.post("/users/{user_id}")
@router.post("/user/edit/{user_id}")
def user_edit_save(
    request: Request,
    user_id: int,
    db: Db,
    username: Annotated[str, Form()] = "",
    role: Annotated[str, Form()] = "user",
    is_active: Annotated[str | None, Form()] = None,
    download_enabled: Annotated[str | None, Form()] = None,
    valid_until: Annotated[str | None, Form()] = None,
    daily_plan_limit: Annotated[str | None, Form()] = None,
    daily_clip_limit: Annotated[str | None, Form()] = None,
    daily_download_limit: Annotated[str | None, Form()] = None,
    tabs_submitted: Annotated[str | None, Form()] = None,
    tab_video_download: Annotated[str | None, Form()] = None,
    tab_clip_edit: Annotated[str | None, Form()] = None,
    tab_content_audit: Annotated[str | None, Form()] = None,
    plan_llm_preset: Annotated[str | None, Form()] = None,
    plan_thinking_enabled: Annotated[str | None, Form()] = None,
    deepseek_keys: Annotated[str | None, Form()] = None,
    dashscope_key: Annotated[str | None, Form()] = None,
    plan_group_id: Annotated[str | None, Form()] = None,
    encode_enable_gpu: Annotated[str | None, Form()] = None,
    encode_nvenc_preset: Annotated[str | None, Form()] = None,
    encode_amf_preset: Annotated[str | None, Form()] = None,
    encode_qsv_preset: Annotated[str | None, Form()] = None,
    encode_x264_preset: Annotated[str | None, Form()] = None,
    clip_trim_ep1_continued: Annotated[str | None, Form()] = None,
    clip_overlay_bake_png: Annotated[str | None, Form()] = None,
    clip_auto_select_after_import: Annotated[str | None, Form()] = None,
    clip_auto_retry_failed: Annotated[str | None, Form()] = None,
    clip_max_transcribe_episodes: Annotated[str | None, Form()] = None,
    clip_render_engine: Annotated[str | None, Form()] = None,
    plan_mode: Annotated[str | None, Form()] = None,
    plan_mixed_strategy: Annotated[str | None, Form()] = None,
    session_action: Annotated[str | None, Form()] = None,
    save: Annotated[str | None, Form()] = None,
):
    user = db.get(User, user_id)
    if user is None:
        return HTMLResponse("用户不存在", status_code=404)
    name = (username or "").strip() or user.username
    user.username = name
    user.role = (role or "user").strip() or "user"
    user.is_active = bool(is_active)
    user.valid_until = _parse_valid_until(valid_until)
    if session_action == "revoke":
        user.token_version = (getattr(user, "token_version", 1) or 1) + 1
    if daily_plan_limit is not None and str(daily_plan_limit).strip() != "":
        user.daily_plan_limit = _parse_int(daily_plan_limit, user.daily_plan_limit)
    if daily_clip_limit is not None and str(daily_clip_limit).strip() != "":
        user.daily_clip_limit = _parse_int(daily_clip_limit, user.daily_clip_limit)
    if daily_download_limit is not None and str(daily_download_limit).strip() != "":
        user.daily_download_limit = _parse_int(
            daily_download_limit, user.daily_download_limit
        )

    # 导航栏 Tab 权限配置
    video_on = bool(download_enabled) or bool(tab_video_download)
    if (
        tabs_submitted
        or tab_video_download
        or tab_clip_edit
        or tab_content_audit
    ):
        tabs = []
        if video_on:
            tabs.append("video_download")
        if tab_clip_edit:
            tabs.append("clip_edit")
        if tab_content_audit:
            tabs.append("content_audit")
        user.enabled_tabs = ",".join(tabs)
        user.download_enabled = video_on
    else:
        user.download_enabled = video_on
        current_tabs = [
            t.strip()
            for t in str(getattr(user, "enabled_tabs", "") or "").split(",")
            if t.strip() and t.strip() != "batch_edit"
        ]
        if not current_tabs:
            current_tabs = ["video_download", "clip_edit"]
        if video_on and "video_download" not in current_tabs:
            current_tabs.append("video_download")
        elif not video_on and "video_download" in current_tabs:
            current_tabs.remove("video_download")
        # 未提交 tab 表单（旧客户端/部分保存）时保留 content_audit 开关
        if tab_content_audit and "content_audit" not in current_tabs:
            current_tabs.append("content_audit")
        user.enabled_tabs = ",".join(current_tabs)
    db.commit()

    preset = (plan_llm_preset or "").strip()
    provider, llm_model = decode_plan_llm_preset(preset)
    secret = ensure_user_secret(db, user.id)
    if deepseek_keys is not None:
        secret.deepseek_keys = deepseek_keys.strip()
    if dashscope_key is not None:
        secret.dashscope_key = dashscope_key.strip()
    secret.plan_llm_provider = provider
    secret.plan_llm_model = llm_model
    secret.plan_thinking_enabled = bool(plan_thinking_enabled)
    cached_form = getattr(request, "_form", None)
    if cached_form is not None and "plan_group_id" in cached_form:
        raw_gid = str(cached_form.get("plan_group_id") or "").strip()
        if raw_gid == "0":
            secret.plan_group_id = 0
        elif raw_gid.isdigit() and int(raw_gid) > 0:
            secret.plan_group_id = int(raw_gid)
        else:
            secret.plan_group_id = None
    elif plan_group_id is not None:
        raw_gid = str(plan_group_id).strip()
        if raw_gid == "0":
            secret.plan_group_id = 0
        elif raw_gid.isdigit() and int(raw_gid) > 0:
            secret.plan_group_id = int(raw_gid)
        else:
            secret.plan_group_id = None
    db.commit()

    # 编码/渲染设置：仅提交显式选择的值；空/未设置表示“不下发、不改动”
    clip_patch: dict[str, Any] = {}
    for key, raw in (
        ("encode_enable_gpu", encode_enable_gpu),
        ("clip_trim_ep1_continued", clip_trim_ep1_continued),
        ("clip_overlay_bake_png", clip_overlay_bake_png),
        ("clip_auto_select_after_import", clip_auto_select_after_import),
        ("clip_auto_retry_failed", clip_auto_retry_failed),
    ):
        value = _parse_tristate(raw)
        if value is not None:
            clip_patch[key] = value
    for key, raw in (
        ("encode_nvenc_preset", encode_nvenc_preset),
        ("encode_amf_preset", encode_amf_preset),
        ("encode_qsv_preset", encode_qsv_preset),
        ("encode_x264_preset", encode_x264_preset),
        ("clip_render_engine", clip_render_engine),
    ):
        text = (raw or "").strip()
        if text and text != "__unset__":
            clip_patch[key] = text
    if clip_max_transcribe_episodes is not None and str(clip_max_transcribe_episodes).strip() != "":
        try:
            ep_val = int(str(clip_max_transcribe_episodes).strip())
            if 1 <= ep_val <= 200:
                clip_patch["clip_max_transcribe_episodes"] = ep_val
        except (ValueError, TypeError):
            pass
    if clip_patch:
        patch_user_settings(db, user.id, {"clip_edit": clip_patch})
        db.commit()

    # 策划设置：策划模式与混合模式策略版本（双向同步）
    plan_patch: dict[str, Any] = {}
    p_mode = (plan_mode or "").strip().lower()
    if p_mode in ("mixed", "long", "short"):
        plan_patch["mode"] = p_mode
    strat = (plan_mixed_strategy or "").strip().lower()
    if strat in ("v1", "v2", "v3"):
        plan_patch["mixed_strategy"] = strat
    if plan_patch:
        patch_user_settings(db, user.id, {"plan": plan_patch})
        db.commit()

    return RedirectResponse(f"/admin/user/edit/{user_id}?saved=1", status_code=302)


@router.post("/users/{user_id}/revoke-session")
@router.post("/user/edit/{user_id}/revoke-session")
def user_revoke_session(
    request: Request,
    user_id: int,
    db: Db,
):
    if not _is_logged_in(request):
        return RedirectResponse("/admin/login", status_code=302)
    user = db.get(User, user_id)
    if user is None:
        return HTMLResponse("用户不存在", status_code=404)
    user.token_version = (getattr(user, "token_version", 1) or 1) + 1
    db.commit()
    referer = request.headers.get("referer") or f"/admin/user/edit/{user_id}"
    sep = "&" if "?" in referer else "?"
    return RedirectResponse(f"{referer}{sep}msg=session_revoked", status_code=302)


def _list_page(
    request: Request,
    db: Session,
    *,
    active: str,
    template: str,
    model,
    order_col,
    search_cols: list,
    q: str,
    page: int,
    row_mapper,
    extra_filters=None,
    custom_search_cond=None,
    extra_ctx: dict | None = None,
):
    stmt = select(model).options(joinedload(model.user))
    count_stmt = select(func.count(model.id))
    keyword = q.strip()
    if keyword:
        if custom_search_cond is not None:
            cond = custom_search_cond(keyword)
        else:
            like = f"%{keyword}%"
            cond = or_(*[col.like(like) for col in search_cols])
        stmt = stmt.where(cond)
        count_stmt = count_stmt.where(cond)
    if extra_filters is not None:
        stmt = extra_filters(stmt)
        count_stmt = extra_filters(count_stmt)
    total = int(db.scalar(count_stmt) or 0)
    page, total_pages, offset = _paginate(total, page)
    rows = db.scalars(
        stmt.order_by(desc(order_col)).offset(offset).limit(_PAGE_SIZE)
    ).unique().all()
    ctx = _ctx(
        request,
        active=active,
        db=db,
        rows=[row_mapper(row) for row in rows],
        q=keyword,
        page=page,
        total_pages=total_pages,
        total=total,
    )
    if extra_ctx:
        ctx.update(extra_ctx)
    return templates.TemplateResponse(request, template, ctx)


@router.get("/activity", response_class=HTMLResponse)
def activity_list(
    request: Request,
    db: Db,
    q: str = "",
    page: int = Query(default=1, ge=1),
):
    def mapper(row: UserDailyActivity) -> dict:
        username = row.user.username if row.user else f"#{row.user_id}"
        return {
            "id": row.id,
            "username": username,
            "date": _fmt_dt(row.activity_date),
            "login_at": _fmt_dt(row.login_at),
            "logout_at": _fmt_dt(row.logout_at),
            "downloaded": _drama_names_text(row, "downloaded_dramas") or "—",
            "planned": _drama_names_text(row, "planned_dramas") or "—",
            "clipped": _drama_names_text(row, "clipped_dramas") or "—",
            "plan_count": row.plan_count,
            "clip_count": row.clip_count,
        }

    return _list_page(
        request,
        db,
        active="activity",
        template="admin/activity.html",
        model=UserDailyActivity,
        order_col=UserDailyActivity.activity_date,
        search_cols=[
            UserDailyActivity.downloaded_dramas,
            UserDailyActivity.planned_dramas,
            UserDailyActivity.clipped_dramas,
        ],
        q=q,
        page=page,
        row_mapper=mapper,
    )


@router.get("/usage", response_class=HTMLResponse)
def usage_list(
    request: Request,
    db: Db,
    q: str = "",
    page: int = Query(default=1, ge=1),
    user_id: str = Query(default=""),
    start_date: str = Query(default=""),
    end_date: str = Query(default=""),
):
    parsed_user_id: int | None = None
    clean_user_id = (user_id or "").strip()
    if clean_user_id:
        try:
            parsed_user_id = int(clean_user_id)
        except (ValueError, TypeError):
            parsed_user_id = None

    def mapper(row: UsageEvent) -> dict:
        username = row.user.username if row.user else f"#{row.user_id}"
        return {
            "id": row.id,
            "username": username,
            "event": row.event,
            "success": "是" if row.success else "否",
            "meta": row.meta or "—",
            "plan_mode": _plan_mode_label(row.plan_mode),
            "plan_model": row.plan_model or "—",
            "transcribe_time": _fmt_duration_ms(row.transcribe_ms),
            "plan_time": _fmt_duration_ms(row.plan_ms),
            "render_time": _fmt_duration_ms(row.render_ms),
            "duration_time": _fmt_duration_ms(row.duration_ms),
            "duration_ms": row.duration_ms,
            "encoder": row.encoder or "—",
            "resolution": row.resolution or "—",
            "cache_ms": row.cache_ms,
            "compose_ms": row.compose_ms,
            "render_engine": normalize_render_engine_label(row.render_engine),
            "client_version": row.client_version or "—",
            "created_at": _fmt_dt(row.created_at),
        }

    def _usage_search(keyword: str):
        like = f"%{keyword}%"
        conds = [
            UsageEvent.event.like(like),
            UsageEvent.meta.like(like),
            UsageEvent.plan_mode.like(like),
            UsageEvent.plan_model.like(like),
            UsageEvent.encoder.like(like),
            UsageEvent.render_engine.like(like),
        ]
        k_lower = keyword.lower()
        if k_lower in ("v2", "v2（动态最长前缀复用与叠字预渲）", "v2引擎"):
            conds.append(UsageEvent.render_engine.in_(["v2", "current"]))
        elif k_lower in ("v1", "v1（全量独立重编/关闭前缀复用）", "v1引擎"):
            conds.append(UsageEvent.render_engine.in_(["v1", "legacy"]))
        elif k_lower in ("current",):
            conds.append(UsageEvent.render_engine.in_(["v2", "current"]))
        elif k_lower in ("legacy",):
            conds.append(UsageEvent.render_engine.in_(["v1", "legacy"]))
        elif k_lower in ("短片", "short"):
            conds.append(UsageEvent.plan_mode == "short")
        elif k_lower in ("长片", "long"):
            conds.append(UsageEvent.plan_mode == "long")
        elif k_lower in ("混合", "mixed"):
            conds.append(UsageEvent.plan_mode == "mixed")
        return or_(*conds)

    start_dt = None
    if start_date and start_date.strip():
        try:
            start_dt = datetime.strptime(start_date.strip(), "%Y-%m-%d").replace(
                hour=0, minute=0, second=0, microsecond=0
            )
        except (ValueError, TypeError):
            start_dt = None

    end_dt = None
    if end_date and end_date.strip():
        try:
            end_dt = datetime.strptime(end_date.strip(), "%Y-%m-%d").replace(
                hour=23, minute=59, second=59, microsecond=999999
            )
        except (ValueError, TypeError):
            end_dt = None

    def _usage_extra_filters(stmt):
        if parsed_user_id:
            stmt = stmt.where(UsageEvent.user_id == parsed_user_id)
        if start_dt:
            stmt = stmt.where(UsageEvent.created_at >= start_dt)
        if end_dt:
            stmt = stmt.where(UsageEvent.created_at <= end_dt)
        return stmt

    all_users = db.scalars(select(User).order_by(User.username.asc())).all()
    users_list = [{"id": u.id, "username": u.username} for u in all_users]

    extra_ctx = {
        "selected_user_id": parsed_user_id,
        "start_date": start_date.strip(),
        "end_date": end_date.strip(),
        "users_list": users_list,
    }

    return _list_page(
        request,
        db,
        active="usage",
        template="admin/usage.html",
        model=UsageEvent,
        order_col=UsageEvent.id,
        search_cols=[
            UsageEvent.event,
            UsageEvent.meta,
            UsageEvent.plan_mode,
            UsageEvent.plan_model,
            UsageEvent.encoder,
            UsageEvent.render_engine,
        ],
        q=q,
        page=page,
        row_mapper=mapper,
        extra_filters=_usage_extra_filters,
        custom_search_cond=_usage_search,
        extra_ctx=extra_ctx,
    )


@router.get("/api/table-config/{table_key}")
def get_table_config(request: Request, db: Db, table_key: str):
    if not _is_logged_in(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    key = table_key.strip()
    if not key:
        return JSONResponse({"error": "invalid table_key"}, status_code=400)
    row = db.scalar(select(AdminTableConfig).where(AdminTableConfig.table_key == key))
    if not row or not row.config_json:
        return JSONResponse({"success": True, "table_key": key, "config": None})
    try:
        config_data = json.loads(row.config_json)
    except Exception:
        config_data = None
    return JSONResponse({"success": True, "table_key": key, "config": config_data})


@router.post("/api/table-config/{table_key}")
async def save_table_config(request: Request, db: Db, table_key: str):
    if not _is_logged_in(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    key = table_key.strip()
    if not key:
        return JSONResponse({"error": "invalid table_key"}, status_code=400)
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "config must be a json object"}, status_code=400)

    config_str = json.dumps(body, ensure_ascii=False)
    row = db.scalar(select(AdminTableConfig).where(AdminTableConfig.table_key == key))
    if row:
        row.config_json = config_str
    else:
        row = AdminTableConfig(table_key=key, config_json=config_str)
        db.add(row)
    db.commit()
    return JSONResponse({"success": True, "message": "saved"})


@router.delete("/api/table-config/{table_key}")
def reset_table_config(request: Request, db: Db, table_key: str):
    if not _is_logged_in(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    key = table_key.strip()
    if not key:
        return JSONResponse({"error": "invalid table_key"}, status_code=400)
    row = db.scalar(select(AdminTableConfig).where(AdminTableConfig.table_key == key))
    if row:
        db.delete(row)
        db.commit()
    return JSONResponse({"success": True, "message": "reset"})


def _cores_text(physical: int, logical: int) -> str:
    if physical > 0 and logical > 0 and physical != logical:
        return f"{physical} 核 / {logical} 线程"
    if physical > 0:
        return f"{physical} 核"
    if logical > 0:
        return f"{logical} 线程"
    return "—"


def _ram_text(total_mb: int, available_mb: int) -> str:
    if total_mb <= 0:
        return "—"
    total_gb = total_mb / 1024.0
    if available_mb > 0:
        return f"{total_gb:.1f} GB（可用 {available_mb / 1024.0:.1f} GB）"
    return f"{total_gb:.1f} GB"


def _ip_text(ip_address: str | None, local_ip: str | None) -> str:
    pub = (ip_address or "").strip()
    loc = (local_ip or "").strip()
    if pub and loc:
        return f"{pub}（内网: {loc}）"
    if pub:
        return pub
    if loc:
        return f"内网: {loc}"
    return "—"


def _machine_to_dict(row: UserMachine | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "machine_id": getattr(row, "machine_id", "") or "—",
        "ip_address": _ip_text(getattr(row, "ip_address", None), getattr(row, "local_ip", None)),
        "os": row.os or "—",
        "hostname": row.hostname or "—",
        "cpu_name": row.cpu_name or "—",
        "cores": _cores_text(row.cpu_cores_physical, row.cpu_cores_logical),
        "ram": _ram_text(row.ram_total_mb, row.ram_available_mb),
        "gpu_summary": row.gpu_summary or "—",
        "client_version": row.client_version or "—",
        "updated_at": _fmt_dt(row.updated_at),
    }


@router.get("/machines", response_class=HTMLResponse)
def machines_list(
    request: Request,
    db: Db,
    q: str = "",
    page: int = Query(default=1, ge=1),
):
    def mapper(row: UserMachine) -> dict:
        username = row.user.username if row.user else f"#{row.user_id}"
        return {
            "id": row.id,
            "username": username,
            "ip_address": _ip_text(getattr(row, "ip_address", None), getattr(row, "local_ip", None)),
            "machine_id": getattr(row, "machine_id", "") or "—",
            "cpu_name": row.cpu_name or "—",
            "cores": _cores_text(row.cpu_cores_physical, row.cpu_cores_logical),
            "ram": _ram_text(row.ram_total_mb, row.ram_available_mb),
            "gpu_summary": row.gpu_summary or "—",
            "os": row.os or "—",
            "hostname": row.hostname or "—",
            "client_version": row.client_version or "—",
            "updated_at": _fmt_dt(row.updated_at),
        }

    return _list_page(
        request,
        db,
        active="machines",
        template="admin/machines.html",
        model=UserMachine,
        order_col=UserMachine.updated_at,
        search_cols=[
            UserMachine.machine_id,
            UserMachine.ip_address,
            UserMachine.local_ip,
            UserMachine.cpu_name,
            UserMachine.gpu_summary,
            UserMachine.os,
            UserMachine.hostname,
        ],
        q=q,
        page=page,
        row_mapper=mapper,
    )


@router.get("/jobs", response_class=HTMLResponse)
def jobs_list(
    request: Request,
    db: Db,
    q: str = "",
    page: int = Query(default=1, ge=1),
):
    def mapper(row: PlanJob) -> dict:
        username = row.user.username if row.user else f"#{row.user_id}"
        return {
            "id": row.id,
            "username": username,
            "status": row.status,
            "project_name": row.project_name or "—",
            "plan_mode": _plan_mode_label(row.plan_mode),
            "error": row.error or "—",
            "created_at": _fmt_dt(row.created_at),
            "updated_at": _fmt_dt(row.updated_at),
        }

    return _list_page(
        request,
        db,
        active="jobs",
        template="admin/jobs.html",
        model=PlanJob,
        order_col=PlanJob.created_at,
        search_cols=[
            PlanJob.id,
            PlanJob.status,
            PlanJob.project_name,
            PlanJob.plan_mode,
            PlanJob.error,
        ],
        q=q,
        page=page,
        row_mapper=mapper,
    )


@router.get("/settings", response_class=HTMLResponse)
def settings_list(
    request: Request,
    db: Db,
    q: str = "",
    page: int = Query(default=1, ge=1),
):
    def mapper(row: UserSettings) -> dict:
        username = row.user.username if row.user else f"#{row.user_id}"
        data = (row.data or "").strip() or "{}"
        preview = data if len(data) <= 120 else data[:120] + "…"
        return {
            "id": row.id,
            "username": username,
            "data": data,
            "data_preview": preview,
            "updated_at": _fmt_dt(row.updated_at),
        }

    return _list_page(
        request,
        db,
        active="settings",
        template="admin/settings.html",
        model=UserSettings,
        order_col=UserSettings.updated_at,
        search_cols=[UserSettings.data],
        q=q,
        page=page,
        row_mapper=mapper,
    )


@router.get("/api/unconfigured-users")
def get_unconfigured_users(db: Db):
    return {"users": _get_users_missing_plan_keys(db)}


_ERROR_STAGE_LABELS = {
    "transcribe": "语音识别",
    "plan": "方案策划",
    "render": "动态渲染",
    "download": "视频下载",
    "general": "通用业务",
}


@router.get("/errors", response_class=HTMLResponse)
def error_reports_list(
    request: Request,
    db: Db,
    q: str = "",
    status: str = "",
    page: int = Query(default=1, ge=1),
):
    def mapper(row: ErrorReport) -> dict:
        username = row.username or (row.user.username if row.user else "—")
        stage_label = _ERROR_STAGE_LABELS.get(row.error_stage, row.error_stage or "通用业务")
        raw = row.raw_error or ""
        preview = raw if len(raw) <= 100 else raw[:100] + "…"
        return {
            "id": row.id,
            "username": username,
            "app_version": row.app_version or "—",
            "error_stage": row.error_stage,
            "error_stage_label": stage_label,
            "drama_name": row.drama_name or "—",
            "friendly_msg": row.friendly_msg or "—",
            "raw_error": raw,
            "raw_error_preview": preview,
            "client_info": row.client_info or "—",
            "status": row.status or "pending",
            "created_at": _fmt_dt(row.created_at),
        }

    def status_filter(stmt):
        if status.strip() in ("pending", "resolved", "ignored"):
            return stmt.where(ErrorReport.status == status.strip())
        return stmt

    return _list_page(
        request,
        db,
        active="errors",
        template="admin/errors.html",
        model=ErrorReport,
        order_col=ErrorReport.created_at,
        search_cols=[
            ErrorReport.username,
            ErrorReport.drama_name,
            ErrorReport.friendly_msg,
            ErrorReport.raw_error,
            ErrorReport.error_stage,
        ],
        q=q,
        page=page,
        row_mapper=mapper,
        extra_filters=status_filter,
    )


@router.post("/errors/batch-resolve")
def error_reports_batch_resolve(
    request: Request,
    db: Db,
    q: Annotated[str, Form()] = "",
    status: Annotated[str, Form()] = "resolved",
):
    if not _is_logged_in(request):
        return RedirectResponse("/admin/login", status_code=302)

    target_status = status if status in ("resolved", "ignored") else "resolved"
    stmt = update(ErrorReport).where(ErrorReport.status == "pending")

    keyword = (q or "").strip()
    if keyword:
        like = f"%{keyword}%"
        search_cols = [
            ErrorReport.username,
            ErrorReport.drama_name,
            ErrorReport.friendly_msg,
            ErrorReport.raw_error,
            ErrorReport.error_stage,
        ]
        stmt = stmt.where(or_(*[col.like(like) for col in search_cols]))

    stmt = stmt.values(status=target_status)
    db.execute(stmt)
    db.commit()

    referer = request.headers.get("referer") or "/admin/errors"
    return RedirectResponse(referer, status_code=302)


@router.post("/errors/{report_id}/status")
def error_report_set_status(
    request: Request,
    report_id: int,
    db: Db,
    status: Annotated[str, Form()] = "resolved",
):
    if not _is_logged_in(request):
        return RedirectResponse("/admin/login", status_code=302)
    report = db.get(ErrorReport, report_id)
    if report:
        report.status = status if status in ("pending", "resolved", "ignored") else "resolved"
        db.commit()
    referer = request.headers.get("referer") or "/admin/errors"
    return RedirectResponse(referer, status_code=302)


@router.post("/errors/{report_id}/delete")
def error_report_delete(
    request: Request,
    report_id: int,
    db: Db,
):
    if not _is_logged_in(request):
        return RedirectResponse("/admin/login", status_code=302)
    report = db.get(ErrorReport, report_id)
    if report:
        db.delete(report)
        db.commit()
    referer = request.headers.get("referer") or "/admin/errors"
    return RedirectResponse(referer, status_code=302)


@router.get("/profile", response_class=HTMLResponse)
def profile_page(
    request: Request,
    db: Db,
    msg: str = "",
    error: str = "",
):
    if not _is_logged_in(request):
        return RedirectResponse("/admin/login", status_code=302)
    theme = _get_login_theme()
    return templates.TemplateResponse(
        request,
        "admin/profile.html",
        _ctx(
            request,
            active="profile",
            db=db,
            theme=theme,
            presets=LOGIN_BG_PRESETS,
            admin_username=settings.admin_username,
            msg=msg,
            error=error,
            now_str=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        ),
    )


@router.post("/profile/theme")
async def profile_theme_save(
    request: Request,
    mode: Annotated[str, Form()] = "default",
    preset_key: Annotated[str, Form()] = "default",
    custom_url: Annotated[str, Form()] = "",
    glass: Annotated[str, Form()] = "",
    bg_file: UploadFile | None = File(None),
):
    if not _is_logged_in(request):
        return RedirectResponse("/admin/login", status_code=302)

    try:
        _STATIC_DIR.mkdir(parents=True, exist_ok=True)
        has_uploaded = _UPLOADED_BG_FILE.is_file()

        if bg_file and bg_file.filename:
            ext = Path(bg_file.filename).suffix.lower()
            if ext not in (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".svg"):
                from urllib.parse import quote
                return RedirectResponse(f"/admin/profile?error={quote('仅支持上传图片格式文件 (PNG/JPG/WEBP等)')}", status_code=302)
            content = await bg_file.read()
            if not content:
                from urllib.parse import quote
                return RedirectResponse(f"/admin/profile?error={quote('上传的文件内容为空，请重新选择')}", status_code=302)
            if len(content) > 15 * 1024 * 1024:
                from urllib.parse import quote
                return RedirectResponse(f"/admin/profile?error={quote('上传文件过大，单张背景图片请控制在 15MB 以内')}", status_code=302)
            _UPLOADED_BG_FILE.write_bytes(content)
            has_uploaded = True
            mode = "upload"

        mode_clean = mode.strip().lower()
        if mode_clean not in ("preset", "url", "upload", "default"):
            mode_clean = "default"

        theme_data = {
            "mode": mode_clean,
            "preset_key": (preset_key or "default").strip(),
            "custom_url": (custom_url or "").strip(),
            "glass": glass in ("1", "true", "on"),
            "has_uploaded": has_uploaded,
        }
        _save_login_theme(theme_data)
        return RedirectResponse("/admin/profile?msg=saved", status_code=302)
    except Exception as e:
        from urllib.parse import quote
        logger.exception("保存登录封面设置失败: {}", e)
        return RedirectResponse(f"/admin/profile?error={quote('保存失败: ' + str(e))}", status_code=302)


@router.post("/profile/theme/reset-upload")
def profile_theme_reset_upload(request: Request):
    if not _is_logged_in(request):
        return RedirectResponse("/admin/login", status_code=302)
    if _UPLOADED_BG_FILE.is_file():
        try:
            _UPLOADED_BG_FILE.unlink()
        except OSError:
            pass
    theme = _get_login_theme()
    if theme.get("mode") == "upload":
        theme["mode"] = "default"
    theme["has_uploaded"] = False
    _save_login_theme(theme)
    return RedirectResponse("/admin/profile?msg=upload_deleted", status_code=302)


def _parse_signed_url_expire(url: str) -> str:
    """从 COS 预签名链接的 q-sign-time 里解析过期时间，供后台展示。"""
    if not url or "q-sign-time=" not in url:
        return ""
    try:
        from urllib.parse import parse_qs, urlparse

        query = parse_qs(urlparse(url).query)
        _, end = query.get("q-sign-time", [""])[0].split(";")
        return datetime.fromtimestamp(int(end)).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


@router.get("/version", response_class=HTMLResponse)
def admin_version_page(request: Request, db: Db):
    if not _is_logged_in(request):
        return _login_redirect(request)

    v_out = client_version_service.build_client_version_out(request)
    raw_file = client_version_service._load_version_file() or {}
    installer_name = str(raw_file.get("installer") or raw_file.get("filename") or "").strip()
    # 表单里编辑的应是 version.json 中保存的稳定值（裸链），
    # 而 v_out.download_url 是每次请求现场签发的临时链接，不能回写配置。
    raw_download_url = str(raw_file.get("download_url") or "").strip()
    signed_download_url = v_out.download_url or ""
    signed_url_expire = _parse_signed_url_expire(signed_download_url)

    version_stats: list[dict[str, Any]] = []
    try:
        rows = db.execute(
            select(
                UserMachine.client_version,
                func.count(UserMachine.id).label("machine_count"),
                func.max(UserMachine.updated_at).label("last_active"),
            )
            .where(UserMachine.client_version != "")
            .group_by(UserMachine.client_version)
            .order_by(desc("machine_count"))
        ).all()
        for r in rows:
            ver = r[0]
            count = r[1]
            last_active = r[2]
            is_blocked = False
            if v_out.min_supported:
                is_blocked = client_version_service.is_version_older(
                    ver.lstrip("vV"), v_out.min_supported.lstrip("vV")
                )
            version_stats.append(
                {
                    "version": ver,
                    "machine_count": count,
                    "last_active": last_active.strftime("%Y-%m-%d %H:%M") if last_active else "—",
                    "is_blocked": is_blocked,
                }
            )
    except Exception:
        version_stats = []

    ctx = _ctx(
        request,
        active="version",
        db=db,
        version_out=v_out,
        installer_name=installer_name,
        raw_download_url=raw_download_url,
        signed_download_url=signed_download_url,
        signed_url_expire=signed_url_expire,
        version_stats=version_stats,
    )
    return templates.TemplateResponse(
        request,
        "admin/version.html",
        ctx,
    )


@router.post("/api/version/save")
async def admin_api_version_save(request: Request, db: Db):
    if not _is_logged_in(request):
        return JSONResponse({"ok": False, "error": "未登录"}, status_code=401)
    try:
        data = await request.json()
    except Exception:
        data = {}
    latest = (data.get("latest") or "").strip()
    min_supported = (data.get("min_supported") or "").strip()
    download_url = (data.get("download_url") or "").strip()
    if download_url:
        # 防御：若粘贴了带签名的临时链接，只保留路径部分，
        # 避免把有时效的 q-signature 写进配置（服务端签名时会忽略 query，
        # 但配置里存一条过期链接会误导排查）。
        from urllib.parse import urlparse, urlunparse

        _parsed = urlparse(download_url)
        if _parsed.query or _parsed.fragment:
            download_url = urlunparse(_parsed._replace(query="", fragment=""))
    changelog = (data.get("changelog") or "").strip()
    installer = (data.get("installer") or "").strip()

    if not latest:
        return JSONResponse({"ok": False, "error": "最新版本号不能为空"}, status_code=400)
    if not min_supported:
        min_supported = latest

    saved = client_version_service.save_version_file(
        latest=latest,
        min_supported=min_supported,
        download_url=download_url,
        changelog=changelog,
        installer=installer,
    )
    return {"ok": True, "data": saved, "message": "版本配置已保存，实时生效"}


@router.get("/channels")
def channels_page(
    request: Request,
    db: Db,
    msg: str = "",
    error: str = "",
):
    from app.models import LlmChannel, LlmGroup

    channels = (
        db.query(LlmChannel)
        .order_by(LlmChannel.priority.asc(), LlmChannel.id.asc())
        .all()
    )
    groups = db.query(LlmGroup).order_by(LlmGroup.id.asc()).all()

    PROVIDER_LABELS = {
        "deepseek": "官方 DeepSeek",
        "zhipu": "智谱 GLM",
        "xiaomi": "小米 MiMo",
        "opencode_go": "OpenCode Go",
        "siliconflow": "硅基流动",
        "tongyi": "通义千问",
    }

    def _channel_to_dict(c: LlmChannel) -> dict:
        return {
            "id": c.id,
            "name": c.name,
            "provider": c.provider,
            "provider_label": PROVIDER_LABELS.get(c.provider, c.provider),
            "model_name": c.model_name,
            "api_url": c.api_url or "",
            "api_keys": c.api_keys or "",
            "thinking_enabled": bool(c.thinking_enabled),
            "priority": c.priority,
            "is_active": bool(c.is_active),
        }

    def _group_to_dict(g: LlmGroup) -> dict:
        return {
            "id": g.id,
            "name": g.name,
            "dispatch_mode": g.dispatch_mode,
            "channel_ids": g.channel_ids or "",
            "max_loops_per_channel": g.max_loops_per_channel,
            "is_default": bool(g.is_default),
        }

    channels_dict = [_channel_to_dict(c) for c in channels]
    ch_dict = {c["id"]: c for c in channels_dict}
    group_items = []
    for g in groups:
        c_ids = [
            int(x.strip())
            for x in (g.channel_ids or "").split(",")
            if x.strip().isdigit()
        ]
        assigned_chs = [ch_dict[cid] for cid in c_ids if cid in ch_dict]
        group_items.append(
            {
                "group": _group_to_dict(g),
                "channels": assigned_chs,
            }
        )

    return templates.TemplateResponse(
        request,
        "admin/llm_channels.html",
        _ctx(
            request,
            active="channels",
            db=db,
            channels=channels_dict,
            groups=group_items,
            preset_choices=list(PLAN_LLM_PRESET_CHOICES),
            msg=msg,
            error=error,
        ),
    )


@router.post("/channels/channel/save")
def channel_save(
    request: Request,
    db: Db,
    channel_id: Annotated[str | None, Form()] = None,
    name: Annotated[str, Form()] = "",
    provider: Annotated[str, Form()] = "deepseek",
    model_name: Annotated[str, Form()] = "",
    api_url: Annotated[str, Form()] = "",
    api_keys: Annotated[str, Form()] = "",
    thinking_enabled: Annotated[str | None, Form()] = None,
    priority: Annotated[int, Form()] = 1,
    is_active: Annotated[str | None, Form()] = None,
):
    from app.models import LlmChannel
    from app.services.plan_secrets import (
        normalize_plan_llm_model,
        normalize_plan_llm_provider,
    )

    c_name = (name or "").strip()
    if not c_name:
        return RedirectResponse("/admin/channels?error=渠道名称不能为空", status_code=302)

    prov = normalize_plan_llm_provider(provider)
    model = (model_name or "").strip() or normalize_plan_llm_model("", provider=prov)
    cid = int(channel_id) if channel_id and channel_id.isdigit() else 0

    if cid > 0:
        ch = db.get(LlmChannel, cid)
        if ch is None:
            return RedirectResponse("/admin/channels?error=渠道不存在", status_code=302)
    else:
        ch = LlmChannel()
        db.add(ch)

    ch.name = c_name
    ch.provider = prov
    ch.model_name = model
    ch.api_url = (api_url or "").strip()
    ch.api_keys = (api_keys or "").strip()
    ch.thinking_enabled = bool(thinking_enabled)
    ch.priority = int(priority) if priority else 1
    ch.is_active = bool(is_active)
    db.commit()
    return RedirectResponse("/admin/channels?msg=channel_saved", status_code=302)


@router.post("/channels/channel/delete/{channel_id}")
def channel_delete(
    channel_id: int,
    db: Db,
):
    from app.models import LlmChannel

    ch = db.get(LlmChannel, channel_id)
    if ch:
        db.delete(ch)
        db.commit()
    return RedirectResponse("/admin/channels?msg=channel_deleted", status_code=302)


@router.post("/channels/channel/test")
def channel_test(
    request: Request,
    provider: Annotated[str, Form()] = "deepseek",
    api_url: Annotated[str, Form()] = "",
    model_name: Annotated[str, Form()] = "",
    api_key: Annotated[str, Form()] = "",
    thinking_enabled: Annotated[str | None, Form()] = None,
):
    from app.services.plan_secrets import test_channel_connection

    success, message, elapsed_ms = test_channel_connection(
        provider=provider,
        api_url=api_url,
        model_name=model_name,
        api_key=api_key,
        thinking_enabled=bool(thinking_enabled),
    )
    return JSONResponse({"success": success, "msg": message, "elapsed_ms": elapsed_ms})


@router.post("/channels/group/save")
def group_save(
    request: Request,
    db: Db,
    group_id: Annotated[str | None, Form()] = None,
    name: Annotated[str, Form()] = "",
    dispatch_mode: Annotated[str, Form()] = "serial",
    channel_ids: Annotated[list[str] | None, Form()] = None,
    max_loops_per_channel: Annotated[int, Form()] = 2,
    is_default: Annotated[str | None, Form()] = None,
):
    from app.models import LlmGroup

    g_name = (name or "").strip()
    if not g_name:
        return RedirectResponse("/admin/channels?error=策略组名称不能为空", status_code=302)

    gid = int(group_id) if group_id and group_id.isdigit() else 0
    if gid > 0:
        grp = db.get(LlmGroup, gid)
        if grp is None:
            return RedirectResponse("/admin/channels?error=策略组不存在", status_code=302)
    else:
        grp = LlmGroup()
        db.add(grp)

    selected_cids: list[int] = []
    if channel_ids:
        for cid_str in channel_ids:
            for piece in str(cid_str).split(","):
                piece = piece.strip()
                if piece.isdigit() and int(piece) not in selected_cids:
                    selected_cids.append(int(piece))

    default_val = bool(is_default)
    if default_val:
        db.query(LlmGroup).update({LlmGroup.is_default: False})

    grp.name = g_name
    grp.dispatch_mode = "parallel" if dispatch_mode == "parallel" else "serial"
    grp.channel_ids = ",".join(str(x) for x in selected_cids)
    grp.max_loops_per_channel = max(1, min(10, int(max_loops_per_channel or 2)))
    grp.is_default = default_val
    db.commit()
    return RedirectResponse("/admin/channels?msg=group_saved", status_code=302)


@router.post("/channels/group/delete/{group_id}")
def group_delete(
    group_id: int,
    db: Db,
):
    from app.models import LlmGroup

    grp = db.get(LlmGroup, group_id)
    if grp:
        db.delete(grp)
        db.commit()
    return RedirectResponse("/admin/channels?msg=group_deleted", status_code=302)


@router.get("/invites", response_class=HTMLResponse)
def invites_page(
    request: Request,
    db: Db,
    page: int = 1,
    q: str = "",
    msg: str = "",
):
    config = get_invite_config(db)

    # 统计数据
    total_users = int(db.scalar(select(func.count(User.id))) or 0)
    users_with_code = int(
        db.scalar(
            select(func.count(User.id)).where(
                User.invite_code != "", User.invite_code.is_not(None)
            )
        )
        or 0
    )
    total_records = int(db.scalar(select(func.count(UserInviteRecord.id))) or 0)
    total_rewarded_clips = (
        int(
            db.scalar(
                select(func.coalesce(func.sum(UserInviteRecord.reward_clip_limit), 0)).where(
                    UserInviteRecord.invitee_qualified.is_(True)
                )
            )
            or 0
        )
        * 2
    )

    # 查询邀请流水
    query = select(UserInviteRecord).options(
        joinedload(UserInviteRecord.inviter),
        joinedload(UserInviteRecord.invitee),
    )
    if q.strip():
        search = f"%{q.strip()}%"
        from sqlalchemy.orm import aliased

        InviterUser = aliased(User)
        InviteeUser = aliased(User)
        query = (
            query.join(InviterUser, UserInviteRecord.inviter_id == InviterUser.id)
            .join(InviteeUser, UserInviteRecord.invitee_id == InviteeUser.id)
            .where(
                or_(
                    InviterUser.username.like(search),
                    InviteeUser.username.like(search),
                    InviterUser.invite_code.like(search),
                )
            )
        )

    count_stmt = select(func.count()).select_from(query.subquery())
    record_count = int(db.scalar(count_stmt) or 0)
    page, total_pages, offset = _paginate(record_count, page)

    records = (
        db.scalars(
            query.order_by(desc(UserInviteRecord.id))
            .offset(offset)
            .limit(_PAGE_SIZE)
        )
        .unique()
        .all()
    )

    now = datetime.now()
    items = []
    for r in records:
        raw_days = getattr(r, "valid_days", 30)
        valid_days_label = f"{raw_days} 天" if raw_days and raw_days > 0 else "永久有效"

        inviter_temp = getattr(r, "inviter_temp_reward", 0) or 0
        inviter_perm = max(0, r.reward_clip_limit - inviter_temp)
        inviter_exp = getattr(r, "inviter_expires_at", None)

        invitee_temp = getattr(r, "invitee_temp_reward", 0) or 0
        invitee_perm = max(0, r.reward_clip_limit - invitee_temp)
        invitee_exp = getattr(r, "invitee_expires_at", None)

        has_temp = (inviter_temp > 0) or (invitee_temp > 0) or (r.expires_at is not None)

        # 兼容历史迁移数据：若旧记录没有填写 inviter_temp_reward，但 expires_at 有值，则视为临时奖励
        if not has_temp and r.expires_at is not None:
            has_temp = True
            inviter_temp = r.reward_clip_limit
            inviter_perm = 0
            invitee_temp = r.reward_clip_limit
            invitee_perm = 0
            inviter_exp = r.expires_at
            invitee_exp = r.expires_at

        # 最晚临时到期时间
        valid_exp_list = [d for d in [inviter_exp, invitee_exp, r.expires_at] if d is not None]
        latest_exp = max(valid_exp_list) if valid_exp_list else None

        if not has_temp:
            status_label = "永久有效"
            status_tag = "tag-info"
            is_expired = False
            expires_at_str = "永久有效"
        else:
            is_expired = bool(latest_exp and latest_exp <= now)
            status_label = "已过期" if is_expired else "生效中"
            status_tag = "tag-off" if is_expired else "tag-ok"
            expires_at_str = latest_exp.strftime("%Y-%m-%d %H:%M:%S") if latest_exp else "永久有效"

        # 被邀请人未达标前，奖励尚未发放，展示为“待生效”
        if not bool(getattr(r, "invitee_qualified", True)):
            status_label = "待生效"
            status_tag = "tag-info"
            is_expired = False
            expires_at_str = "被邀请人剪辑未达标"

        def _fmt_reward_desc(perm: int, temp: int, exp: datetime | None) -> str:
            parts = []
            if perm > 0:
                parts.append(f"永久+{perm}")
            if temp > 0:
                exp_text = "已到期" if (exp and exp <= now) else f"临时+{temp}"
                parts.append(exp_text if (exp and exp <= now) else f"临时+{temp}({raw_days}天)")
            return " / ".join(parts) if parts else f"+{r.reward_clip_limit}"

        inviter_reward_desc = _fmt_reward_desc(inviter_perm, inviter_temp, inviter_exp)
        invitee_reward_desc = _fmt_reward_desc(invitee_perm, invitee_temp, invitee_exp)

        # 综合奖励描述
        if inviter_reward_desc == invitee_reward_desc:
            combined_reward_desc = f"双方各 {inviter_reward_desc}"
        else:
            combined_reward_desc = f"邀请人: {inviter_reward_desc}；被邀请人: {invitee_reward_desc}"

        items.append(
            {
                "id": r.id,
                "inviter_username": r.inviter.username if r.inviter else "已注销用户",
                "inviter_code": r.inviter.invite_code if r.inviter else "-",
                "invitee_username": r.invitee.username if r.invitee else "已注销用户",
                "reward_clip_limit": r.reward_clip_limit,
                "inviter_perm": inviter_perm,
                "inviter_temp": inviter_temp,
                "inviter_reward_desc": inviter_reward_desc,
                "invitee_perm": invitee_perm,
                "invitee_temp": invitee_temp,
                "invitee_reward_desc": invitee_reward_desc,
                "combined_reward_desc": combined_reward_desc,
                "valid_days": raw_days or 30,
                "valid_days_label": valid_days_label,
                "expires_at": expires_at_str,
                "status_label": status_label,
                "status_tag": status_tag,
                "is_expired": is_expired,
                "invitee_qualified": bool(getattr(r, "invitee_qualified", True)),
                "created_at": r.created_at.strftime("%Y-%m-%d %H:%M:%S")
                if r.created_at
                else "-",
            }
        )

    ctx = _ctx(
        request,
        active="invites",
        db=db,
        config=config,
        stats={
            "total_users": total_users,
            "users_with_code": users_with_code,
            "total_records": total_records,
            "total_rewarded_clips": total_rewarded_clips,
        },
        records=items,
        page=page,
        total_pages=total_pages,
        total_count=record_count,
        q=q,
        msg=msg,
    )
    return templates.TemplateResponse(request, "admin/invites.html", ctx)


@router.post("/invites/settings")
def save_invite_settings(
    db: Db,
    reward_clip_limit: Annotated[str | None, Form()] = None,
    max_rewards_per_user: Annotated[str | None, Form()] = None,
    reward_valid_days: Annotated[str | None, Form()] = None,
    max_permanent_clip_limit: Annotated[str | None, Form()] = None,
    require_invitee_clips: Annotated[str | None, Form()] = None,
    is_enabled: Annotated[str | None, Form()] = None,
):
    reward = _parse_int(reward_clip_limit, 5)
    max_rewards = _parse_int(max_rewards_per_user, 0)
    valid_days = _parse_int(reward_valid_days, 30)
    max_permanent = _parse_int(max_permanent_clip_limit, 15)
    require_clips = _parse_int(require_invitee_clips, 10)
    enabled = is_enabled == "1" or is_enabled == "true" or is_enabled == "on"
    set_invite_config(
        db,
        reward_clip_limit=reward,
        max_rewards_per_user=max_rewards,
        reward_valid_days=valid_days,
        max_permanent_clip_limit=max_permanent,
        require_invitee_clips=require_clips,
        is_enabled=enabled,
    )
    return RedirectResponse("/admin/invites?msg=settings_saved", status_code=302)



def _workbuddy_redirect(message: str = "", error: str = "") -> RedirectResponse:
    from urllib.parse import quote

    params = []
    if message:
        params.append(f"msg={quote(message)}")
    if error:
        params.append(f"error={quote(error)}")
    suffix = ("?" + "&".join(params)) if params else ""
    return RedirectResponse(f"/admin/workbuddy{suffix}", status_code=302)


@router.get("/workbuddy", response_class=HTMLResponse)
def workbuddy_page(
    request: Request,
    db: Db,
    msg: str = "",
    error: str = "",
):
    if not _is_logged_in(request):
        return _login_redirect(request)
    from app.services import workbuddy_pool

    rows = [
        workbuddy_pool.serialize_credential_for_admin(cred)
        for cred in db.scalars(
            select(WorkBuddyCredential).order_by(
                WorkBuddyCredential.priority.asc(), WorkBuddyCredential.id.asc()
            )
        ).all()
    ]
    stats = workbuddy_pool.pool_stats(db)
    status_labels = {
        "active": "可用",
        "cooldown": "冷却中",
        "expired": "已失效",
        "disabled": "已禁用",
    }
    for row in rows:
        row["status_label"] = status_labels.get(row["status"], row["status"])
        row["expires_at_text"] = _fmt_dt(row["expires_at"])
        row["refresh_expires_at_text"] = _fmt_dt(row["refresh_expires_at"])
        row["cooldown_until_text"] = _fmt_dt(row["cooldown_until"])
        row["last_used_at_text"] = _fmt_dt(row["last_used_at"])
        row["updated_at_text"] = _fmt_dt(row["updated_at"])
    return templates.TemplateResponse(
        request,
        "admin/workbuddy_creds.html",
        _ctx(
            request,
            active="workbuddy",
            db=db,
            rows=rows,
            stats=stats,
            model_name=workbuddy_pool.WORKBUDDY_MODEL,
            msg=msg,
            error=error,
        ),
    )


@router.post("/workbuddy/upload")
async def workbuddy_upload(
    request: Request,
    db: Db,
    file: UploadFile | None = File(None),
    force: Annotated[str | None, Form()] = None,
):
    if not _is_logged_in(request):
        return _login_redirect(request)
    from app.services import workbuddy_pool

    if file is None or not file.filename:
        return _workbuddy_redirect(error="请选择要上传的 WorkBuddy 凭据 JSON 文件")
    try:
        raw = await file.read()
    except Exception as exc:  # noqa: BLE001
        return _workbuddy_redirect(error=f"读取上传文件失败：{exc}")
    if not raw:
        return _workbuddy_redirect(error="上传文件为空")
    if len(raw) > 5 * 1024 * 1024:
        return _workbuddy_redirect(error="上传文件过大（最大 5MB）")
    try:
        document = json.loads(raw.decode("utf-8-sig"))
    except Exception:
        return _workbuddy_redirect(error="文件不是合法的 JSON 格式")

    try:
        result = workbuddy_pool.import_credentials(
            db, document, force=(force or "").strip().lower() in ("1", "true", "on", "y")
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("导入 WorkBuddy 凭据失败: %s", exc)
        return _workbuddy_redirect(error=f"导入失败：{exc}")

    if result.get("encrypted_detected"):
        return _workbuddy_redirect(
            error=workbuddy_pool.WB_ENCRYPTED_MESSAGE,
            message=f"新增 {result['added']} 个，更新 {result['updated']} 个，跳过 {result['skipped']} 个",
        )
    if result["added"] + result["updated"] == 0:
        return _workbuddy_redirect(
            error="未导入任何账号：" + "；".join(result["errors"][:3] or ["没有可导入的凭据"])
        )
    summary = (
        f"导入完成：新增 {result['added']} 个，更新 {result['updated']} 个，"
        f"跳过 {result['skipped']} 个"
    )
    if result["errors"]:
        summary += "；" + "；".join(result["errors"][:2])
    return _workbuddy_redirect(message=summary)


@router.post("/workbuddy/{cred_id}/toggle")
def workbuddy_toggle(
    request: Request,
    cred_id: int,
    db: Db,
    action: Annotated[str, Form()] = "enable",
):
    if not _is_logged_in(request):
        return _login_redirect(request)
    from app.services import workbuddy_pool

    cred = db.get(WorkBuddyCredential, cred_id)
    if cred is None:
        return _workbuddy_redirect(error="凭据不存在")
    active = (action or "enable").strip().lower() in ("enable", "on", "true", "1")
    workbuddy_pool.admin_set_active(db, cred, active)
    return _workbuddy_redirect(message="已启用该账号" if active else "已禁用该账号")


@router.post("/workbuddy/{cred_id}/delete")
def workbuddy_delete(
    request: Request,
    cred_id: int,
    db: Db,
):
    if not _is_logged_in(request):
        return _login_redirect(request)
    from app.services import workbuddy_pool

    cred = db.get(WorkBuddyCredential, cred_id)
    if cred is not None:
        workbuddy_pool.admin_delete(db, cred)
    return _workbuddy_redirect(message="已删除该账号凭据")


@router.post("/workbuddy/{cred_id}/refresh")
def workbuddy_refresh(
    request: Request,
    cred_id: int,
    db: Db,
):
    if not _is_logged_in(request):
        return _login_redirect(request)
    from app.services import workbuddy_pool

    cred = db.get(WorkBuddyCredential, cred_id)
    if cred is None:
        return _workbuddy_redirect(error="凭据不存在")
    try:
        workbuddy_pool.admin_refresh(db, cred)
    except workbuddy_pool.WorkBuddyPoolError as exc:
        cred.last_error = str(exc)[:1000]
        db.commit()
        return _workbuddy_redirect(error=f"刷新失败：{exc}")
    return _workbuddy_redirect(message="Token 刷新成功")


@router.post("/workbuddy/{cred_id}/test")
def workbuddy_test(
    request: Request,
    cred_id: int,
    db: Db,
):
    if not _is_logged_in(request):
        return _login_redirect(request)
    from app.services import workbuddy_pool

    cred = db.get(WorkBuddyCredential, cred_id)
    if cred is None:
        return _workbuddy_redirect(error="凭据不存在")
    success, message, elapsed = workbuddy_pool.test_connection(db, cred)
    if success:
        return _workbuddy_redirect(message=f"连通性测试通过（{elapsed}ms）：{message}")
    return _workbuddy_redirect(error=f"连通性测试失败：{message}")


@router.post("/workbuddy/clear-cooldown")
def workbuddy_clear_cooldown(
    request: Request,
    db: Db,
):
    if not _is_logged_in(request):
        return _login_redirect(request)
    from app.services import workbuddy_pool

    rows = db.scalars(
        select(WorkBuddyCredential).where(
            WorkBuddyCredential.status.in_(
                [workbuddy_pool.STATUS_COOLDOWN, workbuddy_pool.STATUS_EXPIRED]
            )
        )
    ).all()
    count = 0
    for cred in rows:
        if not cred.is_active:
            continue
        cred.status = workbuddy_pool.STATUS_ACTIVE
        cred.cooldown_until = None
        cred.last_error = ""
        count += 1
    db.commit()
    return _workbuddy_redirect(message=f"已恢复 {count} 个账号到可用池")


def setup_admin(app: Starlette):
    """挂载手写后台，并处理未登录跳转。"""

    @app.middleware("http")
    async def _admin_guard(request: Request, call_next):
        path = request.url.path
        if path.startswith("/admin") and not path.startswith("/admin/login"):
            if not request.session.get("admin"):
                if path.startswith("/admin/api/"):
                    return JSONResponse({"error": "unauthorized"}, status_code=401)
                return _login_redirect(request)
        return await call_next(request)

    app.add_middleware(SessionMiddleware, secret_key=settings.jwt_secret)
    app.include_router(router)
    if _STATIC_DIR.is_dir():
        app.mount(
            "/static/admin",
            StaticFiles(directory=str(_STATIC_DIR)),
            name="admin-static",
        )
    return router
