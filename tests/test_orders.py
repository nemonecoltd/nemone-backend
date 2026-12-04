"""전자책 주문·결제 — 금액 대조, 멱등·동시 승인, 일시/확정 오류, 환불·권한 회수, 열람 시각 기록, 복구·웹훅, 관리자 인증.
**임시 로컬 DB(포트 5544)에서만** 실행한다(맛매치 .env는 운영 DB를 가리킨다). 토스는 가짜로 대체한다.
  DB_HOST=127.0.0.1 DB_PORT=5544 DB_NAME=matmatch_test DB_USER=matmatch DB_PASSWORD= PYTHONPATH=. python tests/test_orders.py"""
import os
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
assert os.getenv("DB_PORT") == "5544", "임시 DB(5544)에서만 실행한다"
os.environ["ADMIN_SECRET_KEY"] = "adm-test"
os.environ.pop("ORDERS_RECOVERY", None)

from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402

import deps  # noqa: E402
import main  # noqa: E402
import orders_api as oa  # noqa: E402
import toss_client  # noqa: E402
from toss_client import TossError  # noqa: E402

ENG = main.engine
ALERTS: list = []
oa.alert = lambda m: ALERTS.append(m)          # 텔레그램으로 나가지 않게
FULL = "civilization:full"
H = {"x-admin-secret": "adm-test"}


class FakeToss:
    """토스 API 대역 — 호출 기록과 응답·오류를 시험에서 정한다."""
    def __init__(self):
        self.calls, self.confirm_error, self.confirm_override, self.delay = [], None, None, 0.0
        self.payments, self.by_order, self.cancel_error = {}, {}, None

    def confirm_payment(self, pk, oid, amount, idempotency_key=None):
        self.calls.append(("confirm", pk, oid, amount, idempotency_key))
        time.sleep(self.delay)
        if self.confirm_error:
            raise self.confirm_error
        r = {"status": "DONE", "orderId": oid, "totalAmount": amount, "paymentKey": pk, "method": "카드",
             "approvedAt": datetime.now(timezone.utc).isoformat(), "receipt": {"url": "https://receipt.test/" + oid}}
        r.update(self.confirm_override or {})
        self.payments[pk] = r
        return r

    def get_payment(self, pk):
        self.calls.append(("get_payment", pk))
        return self.payments.get(pk)

    def get_payment_by_order(self, oid):
        self.calls.append(("by_order", oid))
        return self.by_order.get(oid)

    def cancel_payment(self, pk, reason, idempotency_key):
        self.calls.append(("cancel", pk, reason, idempotency_key))
        if self.cancel_error:
            raise self.cancel_error
        return {"status": "CANCELED"}

    def n(self, kind):
        return sum(1 for c in self.calls if c[0] == kind)


def install(fake: FakeToss):
    for name in ("confirm_payment", "get_payment", "get_payment_by_order", "cancel_payment"):
        setattr(toss_client, name, getattr(fake, name))


def reset():
    ALERTS.clear()
    with ENG.begin() as c:
        c.execute(text("DELETE FROM orders"))
        c.execute(text("DELETE FROM entitlements"))
        c.execute(text("UPDATE products SET price = 12900, active = TRUE WHERE id = 'civilization:full'"))
    os.environ.pop("ORDERS_RECOVERY", None)
    main.app.dependency_overrides.pop(deps.verify_supabase_user, None)


def as_user(uid="u1"):
    main.app.dependency_overrides[deps.verify_supabase_user] = lambda: {"id": uid, "email": f"{uid}@test.com"}


def make_order(uid="u1", product=FULL):
    return oa.create_order(ENG, uid, product)


def row(sql, **p):
    with ENG.connect() as c:
        return c.execute(text(sql), p).mappings().first()


def expect(code, fn, *a, **k):
    try:
        fn(*a, **k)
    except HTTPException as e:
        assert e.status_code == code, (e.status_code, e.detail)
        return e
    raise AssertionError(f"HTTPException {code}이 나야 한다")


