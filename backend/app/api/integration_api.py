"""一勺热点接收 AiLifeOS 的统一画像与事件（HMAC 服务间鉴权）。

- POST /api/v1/internal/profile/sync  {uid, profile, profile_version}
- POST /api/v1/hooks/ailifeos        {event_id, type, uid, data...}

订阅读写（/internal/subscriptions）必须再证明是网页上的同一个 hb_users 账号。
证明是登录令牌，或与 /api/v1/auth/login 相同的账号和密码。
AiLifeOS uid、external_id 不能单独授权，也不再据此创建第二个账号。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import Column, DateTime, Integer, String, Text, text
from sqlalchemy.orm import Session

from app.database import Base, get_db

router = APIRouter(prefix="/api/v1", tags=["integration"])

_SEEN: dict[str, float] = {}


class UnifiedProfile(Base):
    __tablename__ = "hb_unified_profiles"

    user_id = Column(Integer, primary_key=True)
    ailifeos_uid = Column(String(64), nullable=True, index=True)
    payload = Column(Text, nullable=False, default="{}")
    version = Column(Integer, nullable=False, default=0)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


async def verify_integration(request: Request) -> bool:
    secret = os.getenv("INTEGRATION_HMAC_SECRET") or os.getenv("HOTBRIEF_HMAC_SECRET") or ""
    if not secret:
        raise HTTPException(status_code=503, detail="integration secret not configured")
    headers = request.headers
    timestamp = headers.get("x-timestamp")
    nonce = headers.get("x-nonce")
    signature = headers.get("x-signature", "")
    if not timestamp or not nonce or not signature:
        raise HTTPException(status_code=401, detail="missing signature headers")
    try:
        ts = int(timestamp)
    except ValueError:
        raise HTTPException(status_code=401, detail="bad timestamp")
    if abs(time.time() - ts) > 300:
        raise HTTPException(status_code=401, detail="signature expired")
    body = await request.body()
    canonical = f"{request.method.upper()}\n{request.url.path}\n{timestamp}\n{nonce}\n{_sha(body)}"
    expected = hmac.new(secret.encode(), canonical.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise HTTPException(status_code=401, detail="bad signature")
    now = time.time()
    for key, seen in list(_SEEN.items()):
        if now - seen > 600:
            _SEEN.pop(key, None)
    if nonce in _SEEN:
        raise HTTPException(status_code=401, detail="nonce replay")
    _SEEN[nonce] = now
    return True


def _link_user(db: Session, uid: str | None, email: str | None) -> int | None:
    """按邮箱或已存映射找到一勺热点用户 id。"""
    if email:
        row = db.execute(text("SELECT id FROM hb_users WHERE email=:email LIMIT 1"), {"email": email}).first()
        if row:
            return int(row[0])
    if uid:
        row = db.execute(
            text("SELECT user_id FROM ailifeos_links WHERE ailifeos_uid=:uid LIMIT 1"), {"uid": uid}
        ).first()
        if row:
            return int(row[0])
    return None


@router.post("/internal/profile/sync")
async def profile_sync(request: Request, db: Session = Depends(get_db), _: bool = Depends(verify_integration)):
    body = await request.json()
    uid = str(body.get("uid") or "")
    profile = body.get("profile") or {}
    version = int(body.get("profile_version") or 0)
    email = str((profile.get("email") if isinstance(profile, dict) else "") or "")
    user_id = _link_user(db, uid, email)
    if user_id is None:
        return {"ok": False, "error": {"code": "UNLINKED", "message": "没有匹配的一勺热点账号。"}}

    row = db.query(UnifiedProfile).filter(UnifiedProfile.user_id == user_id).first()
    if row is None:
        row = UnifiedProfile(user_id=user_id, ailifeos_uid=uid or None, payload="{}", version=0)
        db.add(row)
    row.payload = json.dumps(profile, ensure_ascii=False)
    row.version = version
    row.ailifeos_uid = uid or row.ailifeos_uid
    link = db.execute(text("SELECT 1 FROM ailifeos_links WHERE user_id=:id"), {"id": user_id}).first()
    if link:
        db.execute(
            text("UPDATE ailifeos_links SET ailifeos_uid=:uid, sync_enabled=1, updated_at=NOW() WHERE user_id=:id"),
            {"uid": uid, "id": user_id},
        )
    else:
        db.execute(
            text("INSERT INTO ailifeos_links(user_id, ailifeos_uid, sync_enabled, updated_at) VALUES(:id,:uid,1,NOW())"),
            {"id": user_id, "uid": uid},
        )
    db.commit()
    return {"ok": True, "data": {"user_id": user_id, "profile_version": version}}


@router.post("/hooks/ailifeos")
async def hooks(request: Request, db: Session = Depends(get_db), _: bool = Depends(verify_integration)):
    body = await request.json()
    uid = str(body.get("uid") or "")
    kind = str(body.get("type") or "")
    data = body.get("data") or {}
    tier = str((data.get("tier") if isinstance(data, dict) else "") or "")
    if uid and tier:
        db.execute(
            text("UPDATE ailifeos_links SET tier=:tier, updated_at=NOW() WHERE ailifeos_uid=:uid"),
            {"tier": tier, "uid": uid},
        )
        db.commit()
    return {"ok": True, "accepted": kind}


# ---------- 订阅（与网站同一 hb_users、同一 subscriptions 表） ----------
def _uid_user(db: Session, uid: str | None, email: str | None) -> int | None:
    if uid:
        row = db.execute(text("SELECT user_id FROM ailifeos_links WHERE ailifeos_uid=:uid LIMIT 1"), {"uid": uid}).first()
        if row:
            return int(row[0])
    if email:
        row = db.execute(text("SELECT id FROM hb_users WHERE email=:email LIMIT 1"), {"email": email}).first()
        if row:
            return int(row[0])
    return None


def _mobile_owner(db, uid, external_id=None):
    # Reports still resolve through the historical gateway link.
    # Subscription routes do not use this; they require the website account itself.
    user_id = _uid_user(db, uid, None) if uid else None
    # external_id is asserted only by the HMAC-authenticated gateway from its own integration_links.
    # This supports established AiLifeOS links whose reverse profile-sync link has not been created.
    if external_id is not None:
        if not str(external_id).isdigit() or int(external_id) <= 0 or not uid:
            raise HTTPException(409, "账号关联编号无效")
        if user_id is not None and user_id != int(external_id):
            raise HTTPException(409, "两端账号关联不一致，请重新关联")
        user_id = int(external_id)
    if user_id is None:
        raise HTTPException(409, "尚未关联一勺热点账号，请先使用已关联账号登录")
    from app.models.user import User
    user = db.get(User, user_id)
    if not user or not user.is_active:
        raise HTTPException(403, "账号不可用")
    return user


def _proof_error(status_code: int, code: str, message: str):
    raise HTTPException(status_code, detail={"code": code, "message": message})


def _claim(request: Request, body: dict | None, key: str):
    if isinstance(body, dict) and body.get(key) not in (None, ""):
        return body.get(key)
    value = request.query_params.get(key)
    if value not in (None, ""):
        return value
    return None


def _link_row(db: Session, sql: str, params: dict):
    """Read ailifeos_links when it exists. A missing table does not authorize anyone."""
    from sqlalchemy.exc import SQLAlchemyError
    try:
        return db.execute(text(sql), params).first()
    except SQLAlchemyError:
        db.rollback()
        return None


def _presented_password(request: Request, body: dict | None) -> tuple[str, str | None]:
    """Account text plus password. Password None means the caller did not send one."""
    account = ""
    password = None
    if isinstance(body, dict):
        account = str(body.get("account") or body.get("email") or "").strip()
        if "password" in body and body.get("password") is not None:
            password = str(body.get("password"))
    if not account:
        account = (request.headers.get("x-account") or "").strip()
    if password is None and "x-account-password" in request.headers:
        password = str(request.headers.get("x-account-password") or "")
    return account, password


def _user_by_password(db: Session, account: str, password: str):
    from app.models.user import User
    from app.utils.security import verify_password
    if not account or not password:
        return None
    user = db.query(User).filter((User.email == account) | (User.nickname == account)).first()
    if user is None or not verify_password(password, user.password_hash):
        return None
    return user


def _same_account(request: Request, db: Session, body: dict | None = None):
    """Approve only the website hb_users identity.

    Bearer token from /api/v1/auth/login, or account + password checked the same way.
    uid and external_id never select the account. When they are sent, they must
    agree with the verified user; this route does not insert a link row.
    A token and a password sent together must resolve to the same user.
    """
    from app.models.user import User
    from app.utils.security import decode_access_token

    account, password = _presented_password(request, body)
    auth = request.headers.get("authorization") or ""
    user = None
    if auth.lower().startswith("bearer "):
        payload = decode_access_token(auth[7:].strip())
        if not payload or payload.get("sub") is None:
            _proof_error(401, "INVALID_TOKEN", "登录已失效，请重新登录")
        try:
            user_id = int(payload.get("sub"))
        except (TypeError, ValueError):
            _proof_error(401, "INVALID_TOKEN", "登录已失效，请重新登录")
        user = db.get(User, user_id)
        if user is None:
            _proof_error(401, "INVALID_TOKEN", "登录已失效，请重新登录")
        if account or password is not None:
            other = _user_by_password(db, account, password or "")
            if other is None or other.id != user.id:
                _proof_error(409, "ACCOUNT_MISMATCH", "登录凭证与账号密码不是同一个账号")
    else:
        if not account or password is None or password == "":
            _proof_error(401, "ACCOUNT_PROOF_REQUIRED", "请先登录网页所用的同一个账号")
        user = _user_by_password(db, account, password)
        if user is None:
            _proof_error(401, "INVALID_CREDENTIALS", "账号或密码错误")
    if user is None:
        _proof_error(401, "ACCOUNT_PROOF_REQUIRED", "请先登录网页所用的同一个账号")
    if not user.is_active:
        _proof_error(403, "ACCOUNT_DISABLED", "账号已被禁用")

    external_id = _claim(request, body, "external_id")
    if external_id is not None:
        if not str(external_id).isdigit() or int(external_id) != user.id:
            _proof_error(409, "ACCOUNT_MISMATCH", "验证的账号与声明的账号不是同一个")
    uid = _claim(request, body, "uid")
    if uid is not None:
        linked = _link_row(
            db,
            "SELECT user_id FROM ailifeos_links WHERE ailifeos_uid=:uid LIMIT 1",
            {"uid": str(uid)},
        )
        if linked is not None and int(linked[0]) != user.id:
            _proof_error(409, "ACCOUNT_MISMATCH", "验证的账号与声明的账号不是同一个")
        own = _link_row(
            db,
            "SELECT ailifeos_uid FROM ailifeos_links WHERE user_id=:id",
            {"id": user.id},
        )
        if own is not None and own[0] and str(own[0]) != str(uid):
            _proof_error(409, "ACCOUNT_MISMATCH", "验证的账号与声明的账号不是同一个")
    return user


def _account_view(db: Session, user) -> dict:
    from app.services.recipients import delivery_emails
    return {
        "id": user.id,
        "email": user.email,
        "nickname": user.nickname,
        "delivery_emails": delivery_emails(db, user),
    }


def _mobile_sub(row):
    from app.schemas.subscription import SubscriptionOut
    return SubscriptionOut.model_validate(row).model_dump(mode="json")


async def _json_object(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "请求体需要是 JSON 对象")
    if not isinstance(body, dict):
        raise HTTPException(400, "请求体需要是 JSON 对象")
    return body


@router.get("/internal/subscriptions")
async def list_subscriptions(request: Request, db: Session = Depends(get_db), _: bool = Depends(verify_integration)):
    """列出这个网页账号自己的订阅。查询串里的密码不会被接受。"""
    from app.models.subscription import Subscription
    from app.models.prompt_template import PromptTemplate
    from app.services.prompt_engine import template_accessible
    user = _same_account(request, db, None)
    rows = db.query(Subscription).filter(Subscription.user_id == user.id).order_by(Subscription.id.desc()).all()
    templates = [{"id": t.id, "name": t.name} for t in db.query(PromptTemplate).all() if template_accessible(t, user.id)]
    return {"ok": True, "data": {"items": [_mobile_sub(r) for r in rows], "templates": templates, "account": _account_view(db, user)}}


@router.get("/internal/subscriptions/{sub_id}")
async def read_subscription(sub_id: int, request: Request, db: Session = Depends(get_db), _: bool = Depends(verify_integration)):
    from app.models.subscription import Subscription
    user = _same_account(request, db, None)
    row = db.query(Subscription).filter(Subscription.id == sub_id, Subscription.user_id == user.id).first()
    if row is None:
        raise HTTPException(404, "订阅不存在")
    return {"ok": True, "data": {"item": _mobile_sub(row), "account": _account_view(db, user)}}


async def _mobile_save(request, db, creating):
    from app.models.subscription import Subscription
    from app.schemas.subscription import SubscriptionCreate, SubscriptionUpdate
    from app.api import subscriptions as web
    from pydantic import ValidationError
    body = await _json_object(request)
    user = _same_account(request, db, body)
    fields = SubscriptionCreate.model_fields if creating else SubscriptionUpdate.model_fields
    patch = {k: v for k, v in body.items() if k in fields}
    try:
        if creating:
            patch.pop("is_active", None)
            row = await web.create_subscription(SubscriptionCreate(**patch), user, db)
        else:
            sid = body.get("id")
            if not isinstance(sid, int) or isinstance(sid, bool):
                raise HTTPException(400, "缺少有效订阅编号")
            row = db.query(Subscription).filter(Subscription.id == sid, Subscription.user_id == user.id).first()
            if row is None:
                raise HTTPException(404, "订阅不存在")
            expected = body.get("expected") or {}
            if not isinstance(expected, dict):
                raise HTTPException(400, "订阅版本格式错误")
            if any(k in expected and getattr(row, k) != expected[k] for k in patch):
                raise HTTPException(409, "网页上的订阅已变化，请先刷新再合并修改；本次草稿未保存")
            row = await web.update_subscription(sid, SubscriptionUpdate(**patch), user, db)
    except HTTPException:
        db.rollback()
        raise
    except ValidationError:
        db.rollback()
        raise HTTPException(400, "订阅字段无效，请检查名称、时间窗和发送时间")
    return {"ok": True, "data": {"item": _mobile_sub(row), "account": _account_view(db, user)}}


@router.post("/internal/subscriptions")
async def create_subscription(request: Request, db: Session = Depends(get_db), _: bool = Depends(verify_integration)):
    """新建订阅。字段与网页新建订阅相同，写入当前验证通过的账号。"""
    return await _mobile_save(request, db, True)


@router.put("/internal/subscriptions")
async def update_subscription(request: Request, db: Session = Depends(get_db), _: bool = Depends(verify_integration)):
    """更新订阅。可带 expected，网页上对应字段已变化时整次不保存。"""
    return await _mobile_save(request, db, False)


def _report_row(row, detail=False):
    from bs4 import BeautifulSoup
    from datetime import timezone
    def plain(value):
        soup = BeautifulSoup(value or "", "html.parser")
        for node in soup(["script", "style", "head"]):
            node.decompose()
        return soup.get_text("\n", strip=True)
    published = row.sent_at or row.created_at
    stamp = published.replace(tzinfo=timezone.utc) if published.tzinfo is None else published
    out = {"report_id": str(row.id), "title": row.subject or "订阅简报", "created_at": int(stamp.timestamp() * 1000), "summary": "已生成的订阅简报，点开查看完整分析。"}
    if detail:
        try:
            decision = json.loads(row.decision_json or "{}")
        except (ValueError, TypeError):
            decision = {}
        try:
            news = json.loads(row.raw_news_json or "[]")
        except (ValueError, TypeError):
            news = []
        decision = decision if isinstance(decision, dict) else {}
        news = news if isinstance(news, list) else []
        quality = decision.get("_quality") or {}
        quality = quality if isinstance(quality, dict) else {}
        fresh = decision.get("_freshness") or {}
        fresh = fresh if isinstance(fresh, dict) else {}
        out.update(body=plain(row.ai_analysis_html), sources=[{k: str(n.get(k) or "") for k in ("title", "source", "link", "published")} for n in news if isinstance(n, dict)], quality=quality, freshness=fresh, analyst=quality.get("template_name") or "历史报告未记录分析师名称")
    return out


@router.get("/internal/reports")
async def mobile_reports(request: Request, db: Session = Depends(get_db), _: bool = Depends(verify_integration)):
    from app.models.report import Report
    from sqlalchemy import func
    user = _mobile_owner(db, request.query_params.get("uid"), request.query_params.get("external_id"))
    try:
        offset = max(0, int(request.query_params.get("offset", "0")))
    except ValueError:
        raise HTTPException(400, "分页无效")
    rows = db.query(Report).filter(Report.user_id == user.id, Report.status == "sent").order_by(func.coalesce(Report.sent_at, Report.created_at).desc(), Report.id.desc()).offset(offset).limit(51).all()
    return {"ok": True, "data": {"linked": True, "reason": "ok" if rows else "empty", "briefs": [_report_row(r) for r in rows[:50]], "nextOffset": offset + 50 if len(rows) > 50 else None}}


@router.get("/internal/reports/{report_id}")
async def mobile_report(report_id: int, request: Request, db: Session = Depends(get_db), _: bool = Depends(verify_integration)):
    from app.models.report import Report
    user = _mobile_owner(db, request.query_params.get("uid"), request.query_params.get("external_id"))
    row = db.query(Report).filter(Report.user_id == user.id, Report.id == report_id, Report.status == "sent").first()
    if row is None:
        raise HTTPException(404, "这份简报不存在或当前账号无权读取")
    return {"ok": True, "data": {"report": _report_row(row, True)}}


# ---------- 账号密码校验（供 AiLifeOS 复用同一套账号信息） ----------
@router.post("/internal/accounts/verify")
async def verify_account(request: Request, db: Session = Depends(get_db), _: bool = Depends(verify_integration)):
    body = await request.json()
    email = str(body.get("email") or "").strip().lower()
    password = str(body.get("password") or "")
    if not email or not password:
        return {"ok": False, "error": {"code": "INVALID_ARGUMENT", "message": "需要邮箱和密码。"}}
    from app.models.user import User
    from app.utils.security import verify_password
    user = db.query(User).filter(User.email == email).first()
    if user is None or not verify_password(password, user.password_hash):
        return {"ok": False, "error": {"code": "INVALID_CREDENTIALS", "message": "邮箱或密码不正确。"}}
    if not user.is_active:
        return {"ok": False, "error": {"code": "ACCOUNT_DISABLED", "message": "账号已停用。"}}
    user.last_login_at = __import__("datetime").datetime.utcnow()
    db.commit()
    from app.utils.security import create_access_token
    role = getattr(user.role, "value", user.role)
    token = create_access_token({"sub": str(user.id), "role": role})
    return {"ok": True, "data": {
        "id": user.id,
        "email": user.email,
        "nickname": user.nickname,
        "role": role,
        "access_token": token,
        "token_type": "bearer",
    }}
