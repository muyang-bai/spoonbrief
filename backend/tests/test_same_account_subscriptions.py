"""Same-account subscription API.

The website and the App must read and write one hb_users subscription list.
An AiLifeOS uid or external_id is not enough.

Run from backend/:

    python tests/test_same_account_subscriptions.py
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import time
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

_DB = "/tmp/spoonbrief-same-account-test.db"
os.environ["DATABASE_URL"] = "sqlite:///" + _DB
os.environ["USE_SQLITE"] = "true"
os.environ["SECRET_KEY"] = "test-secret-key-same-account"
os.environ["ENABLE_LOCAL_SCHEDULER"] = "false"
os.environ["INTEGRATION_HMAC_SECRET"] = "test-integration-hmac"
os.environ["JWT_EXPIRE_MINUTES"] = "60"

for _suffix in ("", "-wal", "-shm"):
    try:
        os.remove(_DB + _suffix)
    except FileNotFoundError:
        pass

from fastapi.testclient import TestClient  # noqa: E402

import app.models  # noqa: E402,F401
from app.database import Base, SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.models.ailifeos_link import AilifeosLink  # noqa: E402
from app.models.email_address import EmailAddress  # noqa: E402
from app.models.prompt_template import PromptTemplate  # noqa: E402
from app.models.subscription import Subscription  # noqa: E402
from app.models.user import User, UserRole  # noqa: E402
from app.utils.security import hash_password  # noqa: E402

SECRET = os.environ["INTEGRATION_HMAC_SECRET"]
OWNER = {"email": "owner@example.com", "nickname": "OwnerNick", "password": "Ownerpass1"}
OTHER = {"email": "other@example.com", "nickname": "OtherNick", "password": "Otherpass1"}
DISABLED = {"email": "disabled@example.com", "nickname": "DisabledNick", "password": "Disabled1a"}
QUOTA = {"email": "quota@example.com", "nickname": "QuotaNick", "password": "Quotapass1"}

client: TestClient
owner_id = 0
other_id = 0
platform_template_id = 0
private_template_id = 0


def sign(method: str, path: str, body: bytes) -> dict:
    stamp = str(int(time.time()))
    nonce = uuid.uuid4().hex
    digest = hashlib.sha256(body).hexdigest()
    canonical = f"{method.upper()}\n{path}\n{stamp}\n{nonce}\n{digest}"
    signature = hmac.new(SECRET.encode(), canonical.encode(), hashlib.sha256).hexdigest()
    return {"X-Timestamp": stamp, "X-Nonce": nonce, "X-Signature": signature}


def signed(method: str, path: str, payload=None, token: str | None = None, headers=None):
    raw = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode()
    signed_path = path.split("?", 1)[0]
    head = sign(method, signed_path, raw)
    if payload is not None:
        head["Content-Type"] = "application/json"
    if token:
        head["Authorization"] = "Bearer " + token
    if headers:
        head.update(headers)
    return client.request(method, path, content=raw, headers=head)


def login(account: str, password: str) -> str:
    res = client.post("/api/v1/auth/login", json={"account": account, "password": password})
    assert res.status_code == 200, res.text
    return res.json()["access_token"]


def auth(token: str) -> dict:
    return {"Authorization": "Bearer " + token}


def detail_code(res) -> str | None:
    body = res.json().get("detail")
    if isinstance(body, dict):
        return body.get("code")
    return None


def sample_sub(**extra):
    payload = {
        "name": "考研政策",
        "category_id": "科技",
        "keywords": "集成电路，专业扩招",
        "time_window": "3d",
        "cron_expr": "0 9 * * *",
        "timezone": "Asia/Shanghai",
        "ai_analysis": False,
        "monthly_quota": 12,
        "novelty_policy": "skip",
        "digest_window_days": 5,
        "skip_notice": False,
    }
    payload.update(extra)
    return payload


def setUpModule():
    global client, owner_id, other_id, platform_template_id, private_template_id
    url = get_settings().database_url_resolved
    if not url.startswith("sqlite"):
        raise RuntimeError("refusing to run subscription tests against " + url)
    if get_settings().enable_local_scheduler:
        raise RuntimeError("local scheduler must stay off during tests")
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    try:
        def add_user(spec, active=True):
            row = User(
                email=spec["email"],
                nickname=spec["nickname"],
                password_hash=hash_password(spec["password"]),
                role=UserRole.USER,
                is_active=active,
            )
            db.add(row)
            db.flush()
            return row

        owner = add_user(OWNER)
        other = add_user(OTHER)
        add_user(DISABLED, active=False)
        add_user(QUOTA)
        db.add(EmailAddress(user_id=owner.id, email=owner.email, is_primary=True, is_verified=True))
        db.add(EmailAddress(user_id=owner.id, email="extra@example.com", is_primary=False, is_verified=False))
        db.add(EmailAddress(user_id=other.id, email=other.email, is_primary=True, is_verified=True))
        platform = PromptTemplate(
            name="官方分析", system_prompt="平台", user_prompt_template="{content}",
            is_platform=True, is_active=True,
        )
        private = PromptTemplate(
            name="别人的模板", system_prompt="私有", user_prompt_template="{content}",
            is_platform=False, is_open_source=False, is_active=True, owner_id=other.id,
        )
        db.add(platform)
        db.add(private)
        db.flush()
        db.add(AilifeosLink(user_id=owner.id, ailifeos_uid="uid-owner", sync_enabled=True))
        db.add(AilifeosLink(user_id=other.id, ailifeos_uid="uid-other", sync_enabled=True))
        db.commit()
        owner_id = owner.id
        other_id = other.id
        platform_template_id = platform.id
        private_template_id = private.id
    finally:
        db.close()
    client = TestClient(app)
    client.__enter__()


def tearDownModule():
    client.__exit__(None, None, None)
    engine.dispose()
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(_DB + suffix)
        except FileNotFoundError:
            pass


class SameAccountSubscriptionTests(unittest.TestCase):
    def setUp(self):
        db = SessionLocal()
        try:
            db.query(Subscription).delete()
            db.commit()
        finally:
            db.close()

    def test_website_login_creates_and_reads_its_own_row(self):
        token = login(OWNER["email"], OWNER["password"])
        created = client.post("/api/v1/subscriptions/", json=sample_sub(name="网页订阅"), headers=auth(token))
        self.assertEqual(created.status_code, 201, created.text)
        body = created.json()
        self.assertEqual(body["user_id"], owner_id)
        self.assertEqual(body["keywords"], "集成电路，专业扩招")
        self.assertEqual(body["novelty_policy"], "skip")
        self.assertEqual(body["monthly_quota"], 12)
        self.assertNotIn("ok", body)

        listed = client.get("/api/v1/subscriptions/", headers=auth(token))
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertIsInstance(listed.json(), list)
        self.assertIn(body["id"], [row["id"] for row in listed.json()])

        read = client.get(f"/api/v1/subscriptions/{body['id']}", headers=auth(token))
        self.assertEqual(read.status_code, 200, read.text)
        self.assertEqual(read.json()["name"], "网页订阅")

        changed = client.put(
            f"/api/v1/subscriptions/{body['id']}",
            json={"name": "网页已改"},
            headers=auth(token),
        )
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual(changed.json()["name"], "网页已改")
        self.assertEqual(changed.json()["keywords"], body["keywords"])

    def test_other_account_cannot_read_or_update(self):
        owner = login(OWNER["email"], OWNER["password"])
        other = login(OTHER["nickname"], OTHER["password"])
        created = client.post("/api/v1/subscriptions/", json=sample_sub(name="仅本人"), headers=auth(owner))
        sub_id = created.json()["id"]
        hidden = client.get(f"/api/v1/subscriptions/{sub_id}", headers=auth(other))
        self.assertEqual(hidden.status_code, 404, hidden.text)
        blocked = client.put(
            f"/api/v1/subscriptions/{sub_id}",
            json={"name": "被改掉"},
            headers=auth(other),
        )
        self.assertEqual(blocked.status_code, 404, blocked.text)
        again = client.get(f"/api/v1/subscriptions/{sub_id}", headers=auth(owner))
        self.assertEqual(again.json()["name"], "仅本人")
        anonymous = client.get(f"/api/v1/subscriptions/{sub_id}")
        self.assertEqual(anonymous.status_code, 401)

    def test_loose_link_cannot_list_subscriptions(self):
        res = signed(
            "GET",
            f"/api/v1/internal/subscriptions?uid=uid-owner&external_id={owner_id}",
        )
        self.assertEqual(res.status_code, 401, res.text)
        self.assertEqual(detail_code(res), "ACCOUNT_PROOF_REQUIRED")
        self.assertNotIn("尚未关联", res.text)

    def test_password_query_is_ignored(self):
        res = signed(
            "GET",
            "/api/v1/internal/subscriptions?account=owner@example.com&password=Ownerpass1",
        )
        self.assertEqual(res.status_code, 401, res.text)
        self.assertEqual(detail_code(res), "ACCOUNT_PROOF_REQUIRED")

    def test_app_password_writes_the_website_row(self):
        before = self._link_count()
        token = login(OWNER["email"], OWNER["password"])
        cached = client.get("/api/v1/subscriptions/", headers=auth(token))
        self.assertEqual(cached.status_code, 200, cached.text)
        self.assertEqual(cached.json(), [])
        created = signed("POST", "/api/v1/internal/subscriptions", {
            **sample_sub(name="App 写入", prompt_template_id=platform_template_id),
            "account": OWNER["nickname"],
            "password": OWNER["password"],
            "uid": "uid-owner",
            "external_id": owner_id,
            "user_id": other_id,
            "recipient": "someone-else@example.com",
        })
        self.assertEqual(created.status_code, 200, created.text)
        item = created.json()["data"]["item"]
        account = created.json()["data"]["account"]
        self.assertEqual(item["user_id"], owner_id)
        self.assertEqual(item["name"], "App 写入")
        self.assertEqual(item["prompt_template_id"], platform_template_id)
        self.assertEqual(account["id"], owner_id)
        self.assertEqual(account["delivery_emails"], [OWNER["email"]])
        self.assertNotIn(OWNER["password"], created.text)
        self.assertEqual(self._link_count(), before)
        self.assertFalse(self._email_exists("someone-else@example.com"))

        web_list = client.get("/api/v1/subscriptions/", headers=auth(token))
        self.assertIn(item["id"], [row["id"] for row in web_list.json()])
        web = client.get(f"/api/v1/subscriptions/{item['id']}", headers=auth(token))
        self.assertEqual(web.status_code, 200, web.text)
        self.assertEqual(web.json()["keywords"], item["keywords"])
        self.assertEqual(web.json()["time_window"], "3d")
        self.assertEqual(web.json()["monthly_quota"], 12)

    def test_website_write_is_visible_to_the_app_after_cache(self):
        token = login(OWNER["email"], OWNER["password"])
        first = client.get("/api/v1/subscriptions/", headers=auth(token))
        self.assertEqual(first.status_code, 200, first.text)
        created = client.post("/api/v1/subscriptions/", json=sample_sub(name="网页后写"), headers=auth(token))
        sub_id = created.json()["id"]
        listed = signed(
            "GET",
            "/api/v1/internal/subscriptions",
            headers={"X-Account": OWNER["email"], "X-Account-Password": OWNER["password"]},
        )
        self.assertEqual(listed.status_code, 200, listed.text)
        ids = [row["id"] for row in listed.json()["data"]["items"]]
        self.assertIn(sub_id, ids)
        names = [row["name"] for row in listed.json()["data"]["templates"]]
        self.assertIn("官方分析", names)
        self.assertNotIn("别人的模板", names)
        read = signed(
            "GET",
            f"/api/v1/internal/subscriptions/{sub_id}",
            token=token,
        )
        self.assertEqual(read.status_code, 200, read.text)
        self.assertEqual(read.json()["data"]["item"]["name"], "网页后写")
        self.assertEqual(read.json()["data"]["account"]["delivery_emails"], [OWNER["email"]])

    def test_login_token_and_verify_token_are_the_same_account(self):
        token = login(OWNER["email"], OWNER["password"])
        verified = signed("POST", "/api/v1/internal/accounts/verify", {
            "email": OWNER["email"],
            "password": OWNER["password"],
        })
        self.assertTrue(verified.json()["ok"], verified.text)
        issued = verified.json()["data"]["access_token"]
        self.assertEqual(verified.json()["data"]["token_type"], "bearer")
        created = client.post("/api/v1/subscriptions/", json=sample_sub(name="两边都能看见"), headers=auth(token))
        self.assertEqual(created.status_code, 201, created.text)
        via_login = signed("GET", "/api/v1/internal/subscriptions", token=token)
        via_verify = signed("GET", "/api/v1/internal/subscriptions", token=issued)
        self.assertEqual(
            [row["id"] for row in via_login.json()["data"]["items"]],
            [row["id"] for row in via_verify.json()["data"]["items"]],
        )

    def test_conflicting_proofs_do_not_write(self):
        owner = login(OWNER["email"], OWNER["password"])
        created = client.post("/api/v1/subscriptions/", json=sample_sub(name="保持原样"), headers=auth(owner))
        sub_id = created.json()["id"]
        mismatch = signed("PUT", "/api/v1/internal/subscriptions", {
            "id": sub_id,
            "name": "不该写上",
            "account": OTHER["email"],
            "password": OTHER["password"],
            "external_id": owner_id,
        })
        self.assertEqual(mismatch.status_code, 409, mismatch.text)
        self.assertEqual(detail_code(mismatch), "ACCOUNT_MISMATCH")
        token_and_password = signed("PUT", "/api/v1/internal/subscriptions", {
            "id": sub_id,
            "name": "也不该写上",
            "account": OTHER["email"],
            "password": OTHER["password"],
        }, token=owner)
        self.assertEqual(token_and_password.status_code, 409, token_and_password.text)
        bad_token = signed("POST", "/api/v1/internal/subscriptions", {
            **sample_sub(name="坏令牌"),
            "account": OWNER["email"],
            "password": OWNER["password"],
        }, token="not-a-token")
        self.assertEqual(bad_token.status_code, 401, bad_token.text)
        self.assertEqual(detail_code(bad_token), "INVALID_TOKEN")
        linked_uid = signed("POST", "/api/v1/internal/subscriptions", {
            **sample_sub(name="错绑"),
            "password": OWNER["password"],
            "email": OWNER["email"],
            "uid": "uid-other",
        })
        self.assertEqual(linked_uid.status_code, 409, linked_uid.text)
        self.assertEqual(detail_code(linked_uid), "ACCOUNT_MISMATCH")
        again = client.get(f"/api/v1/subscriptions/{sub_id}", headers=auth(owner))
        self.assertEqual(again.json()["name"], "保持原样")

    def test_update_conflict_and_then_same_record(self):
        token = login(OWNER["email"], OWNER["password"])
        created = client.post("/api/v1/subscriptions/", json=sample_sub(name="待合并"), headers=auth(token))
        sub_id = created.json()["id"]
        stale = signed("PUT", "/api/v1/internal/subscriptions", {
            "id": sub_id,
            "name": "App 草稿",
            "keywords": "新关键词",
            "account": OWNER["email"],
            "password": OWNER["password"],
            "expected": {"name": "已经不是这个名字"},
        })
        self.assertEqual(stale.status_code, 409, stale.text)
        self.assertIn("请先刷新", stale.text)
        saved = signed("PUT", "/api/v1/internal/subscriptions", {
            "id": sub_id,
            "name": "App 草稿",
            "keywords": "新关键词",
            "account": OWNER["email"],
            "password": OWNER["password"],
            "expected": {"name": "待合并", "keywords": "集成电路，专业扩招"},
        })
        self.assertEqual(saved.status_code, 200, saved.text)
        web = client.get(f"/api/v1/subscriptions/{sub_id}", headers=auth(token))
        self.assertEqual(web.json()["name"], "App 草稿")
        self.assertEqual(web.json()["keywords"], "新关键词")
        self.assertEqual(web.json()["time_window"], "3d")

    def test_other_account_gets_not_found_on_the_app_route(self):
        token = login(OWNER["email"], OWNER["password"])
        created = client.post("/api/v1/subscriptions/", json=sample_sub(name="别人看不见"), headers=auth(token))
        sub_id = created.json()["id"]
        res = signed("GET", f"/api/v1/internal/subscriptions/{sub_id}", headers={
            "X-Account": OTHER["email"],
            "X-Account-Password": OTHER["password"],
        })
        self.assertEqual(res.status_code, 404, res.text)
        updated = signed("PUT", "/api/v1/internal/subscriptions", {
            "id": sub_id,
            "name": "改了",
            "account": OTHER["nickname"],
            "password": OTHER["password"],
        })
        self.assertEqual(updated.status_code, 404, updated.text)
        string_id = signed("PUT", "/api/v1/internal/subscriptions", {
            "id": str(sub_id),
            "name": "字符串编号",
            "account": OWNER["email"],
            "password": OWNER["password"],
        })
        self.assertEqual(string_id.status_code, 400, string_id.text)

    def test_validation_quota_and_disabled_account(self):
        bad = signed("POST", "/api/v1/internal/subscriptions", {
            "name": "坏时间",
            "cron_expr": "not cron",
            "account": OWNER["email"],
            "password": OWNER["password"],
        })
        self.assertEqual(bad.status_code, 400, bad.text)
        foreign = signed("POST", "/api/v1/internal/subscriptions", {
            **sample_sub(name="无权模板", prompt_template_id=private_template_id),
            "account": OWNER["email"],
            "password": OWNER["password"],
        })
        self.assertEqual(foreign.status_code, 400, foreign.text)
        token = login(QUOTA["email"], QUOTA["password"])
        for index in range(3):
            res = client.post("/api/v1/subscriptions/", json=sample_sub(name=f"配额{index}"), headers=auth(token))
            self.assertEqual(res.status_code, 201, res.text)
        overflow = signed("POST", "/api/v1/internal/subscriptions", {
            **sample_sub(name="第四个"),
            "account": QUOTA["email"],
            "password": QUOTA["password"],
        })
        self.assertEqual(overflow.status_code, 400, overflow.text)
        self.assertIn("3", overflow.text)
        disabled = signed("GET", "/api/v1/internal/subscriptions", headers={
            "X-Account": DISABLED["email"],
            "X-Account-Password": DISABLED["password"],
        })
        self.assertEqual(disabled.status_code, 403, disabled.text)
        self.assertEqual(detail_code(disabled), "ACCOUNT_DISABLED")
        verified = signed("POST", "/api/v1/internal/accounts/verify", {
            "email": DISABLED["email"],
            "password": DISABLED["password"],
        })
        self.assertFalse(verified.json()["ok"])
        self.assertNotIn("access_token", verified.text)

    def test_hmac_and_body_errors(self):
        missing = client.get("/api/v1/internal/subscriptions")
        self.assertEqual(missing.status_code, 401, missing.text)
        raw = b"{}"
        head = sign("POST", "/api/v1/internal/subscriptions", raw)
        head["X-Signature"] = "0" * 64
        head["Content-Type"] = "application/json"
        bad_sig = client.post("/api/v1/internal/subscriptions", content=raw, headers=head)
        self.assertEqual(bad_sig.status_code, 401, bad_sig.text)
        replay = sign("GET", "/api/v1/internal/subscriptions", b"")
        replay["X-Account"] = OWNER["email"]
        replay["X-Account-Password"] = OWNER["password"]
        first = client.get("/api/v1/internal/subscriptions", headers=replay)
        second = client.get("/api/v1/internal/subscriptions", headers=replay)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 401, second.text)
        junk = sign("POST", "/api/v1/internal/subscriptions", b"not-json")
        junk["Content-Type"] = "application/json"
        parsed = client.post("/api/v1/internal/subscriptions", content=b"not-json", headers=junk)
        self.assertEqual(parsed.status_code, 400, parsed.text)

    def test_matching_link_still_uses_the_verified_user(self):
        created = signed("POST", "/api/v1/internal/subscriptions", {
            **sample_sub(name="核对通过"),
            "account": OWNER["email"],
            "password": OWNER["password"],
            "uid": "uid-owner",
            "external_id": str(owner_id),
        })
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(created.json()["data"]["item"]["user_id"], owner_id)
        wrong_password = signed("POST", "/api/v1/internal/subscriptions", {
            **sample_sub(name="密码错"),
            "account": OWNER["email"],
            "password": "Wrongpass1",
            "uid": "uid-owner",
            "external_id": owner_id,
        })
        self.assertEqual(wrong_password.status_code, 401, wrong_password.text)
        self.assertEqual(detail_code(wrong_password), "INVALID_CREDENTIALS")

    def _link_count(self) -> int:
        db = SessionLocal()
        try:
            return db.query(AilifeosLink).count()
        finally:
            db.close()

    def _email_exists(self, email: str) -> bool:
        db = SessionLocal()
        try:
            return db.query(EmailAddress).filter(EmailAddress.email == email).count() > 0
        finally:
            db.close()

    def test_rows_stay_on_the_subscription_table(self):
        token = login(OWNER["email"], OWNER["password"])
        created = client.post("/api/v1/subscriptions/", json=sample_sub(name="表内记录"), headers=auth(token))
        sub_id = created.json()["id"]
        db = SessionLocal()
        try:
            row = db.get(Subscription, sub_id)
            self.assertIsNotNone(row)
            self.assertEqual(row.user_id, owner_id)
            self.assertEqual(row.name, "表内记录")
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