# ── 스키마·시드 ─────────────────────────────────────────────────────────────
def test_schema_and_seed():
    reset()
    full = row("SELECT price, active FROM products WHERE id = 'civilization:full'")
    assert (full["price"], full["active"]) == (12900, True)
    parts = [r for r in ENG.connect().execute(text("SELECT id, active FROM products WHERE kind = 'part'")).mappings()]
    assert len(parts) == 4 and not any(p["active"] for p in parts)             # 부별 상품은 비활성(판매 안 함)
    cols = {r[0] for r in ENG.connect().execute(text("SELECT column_name FROM information_schema.columns WHERE table_name = 'entitlements'"))}
    assert {"order_id", "first_accessed_at"} <= cols
    oa.init_schema(ENG)                                                        # 멱등 — 다시 불러도 오류·중복 없음
    assert row("SELECT count(*) AS n FROM products WHERE id = 'civilization:full'")["n"] == 1


# ── 주문 생성 ───────────────────────────────────────────────────────────────
def test_create_order_price_is_server_side_and_resumable():
    reset()
    o = make_order()
    assert o["amount"] == 12900 and o["product_id"] == FULL and o["customer_key"] == "u1" and o["order_id"].startswith("book-")
    assert len(o["order_id"]) <= 64
    assert make_order()["order_id"] == o["order_id"]                           # 결제창을 닫았다 돌아오면 같은 주문으로 이어진다
    assert row("SELECT count(*) AS n FROM orders")["n"] == 1
    with ENG.begin() as c:
        c.execute(text("UPDATE products SET price = 9900 WHERE id = 'civilization:full'"))
    o2 = make_order()
    assert o2["amount"] == 9900 and o2["order_id"] != o["order_id"]            # 가격이 바뀌면 옛 주문은 닫고 새로 만든다
    assert row("SELECT status FROM orders WHERE id = :i", i=o["order_id"])["status"] == "expired"


def test_create_order_guards():
    reset()
    expect(404, make_order, "u1", "civilization:nope")
    expect(400, make_order, "u1", "civilization:p2")                           # 비활성 상품(부별)은 거부
    with ENG.begin() as c:
        c.execute(text("INSERT INTO entitlements (user_id, product_id, source) VALUES ('u2', :p, 'manual')"), {"p": FULL})
    expect(409, make_order, "u2", FULL)                                        # 이미 보유
    with ENG.begin() as c:
        c.execute(text("UPDATE products SET active = FALSE WHERE id = 'civilization:full'"))
    expect(400, make_order, "u1", FULL)
    reset()


def test_create_order_requires_login_and_rate_limit():
    reset()
    cl = TestClient(main.app)
    assert cl.post("/orders", json={"product_id": FULL}).status_code == 401    # 비로그인
    as_user("u-rate")
    oa._rate.clear()
    codes = [cl.post("/orders", json={"product_id": FULL}).status_code for _ in range(oa.ORDER_RATE_PER_MIN + 2)]
    assert codes[:oa.ORDER_RATE_PER_MIN] == [200] * oa.ORDER_RATE_PER_MIN and codes[-1] == 429
    oa._rate.clear()
    reset()


def test_order_allowlist_restricts_accounts():
    reset(); cl = TestClient(main.app); oa._rate.clear()
    os.environ["ORDERS_ALLOW_EMAILS"] = "Owner@Test.com, review@test.com"
    try:
        main.app.dependency_overrides[deps.verify_supabase_user] = lambda: {"id": "u-x", "email": "stranger@test.com"}
        assert cl.post("/orders", json={"product_id": FULL}).status_code == 403            # 허용 목록 밖 → 주문 불가
        assert row("SELECT count(*) AS n FROM orders")["n"] == 0
        main.app.dependency_overrides[deps.verify_supabase_user] = lambda: {"id": "u-o", "email": "owner@test.com"}
        assert cl.post("/orders", json={"product_id": FULL}).status_code == 200            # 대소문자 무시, 목록 안 → 가능
    finally:
        os.environ.pop("ORDERS_ALLOW_EMAILS", None)
    main.app.dependency_overrides[deps.verify_supabase_user] = lambda: {"id": "u-x", "email": "stranger@test.com"}
    assert cl.post("/orders", json={"product_id": FULL}).status_code == 200                # 환경변수가 비면 제한 없음(정식 오픈)
    oa._rate.clear(); reset()


# ── 결제 승인(confirm) ──────────────────────────────────────────────────────
def test_confirm_amount_mismatch_rejected_without_calling_toss():
    reset(); t = FakeToss(); install(t)
    o = make_order()
    expect(400, oa.confirm_order, ENG, "u1", o["order_id"], "pk1", 100)        # 변조된 금액
    assert t.n("confirm") == 0
    assert row("SELECT status FROM orders WHERE id = :i", i=o["order_id"])["status"] == "pending"
    assert row("SELECT count(*) AS n FROM entitlements")["n"] == 0
    assert any("금액 불일치" in a for a in ALERTS)


def test_confirm_success_grants_entitlement_and_is_idempotent():
    reset(); t = FakeToss(); install(t)
    o = make_order()
    r = oa.confirm_order(ENG, "u1", o["order_id"], "pk-ok", 12900)
    assert r["status"] == "paid" and not r["already"] and r["receipt_url"].endswith(o["order_id"])
    od = row("SELECT * FROM orders WHERE id = :i", i=o["order_id"])
    assert od["status"] == "paid" and od["payment_key"] == "pk-ok" and od["method"] == "카드" and od["approved_at"] and od["raw_result"]["totalAmount"] == 12900
    en = row("SELECT * FROM entitlements WHERE user_id = 'u1'")
    assert en["product_id"] == FULL and en["source"] == "purchase" and en["order_id"] == o["order_id"] and en["first_accessed_at"] is None
    assert t.calls[0][3] == 12900 and t.calls[0][4] == f"confirm-{o['order_id']}"          # 서버 금액·멱등 키로 토스 호출
    again = oa.confirm_order(ENG, "u1", o["order_id"], "pk-ok", 12900)
    assert again["already"] is True and t.n("confirm") == 1                    # 두 번째는 토스를 부르지 않는다
    assert row("SELECT count(*) AS n FROM entitlements")["n"] == 1


def test_confirm_concurrent_calls_grant_once():
    reset(); t = FakeToss(); t.delay = 0.6; install(t)
    o = make_order()
    out, busy, errs = [], [], []

    def go():
        try:
            out.append(oa.confirm_order(ENG, "u1", o["order_id"], "pk-race", 12900))
        except HTTPException as e:
            (busy if e.status_code == 409 else errs).append(e)               # 선점하지 못한 호출은 409(확인 중)
        except Exception as e:  # noqa: BLE001
            errs.append(e)
    th = [threading.Thread(target=go) for _ in range(4)]
    [x.start() for x in th]; [x.join() for x in th]
    assert not errs and t.n("confirm") == 1                                    # 토스 승인은 한 번
    assert len(out) >= 1 and sum(1 for r in out if not r["already"]) == 1 and len(out) + len(busy) == 4
    assert row("SELECT count(*) AS n FROM entitlements")["n"] == 1
    assert oa.confirm_order(ENG, "u1", o["order_id"], "pk-race", 12900)["already"] is True      # 다시 부르면 이미 결제됨


def test_confirm_takes_over_stale_confirming():
    reset(); t = FakeToss(); install(t)
    o = make_order()
    with ENG.begin() as c:                                                     # 선점한 호출이 죽어 confirming으로 남은 상태
        c.execute(text("UPDATE orders SET status = 'confirming', updated_at = NOW() WHERE id = :i"), {"i": o["order_id"]})
    expect(409, oa.confirm_order, ENG, "u1", o["order_id"], "pk", 12900)       # 방금 선점된 건 건드리지 않는다
    assert t.n("confirm") == 0
    with ENG.begin() as c:
        c.execute(text("UPDATE orders SET updated_at = NOW() - INTERVAL '2 minutes' WHERE id = :i"), {"i": o["order_id"]})
    assert oa.confirm_order(ENG, "u1", o["order_id"], "pk", 12900)["status"] == "paid"      # 30초 넘게 멈춘 건 다시 잡는다


def test_confirm_other_users_order_is_404():
    reset(); t = FakeToss(); install(t)
    o = make_order("u1")
    expect(404, oa.confirm_order, ENG, "u-other", o["order_id"], "pk", 12900)
    assert t.n("confirm") == 0


def test_confirm_definitive_rejection_marks_failed():
    reset(); t = FakeToss(); install(t)
    t.confirm_error = TossError("거절", status_code=400, detail={"code": "REJECT_CARD_COMPANY", "message": "카드사 거절"})
    o = make_order()
    expect(402, oa.confirm_order, ENG, "u1", o["order_id"], "pk", 12900)
    assert row("SELECT status FROM orders WHERE id = :i", i=o["order_id"])["status"] == "failed"
    assert row("SELECT count(*) AS n FROM entitlements")["n"] == 0
    expect(409, oa.confirm_order, ENG, "u1", o["order_id"], "pk", 12900)       # 끝난 주문 — 새로 주문해야 한다
    assert make_order()["order_id"] != o["order_id"]


def test_confirm_transient_error_stays_retryable():
    reset(); t = FakeToss(); install(t)
    t.confirm_error = TossError("서버 오류", status_code=500)
    o = make_order()
    expect(503, oa.confirm_order, ENG, "u1", o["order_id"], "pk", 12900)
    assert row("SELECT status FROM orders WHERE id = :i", i=o["order_id"])["status"] == "pending"      # 재시도 가능
    t.confirm_error = TossError("연결 실패", status_code=0)
    expect(503, oa.confirm_order, ENG, "u1", o["order_id"], "pk", 12900)
    t.confirm_error = None
    assert oa.confirm_order(ENG, "u1", o["order_id"], "pk", 12900)["status"] == "paid"                 # 같은 주문으로 성공


def test_confirm_already_processed_reflects_via_lookup():
    reset(); t = FakeToss(); install(t)
    o = make_order()
    t.payments["pk-dup"] = {"status": "DONE", "orderId": o["order_id"], "totalAmount": 12900, "paymentKey": "pk-dup", "method": "카드"}
    t.confirm_error = TossError("이미 처리", status_code=400, detail={"code": "ALREADY_PROCESSED_PAYMENT"})
    r = oa.confirm_order(ENG, "u1", o["order_id"], "pk-dup", 12900)
    assert r["status"] == "paid" and row("SELECT count(*) AS n FROM entitlements")["n"] == 1


def test_confirm_suspicious_toss_response_does_not_grant():
    reset(); t = FakeToss(); install(t)
    o = make_order()
    t.confirm_override = {"totalAmount": 100}                                  # 토스 응답 금액이 서버 금액과 다르면 권한을 주지 않는다
    expect(502, oa.confirm_order, ENG, "u1", o["order_id"], "pk", 12900)
    assert row("SELECT count(*) AS n FROM entitlements")["n"] == 0
    assert any("승인 응답 이상" in a for a in ALERTS)


def test_confirm_endpoint_uses_login_user():
    reset(); t = FakeToss(); install(t)
    o = make_order("u-api")
    cl = TestClient(main.app)
    assert cl.post("/orders/confirm", json={"payment_key": "pk", "order_id": o["order_id"], "amount": 12900}).status_code == 401
    as_user("u-api")
    assert cl.post("/orders/confirm", json={"payment_key": "pk", "order_id": o["order_id"], "amount": 12900}).json()["status"] == "paid"
    assert [r["status"] for r in cl.get("/orders/me").json()] == ["paid"]


# ── 환불 ────────────────────────────────────────────────────────────────────
def _paid(uid="u1", pk="pk-r"):
    t = FakeToss(); install(t)
    o = make_order(uid)
    oa.confirm_order(ENG, uid, o["order_id"], pk, 12900)
    return t, o["order_id"]


def test_refund_revokes_only_that_orders_entitlement():
    reset(); t, oid = _paid()
    with ENG.begin() as c:
        c.execute(text("INSERT INTO entitlements (user_id, product_id, source) VALUES ('u1', 'civilization:p2', 'manual')"))   # 수동 부여(order_id 없음)
    r = oa.refund_order(ENG, oid, "단순 변심", admin="a", toss=t)
    assert r["status"] == "refunded" and t.calls[-1][0] == "cancel" and t.calls[-1][3] == f"refund-{oid}"
    od = row("SELECT status, refund_amount, refunded_at FROM orders WHERE id = :i", i=oid)
    assert od["status"] == "refunded" and od["refund_amount"] == 12900 and od["refunded_at"]
    assert [r["product_id"] for r in ENG.connect().execute(text("SELECT product_id FROM entitlements WHERE user_id = 'u1'")).mappings()] == ["civilization:p2"]
    assert oa.refund_order(ENG, oid, "", toss=t)["already"] is True            # 두 번째는 토스를 다시 부르지 않는다
    assert t.n("cancel") == 1


def test_refund_policy_warnings_require_force():
    reset(); t, oid = _paid()
    with ENG.begin() as c:
        c.execute(text("UPDATE entitlements SET first_accessed_at = NOW() WHERE order_id = :i"), {"i": oid})
    e = expect(409, oa.refund_order, ENG, oid, "", toss=t)
    assert "열람" in e.detail["warnings"][0] and t.n("cancel") == 0
    assert oa.refund_order(ENG, oid, "고객 배려", toss=t, force=True)["warnings"]          # 관리자가 판단해 강행
    reset(); t, oid = _paid()
    with ENG.begin() as c:
        c.execute(text("UPDATE orders SET approved_at = NOW() - INTERVAL '8 days' WHERE id = :i"), {"i": oid})
    e = expect(409, oa.refund_order, ENG, oid, "", toss=t)
    assert "7일" in e.detail["warnings"][0]


def test_refund_already_canceled_at_toss_is_treated_as_success():
    reset(); t, oid = _paid()
    t.cancel_error = TossError("이미 취소", status_code=400, detail={"code": "ALREADY_CANCELED_PAYMENT"})
    assert oa.refund_order(ENG, oid, "", toss=t)["status"] == "refunded"
    t2, oid2 = _paid("u9", "pk-x")
    t2.cancel_error = TossError("거절", status_code=400, detail={"code": "NOT_CANCELABLE_AMOUNT"})
    expect(502, oa.refund_order, ENG, oid2, "", toss=t2)
    assert row("SELECT status FROM orders WHERE id = :i", i=oid2)["status"] == "paid"                 # 실패하면 상태·권한 유지
    assert row("SELECT count(*) AS n FROM entitlements WHERE user_id = 'u9'")["n"] == 1


# ── 고객 환불 ───────────────────────────────────────────────────────────────
def test_user_refund_flow_and_rebuy():
    reset(); t, oid = _paid("u-r", "pk-u")
    as_user("u-r"); cl = TestClient(main.app); oa._rate.clear()
    lst = cl.get("/orders/me").json()
    assert lst[0]["refundable"] is True and lst[0]["accessed"] is False                 # 결제 직후·미열람 → 환불 가능
    as_user("u-other")
    assert cl.post(f"/orders/{oid}/refund").status_code == 404                           # 남의 주문은 못 건드린다
    as_user("u-r")
    assert cl.post(f"/orders/{oid}/refund").json()["status"] == "refunded"
    assert row("SELECT count(*) AS n FROM entitlements WHERE user_id = 'u-r'")["n"] == 0  # 권한 회수
    assert cl.get("/orders/me").json()[0]["refundable"] is False
    assert cl.post(f"/orders/{oid}/refund").json()["status"] == "refunded"                # 두 번 눌러도 안전
    again = oa.create_order(ENG, "u-r", FULL)                                             # 환불 뒤 다시 구매 가능
    assert again["order_id"] != oid
    oa._rate.clear(); reset()


def test_user_refund_denied_after_access_or_after_7_days():
    reset(); t, oid = _paid("u-d", "pk-d")
    as_user("u-d"); cl = TestClient(main.app); oa._rate.clear()
    with ENG.begin() as c:
        c.execute(text("UPDATE entitlements SET first_accessed_at = NOW() WHERE order_id = :i"), {"i": oid})
    assert cl.get("/orders/me").json()[0]["refundable"] is False and cl.get("/orders/me").json()[0]["accessed"] is True
    r = cl.post(f"/orders/{oid}/refund")
    assert r.status_code == 409 and "문의" in r.json()["detail"] and t.n("cancel") == 0     # 열람했으면 자동 환불 안 함
    reset(); t, oid = _paid("u-d", "pk-d2"); as_user("u-d"); oa._rate.clear()
    with ENG.begin() as c:
        c.execute(text("UPDATE orders SET approved_at = NOW() - INTERVAL '8 days' WHERE id = :i"), {"i": oid})
    assert cl.post(f"/orders/{oid}/refund").status_code == 409 and t.n("cancel") == 0       # 7일 지나면 안 함
    assert cl.get("/orders/me").json()[0]["refundable"] is False
    assert row("SELECT count(*) AS n FROM entitlements WHERE user_id = 'u-d'")["n"] == 1      # 권한 유지
    oa._rate.clear(); reset()


# ── 열람 시각 기록 ──────────────────────────────────────────────────────────
def test_first_access_recorded_once_and_only_for_paid_chapters():
    reset(); _paid()
    as_user("u1")
    cl = TestClient(main.app)

    def access(ch):
        return cl.post("/library/access", json={"book": "civilization", "chapter": ch})
    assert access("p2c06").json() == {"ok": True, "first_access": True}
    t1 = row("SELECT first_accessed_at FROM entitlements WHERE user_id = 'u1'")["first_accessed_at"]
    assert t1 is not None
    time.sleep(0.05)
    assert access("p3c11").json()["first_access"] is False                      # 덮어쓰지 않는다
    assert row("SELECT first_accessed_at FROM entitlements WHERE user_id = 'u1'")["first_accessed_at"] == t1
    reset(); _paid(); as_user("u1")
    assert access("prologue").json()["first_access"] is False and access("p1c03").json()["first_access"] is False   # 무료 구간은 열람 개시가 아니다
    assert row("SELECT first_accessed_at FROM entitlements WHERE user_id = 'u1'")["first_accessed_at"] is None
    assert access("epilogue").json()["first_access"] is True                    # 에필로그는 유료


def test_library_access_denied_without_entitlement():
    reset(); as_user("u-none")
    cl = TestClient(main.app)
    assert cl.post("/library/access", json={"book": "civilization", "chapter": "p2c06"}).status_code == 403
    main.app.dependency_overrides.pop(deps.verify_supabase_user, None)
    assert cl.post("/library/access", json={"book": "civilization", "chapter": "p2c06"}).status_code == 401


# ── 복구·웹훅 ───────────────────────────────────────────────────────────────
def _age(oid, seconds):
    with ENG.begin() as c:
        c.execute(text("UPDATE orders SET created_at = NOW() - make_interval(secs => :s) WHERE id = :i"), {"s": seconds, "i": oid})


def test_recovery_confirms_in_progress_and_reflects_done():
    reset(); t = FakeToss(); install(t)
    a, b = make_order("u1"), make_order("u2")
    c_ = make_order("u3")
    _age(a["order_id"], 300); _age(b["order_id"], 300)                         # c는 막 만든 주문(1분 미만) — 건드리지 않는다
    t.by_order[a["order_id"]] = {"status": "IN_PROGRESS", "paymentKey": "pk-a", "totalAmount": 12900}
    t.by_order[b["order_id"]] = {"status": "DONE", "paymentKey": "pk-b", "orderId": b["order_id"], "totalAmount": 12900, "method": "카드"}
    assert oa.run_recovery(toss=t) == {"checked": 0, "confirmed": 0, "reflected": 0, "expired": 0, "errors": 0}      # ORDERS_RECOVERY 없으면 no-op
    out = oa.run_recovery(toss=t, force=True)
    assert out["checked"] == 2 and out["confirmed"] == 1 and out["reflected"] == 1 and out["errors"] == 0
    assert row("SELECT status FROM orders WHERE id = :i", i=a["order_id"])["status"] == "paid"
    assert row("SELECT status FROM orders WHERE id = :i", i=b["order_id"])["status"] == "paid"
    assert row("SELECT status FROM orders WHERE id = :i", i=c_["order_id"])["status"] == "pending"
    assert t.n("confirm") == 1                                                  # IN_PROGRESS 한 건만 승인 대행
    assert row("SELECT count(*) AS n FROM entitlements WHERE order_id IN (:a, :b)", a=a["order_id"], b=b["order_id"])["n"] == 2
    assert sum(1 for m in ALERTS if "복구" in m) >= 2


def test_recovery_ignores_amount_mismatch_and_expires_old_pending():
    reset(); t = FakeToss(); install(t)
    a = make_order("u1")
    _age(a["order_id"], 300)
    t.by_order[a["order_id"]] = {"status": "IN_PROGRESS", "paymentKey": "pk", "totalAmount": 1}      # 금액이 다르면 승인하지 않는다
    old = make_order("u2")
    _age(old["order_id"], 25 * 3600)
    out = oa.run_recovery(toss=t, force=True)
    assert out["expired"] == 1 and t.n("confirm") == 0
    assert row("SELECT status FROM orders WHERE id = :i", i=old["order_id"])["status"] == "expired"
    assert row("SELECT status FROM orders WHERE id = :i", i=a["order_id"])["status"] == "pending"


def test_webhook_done_and_canceled():
    reset(); t = FakeToss(); install(t)
    o = make_order("u1")
    t.payments["pk-w"] = {"status": "DONE", "orderId": o["order_id"], "totalAmount": 12900, "paymentKey": "pk-w", "method": "카드"}
    assert oa.handle_webhook(ENG, {"data": {"paymentKey": "pk-w"}}, toss=t)["applied"] == "paid"
    assert row("SELECT count(*) AS n FROM entitlements WHERE order_id = :i", i=o["order_id"])["n"] == 1
    assert oa.handle_webhook(ENG, {"data": {"paymentKey": "pk-w"}}, toss=t)["ignored"].startswith("no-op")        # 두 번 와도 한 번만
    t.payments["pk-w"]["status"] = "CANCELED"                                                                    # 토스 콘솔에서 취소
    assert oa.handle_webhook(ENG, {"data": {"paymentKey": "pk-w"}}, toss=t)["applied"] == "refunded"
    assert row("SELECT status FROM orders WHERE id = :i", i=o["order_id"])["status"] == "refunded"
    assert row("SELECT count(*) AS n FROM entitlements")["n"] == 0


def test_webhook_distrusts_payload_and_ignores_unknown():
    reset(); t = FakeToss(); install(t)
    o = make_order("u1")
    assert oa.handle_webhook(ENG, {"data": {"paymentKey": "unknown"}}, toss=t)["ignored"] == "not a book order"     # 토스에 없는 키
    assert oa.handle_webhook(ENG, {"data": {}}, toss=t)["ignored"] == "no paymentKey"
    t.payments["pk-s"] = {"status": "DONE", "orderId": "santa-123", "totalAmount": 500, "paymentKey": "pk-s"}      # 다른 서비스 결제
    assert oa.handle_webhook(ENG, {"data": {"paymentKey": "pk-s"}}, toss=t)["ignored"] == "not a book order"
    t.payments["pk-m"] = {"status": "DONE", "orderId": o["order_id"], "totalAmount": 1, "paymentKey": "pk-m"}      # 금액이 다르면 반영하지 않는다
    assert oa.handle_webhook(ENG, {"data": {"paymentKey": "pk-m"}}, toss=t)["ignored"].startswith("no-op")
    assert row("SELECT status FROM orders WHERE id = :i", i=o["order_id"])["status"] == "pending"
    assert TestClient(main.app).post("/payments/webhook", content=b"not json").json()["ignored"] == "bad json"     # 웹훅은 항상 200


# ── 관리자 ──────────────────────────────────────────────────────────────────
def test_admin_endpoints_require_secret_and_work():
    reset(); t, oid = _paid()
    cl = TestClient(main.app)
    assert cl.get("/admin/orders").status_code == 403
    assert cl.get("/admin/orders", headers={"x-admin-secret": "bad"}).status_code == 403
    assert cl.post(f"/admin/orders/{oid}/refund").status_code == 403
    rows = cl.get("/admin/orders?status=paid", headers=H).json()
    assert [r["id"] for r in rows] == [oid] and "first_accessed_at" in rows[0]
    with ENG.begin() as c:
        c.execute(text("DELETE FROM entitlements"))                                          # 결제는 됐는데 권한이 없는 상태를 만든다
    assert cl.post(f"/admin/orders/{oid}/regrant", headers=H).json()["status"] == "granted"
    assert row("SELECT count(*) AS n FROM entitlements WHERE order_id = :i", i=oid)["n"] == 1
    assert cl.post(f"/admin/orders/{oid}/refund?reason=시험", headers=H).json()["status"] == "refunded"


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("PASS", name)
            except Exception:  # noqa: BLE001
                import traceback
                failed += 1
                print("FAIL", name)
                traceback.print_exc(limit=4)
    print(f"\n{'모두 통과' if not failed else str(failed) + '건 실패'}")
    sys.exit(1 if failed else 0)
