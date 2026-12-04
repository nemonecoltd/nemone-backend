"""전자책 주문·결제(토스페이먼츠) — 지시서 Phase 2 v2 (2026-12-03).

원칙(지시서 4-3):
1. 금액은 서버가 정한다. confirm은 요청 amount가 orders.amount와 다르면 토스를 부르지 않고 거부한다.
2. 같은 주문의 confirm·복구·웹훅이 동시에 와도 권한 부여는 한 번(주문 단위 advisory lock + 상태 검사).
3. 결제와 권한을 분리한다 — 결제는 orders에 기록하고, 열람 권한은 entitlements가 판정한다(grant_for_order가 유일한 부여 지점).
4. 로그인 필수. user_id는 deps.verify_supabase_user가 검증한 값만 쓴다.
5. 토스 키는 서버 환경변수(TOSS_SECRET_KEY)에서만. 복구 잡은 ORDERS_RECOVERY=1일 때만 돈다(로컬 개발 서버가 같은 DB를 보고 운영 결제를 건드리지 않게).

이 모듈은 main.py를 import하지 않는다 — main.py가 bind()로 engine과 verify_admin을 넣어 준다(순환 참조 방지).
SQL은 Postgres 전용이다(advisory lock·ON CONFLICT·jsonb).
"""
from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import text

import books_api
import toss_client
from deps import verify_supabase_user
from toss_client import TossError

logger = logging.getLogger(__name__)
router = APIRouter()

_engine = None

PENDING_TTL_H = 24            # 이보다 오래된 미결제(pending) 주문은 expired 처리
RECOVER_MAX_AGE_H = 6         # 복구 조회 대상: 이보다 오래된 주문은 조회하지 않는다(승인 가능 시간은 인증 후 10분)
RECOVER_MIN_AGE_S = 60        # 막 만든 주문은 사용자가 결제창에서 진행 중일 수 있어 1분 뒤부터
RECOVER_LIMIT = 40
CONFIRM_STALE_S = 30          # confirming으로 이 시간 넘게 남은 주문은 선점한 호출이 죽은 것으로 보고 다시 잡는다
REFUND_WINDOW_DAYS = 7        # 환불 정책: 결제일로부터 7일 이내 + 유료 본문 열람 전(/refund)
ORDER_RATE_PER_MIN = 10       # 사용자당 주문 생성 분당 한도
_LOCK_NS = 4202               # 주문 승인 잠금 전용 advisory lock 네임스페이스(산타 4101과 겹치지 않게)

_rate: dict = {}
_rate_lock = threading.Lock()


def bind(engine, verify_admin) -> None:
    """main.py가 부른다: engine 주입 + 관리자 라우트 등록."""
    global _engine
    _engine = engine
    register_admin_routes(router, verify_admin)


def eng():
    if _engine is None:
        raise RuntimeError("orders_api.bind()가 호출되지 않았습니다")
    return _engine


# ── 스키마·시드 ─────────────────────────────────────────────────────────────
def init_schema(engine=None) -> None:
    """서버 기동 시 한 번: orders 테이블, entitlements 컬럼, 상품 시드. 멱등. books_api 모델의 create_all 뒤에 불러야 한다."""
    engine = engine or eng()
    with engine.begin() as c:
        c.execute(text("""
            CREATE TABLE IF NOT EXISTS orders (
                id            TEXT PRIMARY KEY,
                user_id       TEXT NOT NULL,
                product_id    TEXT NOT NULL REFERENCES products(id),
                amount        INTEGER NOT NULL,
                status        TEXT NOT NULL,
                payment_key   TEXT,
                method        TEXT,
                approved_at   TIMESTAMPTZ,
                refunded_at   TIMESTAMPTZ,
                refund_amount INTEGER NOT NULL DEFAULT 0,
                refund_reason TEXT,
                receipt_url   TEXT,
                raw_result    JSONB,
                created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )"""))
        c.execute(text("CREATE INDEX IF NOT EXISTS orders_user_created_idx ON orders (user_id, created_at DESC)"))
        c.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS orders_payment_key_uq ON orders (payment_key) WHERE payment_key IS NOT NULL"))
        c.execute(text("ALTER TABLE entitlements ADD COLUMN IF NOT EXISTS order_id TEXT"))
        c.execute(text("ALTER TABLE entitlements ADD COLUMN IF NOT EXISTS first_accessed_at TIMESTAMPTZ"))
        c.execute(text("CREATE INDEX IF NOT EXISTS entitlements_order_idx ON entitlements (order_id)"))
        # 상품 시드 — 전권 1종만 판매(활성). 부별 상품은 구조만 두고 비활성. 이미 있으면 건드리지 않는다(가격은 DB가 단일 출처).
        c.execute(text("""
            INSERT INTO products (id, book_slug, kind, part_no, title, price, active)
            VALUES ('civilization:full', 'civilization', 'full', NULL, '맛의 문명사 (전권)', 12900, TRUE)
            ON CONFLICT (id) DO NOTHING"""))
        for n in range(2, 6):
            c.execute(text("""
                INSERT INTO products (id, book_slug, kind, part_no, title, price, active)
                VALUES (:id, 'civilization', 'part', :n, :t, 0, FALSE)
                ON CONFLICT (id) DO NOTHING"""), {"id": f"civilization:p{n}", "n": n, "t": f"맛의 문명사 {n}부"})


# ── 알림·잠금·시간 ──────────────────────────────────────────────────────────
def alert(message: str) -> None:
    try:
        from notification import send_alert
        send_alert(f"[북스 결제] {message}")
    except Exception:  # noqa: BLE001 — 알림 실패가 결제 흐름을 막지 않게
        logger.exception("[orders] 알림 실패")


class LockBusy(Exception):
    pass


@contextmanager
def order_lock(engine, order_id: str, wait_s: float = 8.0):
    """주문 단위 승인 잠금 — 같은 주문의 confirm이 동시에 와도(새로고침·더블클릭·복구 작업·웹훅) 토스 승인을 한 번만 부른다."""
    with engine.connect() as conn:
        deadline = time.monotonic() + wait_s
        got = False
        while True:
            got = bool(conn.execute(text("SELECT pg_try_advisory_lock(:n, hashtext(:o))"), {"n": _LOCK_NS, "o": order_id}).scalar())
            if got or time.monotonic() >= deadline:
                break
            time.sleep(0.2)
        if not got:
            raise LockBusy()
        try:
            yield
        finally:
            conn.execute(text("SELECT pg_advisory_unlock(:n, hashtext(:o))"), {"n": _LOCK_NS, "o": order_id})


def _rate_ok(user_id: str) -> bool:
    now = time.time()
    with _rate_lock:
        hits = [t for t in _rate.get(user_id, []) if now - t < 60]
        if len(hits) >= ORDER_RATE_PER_MIN:
            _rate[user_id] = hits
            return False
        hits.append(now)
        _rate[user_id] = hits
        if len(_rate) > 5000:
            _rate.clear()
        return True


def _parse_dt(v) -> Optional[datetime]:
    if not v:
        return None
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None


def new_order_id() -> str:
    """토스 orderId 규칙(6~64자, 영문·숫자·-·_·=) 안에서 추측하기 어려운 값."""
    return f"book-{int(time.time())}-{secrets.token_hex(6)}"


# ── 주문 생성 ───────────────────────────────────────────────────────────────
def _owned(conn, user_id: str, product_id: str) -> bool:
    """이미 이 상품(또는 이 상품을 포함하는 전권)을 보유했는가."""
    ids = {r[0] for r in conn.execute(text("SELECT product_id FROM entitlements WHERE user_id = :u"), {"u": user_id}).fetchall()}
    if product_id in ids:
        return True
    book = product_id.split(":", 1)[0]
    return f"{book}:full" in ids


def create_order(engine, user_id: str, product_id: str) -> dict:
    """주문 생성 — 상품·가격은 서버가 DB에서 확정한다. 이미 보유했거나 진행 중인 주문이 있으면 새로 만들지 않는다."""
    with engine.begin() as c:
        prod = c.execute(text("SELECT id, title, price, active FROM products WHERE id = :p"), {"p": product_id}).mappings().first()
        if not prod:
            raise HTTPException(404, "상품을 찾을 수 없습니다")
        if not prod["active"] or int(prod["price"]) <= 0:
            raise HTTPException(400, "판매하지 않는 상품입니다")
        if _owned(c, user_id, product_id):
            raise HTTPException(409, "이미 보유한 상품입니다")
        open_order = c.execute(text("""
            SELECT id, amount FROM orders
            WHERE user_id = :u AND product_id = :p AND status IN ('pending', 'confirming')
              AND created_at > NOW() - make_interval(hours => :h)
            ORDER BY created_at DESC LIMIT 1 FOR UPDATE"""), {"u": user_id, "p": product_id, "h": PENDING_TTL_H}).mappings().first()
        if open_order and int(open_order["amount"]) == int(prod["price"]):
            order_id, amount = open_order["id"], int(open_order["amount"])      # 같은 주문으로 이어 간다(결제창을 닫았다 돌아온 경우)
        else:
            if open_order:                                                       # 가격이 바뀐 옛 주문은 닫는다
                c.execute(text("UPDATE orders SET status = 'expired', updated_at = NOW() WHERE id = :i"), {"i": open_order["id"]})
            order_id, amount = new_order_id(), int(prod["price"])
            c.execute(text("INSERT INTO orders (id, user_id, product_id, amount, status) VALUES (:i, :u, :p, :a, 'pending')"),
                      {"i": order_id, "u": user_id, "p": product_id, "a": amount})
    return {"order_id": order_id, "amount": amount, "order_name": prod["title"], "customer_key": user_id, "product_id": product_id}


# ── 권한 부여(유일한 부여 지점)·결제 반영 ───────────────────────────────────
def grant_for_order(conn, order_id: str) -> Optional[int]:
    """주문에 대한 열람 권한을 부여한다. confirm·복구·웹훅·관리자 재처리가 모두 이 함수를 쓴다. 이미 있으면 order_id만 채운다."""
    o = conn.execute(text("SELECT user_id, product_id FROM orders WHERE id = :i"), {"i": order_id}).mappings().first()
    if not o:
        return None
    return conn.execute(text("""
        INSERT INTO entitlements (user_id, product_id, source, order_id)
        VALUES (:u, :p, 'purchase', :o)
        ON CONFLICT (user_id, product_id) DO UPDATE SET order_id = COALESCE(entitlements.order_id, EXCLUDED.order_id)
        RETURNING id"""), {"u": o["user_id"], "p": o["product_id"], "o": order_id}).scalar()


def mark_paid(conn, order_id: str, payment: dict, recovered: bool = False) -> None:
    """토스 응답(DONE)을 주문에 반영하고 권한을 부여한다. 한 트랜잭션(호출한 쪽의 conn)."""
    receipt = (payment.get("receipt") or {}).get("url")
    conn.execute(text("""
        UPDATE orders SET status = 'paid', payment_key = :pk, method = :m, approved_at = :at, receipt_url = :r,
                          raw_result = CAST(:raw AS jsonb), updated_at = NOW()
        WHERE id = :i AND status IN ('pending', 'confirming')"""),
                 {"pk": payment.get("paymentKey"), "m": payment.get("method"), "at": _parse_dt(payment.get("approvedAt")) or datetime.now(timezone.utc),
                  "r": receipt, "raw": json.dumps(payment, ensure_ascii=False), "i": order_id})
    grant_for_order(conn, order_id)
    if recovered:
        alert(f"복구 반영: 주문 {order_id} (승인은 됐으나 서버 반영이 끊긴 건을 처리했습니다)")


def _order(conn, order_id: str):
    return conn.execute(text("SELECT * FROM orders WHERE id = :i"), {"i": order_id}).mappings().first()


# ── 결제 승인(confirm) ──────────────────────────────────────────────────────
class ConfirmIn(BaseModel):
    payment_key: str
    order_id: str
    amount: int


def confirm_order(engine, user_id: Optional[str], order_id: str, payment_key: str, amount: int, toss=toss_client, recovered: bool = False) -> dict:
    """결제 승인 → 반영 → 권한 부여. user_id가 None이면(복구·웹훅) 소유자 검사를 건너뛴다.
    같은 주문을 두 번 불러도 결과는 같다(이미 paid면 그대로 돌려준다).

    동시 호출은 DB 연결을 붙들지 않는 '선점'으로 막는다: pending → confirming을 원자적 UPDATE 한 번으로 먼저 잡은 호출만 토스를 부르고,
    나머지는 409(확인 중)를 받아 다시 요청한다. (이 서버의 DB 연결 풀은 총 3개라, 토스 호출 동안 연결을 쥐는 잠금 방식은
    동시 결제 몇 건에 사이트 전체가 막힐 수 있다.) 선점한 호출이 죽어 confirming으로 30초 넘게 남으면 다음 호출·복구 잡이 다시 잡는다."""
    with engine.connect() as c:
        o = _order(c, order_id)
    if not o or (user_id is not None and o["user_id"] != user_id):
        raise HTTPException(404, "주문을 찾을 수 없습니다")
    if o["status"] == "paid":
        return {"status": "paid", "order_id": order_id, "already": True}
    if o["status"] in ("refunded", "expired", "failed"):
        raise HTTPException(409, "이미 종료된 주문입니다. 새로 주문해 주세요")
    if int(amount) != int(o["amount"]):
        alert(f"금액 불일치 거부: 주문 {order_id} 서버 {o['amount']}원 / 요청 {amount}원")
        raise HTTPException(400, "결제 금액이 일치하지 않습니다")
    with engine.begin() as c:
        claimed = c.execute(text("""UPDATE orders SET status = 'confirming', payment_key = COALESCE(payment_key, :pk), updated_at = NOW()
            WHERE id = :i AND (status = 'pending' OR (status = 'confirming' AND updated_at < NOW() - make_interval(secs => :s)))
            RETURNING id"""), {"pk": payment_key, "i": order_id, "s": CONFIRM_STALE_S}).first()
    if not claimed:                                                   # 다른 호출이 승인 중이거나 방금 끝났다
        with engine.connect() as c:
            o2 = _order(c, order_id)
        if o2 and o2["status"] == "paid":
            return {"status": "paid", "order_id": order_id, "already": True}
        raise HTTPException(409, "결제를 확인하고 있어요. 잠시 뒤 다시 확인해 주세요")
    try:
        result = toss.confirm_payment(payment_key, order_id, int(o["amount"]), idempotency_key=f"confirm-{order_id}")   # 금액은 서버 값
    except TossError as e:
        return _handle_confirm_error(engine, o, payment_key, e, toss)
    except Exception:  # noqa: BLE001 — 예상 밖 오류로 confirming에 갇히지 않게 되돌린다(복구 잡이 이어서 확인)
        with engine.begin() as c:
            c.execute(text("UPDATE orders SET status = 'pending', updated_at = NOW() WHERE id = :i AND status = 'confirming'"), {"i": order_id})
        raise
    if (result.get("status") != "DONE" or int(result.get("totalAmount", -1)) != int(o["amount"]) or result.get("orderId") != order_id):
        with engine.begin() as c:
            c.execute(text("UPDATE orders SET status = 'pending', updated_at = NOW() WHERE id = :i AND status = 'confirming'"), {"i": order_id})
        alert(f"승인 응답 이상: 주문 {order_id} status={result.get('status')} total={result.get('totalAmount')} — 권한을 부여하지 않았습니다. 확인 필요")
        raise HTTPException(502, "결제 승인 결과를 확인하지 못했습니다. 잠시 뒤 다시 시도해 주세요")
    with engine.begin() as c:
        mark_paid(c, order_id, result, recovered=recovered)
    return {"status": "paid", "order_id": order_id, "already": False, "receipt_url": (result.get("receipt") or {}).get("url")}


def _handle_confirm_error(engine, o, payment_key: str, e: TossError, toss) -> dict:
    """토스 승인 실패 처리. 이미 승인된 결제면 조회해서 반영하고, 확정 거절(4xx)이면 failed, 일시 오류면 재시도할 수 있게 둔다."""
    order_id = o["id"]
    if e.code == "ALREADY_PROCESSED_PAYMENT":
        info = toss.get_payment(payment_key)
        if info and info.get("status") == "DONE" and info.get("orderId") == order_id and int(info.get("totalAmount", -1)) == int(o["amount"]):
            with engine.begin() as c:
                mark_paid(c, order_id, info, recovered=True)
            return {"status": "paid", "order_id": order_id, "already": True}
    if e.definitive:
        with engine.begin() as c:
            c.execute(text("UPDATE orders SET status = 'failed', raw_result = CAST(:raw AS jsonb), updated_at = NOW() WHERE id = :i AND status = 'confirming'"),
                      {"raw": json.dumps({"error": e.detail}, ensure_ascii=False), "i": order_id})
        alert(f"승인 실패(확정): 주문 {order_id} {e.code or e.status_code}")
        raise HTTPException(402, e.detail.get("message") or "결제 승인이 거절되었습니다")
    with engine.begin() as c:                                         # 일시 오류 — 다시 시도 가능(복구 잡도 이어서 확인한다)
        c.execute(text("UPDATE orders SET status = 'pending', updated_at = NOW() WHERE id = :i AND status = 'confirming'"), {"i": order_id})
    alert(f"승인 호출 일시 오류: 주문 {order_id} ({e.status_code}) — 같은 주문으로 재시도 가능, 복구 잡이 확인합니다")
    raise HTTPException(503, "결제 확인이 지연되고 있어요. 잠시 뒤 다시 시도해 주세요")


# ── 환불 ────────────────────────────────────────────────────────────────────
def refund_order(engine, order_id: str, reason: str, admin: str = "", force: bool = False, toss=toss_client) -> dict:
    """관리자 환불(전액): 토스 취소 → orders=refunded → 이 주문으로 부여된 권한만 회수.
    정책(7일·열람 전)에서 벗어나면 force가 없을 때 409로 경고한다(최종 판단은 관리자)."""
    try:
        with order_lock(engine, order_id):
            with engine.connect() as c:
                o = _order(c, order_id)
                if not o:
                    raise HTTPException(404, "주문을 찾을 수 없습니다")
                fa = c.execute(text("SELECT MIN(first_accessed_at) FROM entitlements WHERE order_id = :i"), {"i": order_id}).scalar()
            if o["status"] == "refunded":
                return {"status": "refunded", "order_id": order_id, "already": True}
            if o["status"] != "paid" or not o["payment_key"]:
                raise HTTPException(409, "결제 완료된 주문만 환불할 수 있습니다")
            warnings = []
            if fa:
                warnings.append(f"유료 본문을 이미 열람했습니다({fa:%Y-%m-%d %H:%M}) — 정책상 청약철회 제한 대상입니다")
            if o["approved_at"] and datetime.now(timezone.utc) - o["approved_at"] > timedelta(days=REFUND_WINDOW_DAYS):
                warnings.append(f"결제일로부터 {REFUND_WINDOW_DAYS}일이 지났습니다")
            if warnings and not force:
                raise HTTPException(409, {"warnings": warnings, "message": "정책 밖의 환불입니다. 진행하려면 force=true로 다시 요청하세요"})
            try:
                toss.cancel_payment(o["payment_key"], reason or "고객 요청 환불", idempotency_key=f"refund-{order_id}")
            except TossError as e:
                if e.code != "ALREADY_CANCELED_PAYMENT":
                    alert(f"환불 실패: 주문 {order_id} {e.code or e.status_code}")
                    raise HTTPException(502, e.detail.get("message") or "토스 환불에 실패했습니다")
            with engine.begin() as c:
                _apply_refund(c, order_id, int(o["amount"]), reason)
            alert(f"환불 완료: 주문 {order_id} {o['amount']}원 ({admin or '관리자'}){' — 정책 밖(force)' if warnings else ''}")
            return {"status": "refunded", "order_id": order_id, "already": False, "warnings": warnings}
    except LockBusy:
        raise HTTPException(409, "처리 중인 주문입니다. 잠시 뒤 다시 시도해 주세요")


def _apply_refund(conn, order_id: str, amount: int, reason: str = "") -> None:
    conn.execute(text("""UPDATE orders SET status = 'refunded', refunded_at = NOW(), refund_amount = :a, refund_reason = :r, updated_at = NOW()
                         WHERE id = :i"""), {"a": amount, "r": (reason or "")[:200], "i": order_id})
    conn.execute(text("DELETE FROM entitlements WHERE order_id = :i"), {"i": order_id})      # 수동·증정 권한(order_id 없음)은 건드리지 않는다


# ── 복구·웹훅 ───────────────────────────────────────────────────────────────
def run_recovery(toss=toss_client, force: bool = False) -> dict:
    """결제창에서 인증까지 끝났는데 승인 전에 창이 닫혔거나, 승인은 됐는데 반영이 끊긴 주문을 서버가 마무리한다.
    - 토스 IN_PROGRESS(인증 완료·승인 대기): 승인을 대신 호출한다(금액은 서버 값과 대조).
    - 토스 DONE인데 우리 DB가 미결제: 승인 호출 없이 반영한다.
    - 24시간 넘게 미결제로 남은 주문은 expired."""
    out = {"checked": 0, "confirmed": 0, "reflected": 0, "expired": 0, "errors": 0}
    if not force and os.getenv("ORDERS_RECOVERY") != "1":
        return out
    engine = eng()
    with engine.begin() as c:
        out["expired"] = c.execute(text("""UPDATE orders SET status = 'expired', updated_at = NOW()
            WHERE status = 'pending' AND created_at < NOW() - make_interval(hours => :h)"""), {"h": PENDING_TTL_H}).rowcount
    with engine.connect() as c:
        rows = c.execute(text("""SELECT id, user_id, amount FROM orders
            WHERE status IN ('pending', 'confirming')
              AND created_at > NOW() - make_interval(hours => :h) AND created_at < NOW() - make_interval(secs => :s)
            ORDER BY created_at DESC LIMIT :n"""), {"h": RECOVER_MAX_AGE_H, "s": RECOVER_MIN_AGE_S, "n": RECOVER_LIMIT}).mappings().all()
    for r in rows:
        out["checked"] += 1
        try:
            info = toss.get_payment_by_order(r["id"])
            status = (info or {}).get("status")
            if not info or int(info.get("totalAmount", -1)) != int(r["amount"]):
                continue
            if status == "IN_PROGRESS" and info.get("paymentKey"):
                confirm_order(engine, None, r["id"], info["paymentKey"], int(r["amount"]), toss=toss, recovered=True)
                out["confirmed"] += 1
            elif status == "DONE" and info.get("paymentKey"):
                with order_lock(engine, r["id"], wait_s=2.0):
                    with engine.begin() as c:
                        if (_order(c, r["id"]) or {}).get("status") in ("pending", "confirming"):
                            mark_paid(c, r["id"], info, recovered=True)
                            out["reflected"] += 1
        except (LockBusy, HTTPException):
            continue                                                      # 사용자 화면이 승인 중(409)이거나 이미 처리됨 — 다음 주기에 다시
        except Exception:  # noqa: BLE001 — 한 건 실패가 나머지를 막지 않게
            out["errors"] += 1
            logger.exception("[orders] 복구 실패 order=%s", r["id"])
    if out["confirmed"] or out["reflected"] or out["errors"]:
        logger.warning("[orders] 복구 %s", out)
    return out


def handle_webhook(engine, payload: dict, toss=toss_client) -> dict:
    """토스 결제 상태 변경 웹훅. 페이로드를 믿지 않고 paymentKey로 토스에 다시 조회한 값만 쓴다. 권한 부여는 mark_paid(=grant_for_order)로만."""
    data = payload.get("data") or {}
    payment_key = data.get("paymentKey")
    if not payment_key:
        return {"ok": True, "ignored": "no paymentKey"}
    try:
        info = toss.get_payment(payment_key)
    except TossError:
        return {"ok": True, "ignored": "lookup failed"}
    if not info or not str(info.get("orderId", "")).startswith("book-"):
        return {"ok": True, "ignored": "not a book order"}
    order_id, status = info["orderId"], info.get("status")
    try:
        with order_lock(engine, order_id, wait_s=3.0):
            with engine.begin() as c:
                o = _order(c, order_id)
                if not o:
                    return {"ok": True, "ignored": "unknown order"}
                if status == "DONE" and o["status"] in ("pending", "confirming") and int(info.get("totalAmount", -1)) == int(o["amount"]):
                    mark_paid(c, order_id, info, recovered=True)
                    return {"ok": True, "applied": "paid"}
                if status == "CANCELED" and o["status"] == "paid":
                    _apply_refund(c, order_id, int(o["amount"]), "토스 콘솔/웹훅 취소")
                    alert(f"웹훅 취소 반영: 주문 {order_id} — 토스에서 취소돼 권한을 회수했습니다")
                    return {"ok": True, "applied": "refunded"}
    except LockBusy:
        return {"ok": True, "ignored": "busy"}
    return {"ok": True, "ignored": f"no-op {status}"}


# ── API ─────────────────────────────────────────────────────────────────────
class OrderIn(BaseModel):
    product_id: str


def order_allowed(email: str) -> bool:
    """주문 허용 계정 제한(ORDERS_ALLOW_EMAILS, 쉼표 구분). 비어 있으면 제한 없음(정식 오픈).
    테스트 키로 운영을 열어 둘 때 쓴다 — 테스트 결제는 돈이 청구되지 않는데 승인되면 권한이 부여되므로, 아무나 주문하면 전권을 공짜로 얻는다."""
    raw = os.getenv("ORDERS_ALLOW_EMAILS", "").strip()
    if not raw:
        return True
    return (email or "").strip().lower() in {e.strip().lower() for e in raw.split(",") if e.strip()}


@router.post("/orders")
def post_order(payload: OrderIn, viewer: dict = Depends(verify_supabase_user)):
    if not order_allowed(viewer.get("email", "")):
        raise HTTPException(403, "결제 준비 중입니다")
    if not _rate_ok(viewer["id"]):
        raise HTTPException(429, "요청이 너무 많습니다. 잠시 뒤 다시 시도해 주세요")
    return create_order(eng(), viewer["id"], payload.product_id)


@router.post("/orders/confirm")
def post_confirm(payload: ConfirmIn, viewer: dict = Depends(verify_supabase_user)):
    return confirm_order(eng(), viewer["id"], payload.order_id, payload.payment_key, payload.amount)


@router.get("/orders/me")
def my_orders(viewer: dict = Depends(verify_supabase_user)):
    """내 주문 목록. refundable: 지금 고객이 직접 환불 신청할 수 있는가(결제 7일 이내 + 유료 본문 열람 전) — 화면의 환불 버튼 표시 기준이며
    실제 판단은 환불 요청 때 서버가 다시 한다."""
    with eng().connect() as c:
        rows = c.execute(text("""SELECT o.id, o.product_id, o.amount, o.status, o.method, o.approved_at, o.refunded_at, o.receipt_url, o.created_at,
                (SELECT MIN(e.first_accessed_at) FROM entitlements e WHERE e.order_id = o.id) AS first_accessed_at
            FROM orders o WHERE o.user_id = :u ORDER BY o.created_at DESC LIMIT 50"""), {"u": viewer["id"]}).mappings().all()
    now = datetime.now(timezone.utc)
    out = []
    for r in rows:
        d = dict(r)
        fa = d.pop("first_accessed_at")
        d["refundable"] = bool(d["status"] == "paid" and d["approved_at"] and fa is None and now - d["approved_at"] <= timedelta(days=REFUND_WINDOW_DAYS))
        d["accessed"] = fa is not None
        out.append(d)
    return out


@router.post("/orders/{order_id}/refund")
def user_refund(order_id: str, viewer: dict = Depends(verify_supabase_user)):
    """고객 직접 환불 신청 — 정책 안(결제 7일 이내 + 유료 본문 열람 전)일 때만 즉시 전액 환불하고 권한을 회수한다.
    정책 밖이면 환불하지 않고 문의로 안내한다(예외 처리는 관리자가 판단). 본인 주문만 가능."""
    if not _rate_ok(viewer["id"]):
        raise HTTPException(429, "요청이 너무 많습니다. 잠시 뒤 다시 시도해 주세요")
    with eng().connect() as c:
        o = _order(c, order_id)
    if not o or o["user_id"] != viewer["id"]:
        raise HTTPException(404, "주문을 찾을 수 없습니다")
    try:
        r = refund_order(eng(), order_id, "고객 환불 신청", admin=f"고객 {viewer.get('email', '')}", force=False)
    except HTTPException as e:
        if e.status_code == 409 and isinstance(e.detail, dict) and e.detail.get("warnings"):
            raise HTTPException(409, "환불 가능 조건(결제일로부터 7일 이내, 유료 본문 열람 전)에 해당하지 않아요. 문의처로 연락해 주세요")
        raise
    return {"status": r["status"], "order_id": order_id}


@router.post("/payments/webhook")
async def post_webhook(request: Request):
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        return {"ok": True, "ignored": "bad json"}
    return handle_webhook(eng(), payload)


class AccessIn(BaseModel):
    book: str
    chapter: str


def is_paid_chapter(chapter_slug: str) -> bool:
    """유료 장: 2부 이후 장과 에필로그. 프롤로그와 1부(p1…)는 무료 공개라 열람 개시로 보지 않는다."""
    part = books_api.chapter_part_no(chapter_slug)
    if part is not None:
        return part >= 2
    return chapter_slug == "epilogue"


@router.post("/library/access")
def library_access(payload: AccessIn, viewer: dict = Depends(verify_supabase_user)):
    """유료 장 본문을 내려주기 직전에 프런트 서버가 부른다: 권한을 확인하고, 처음이면 열람 개시 시각(first_accessed_at)을 기록한다.
    무료 구간은 기록하지 않는다. 권한이 없으면 403(프런트는 본문을 내려주지 않는다)."""
    with eng().begin() as c:
        ids = {r[0] for r in c.execute(text("SELECT product_id FROM entitlements WHERE user_id = :u"), {"u": viewer["id"]}).fetchall()}
        ids = {i for i in ids if i.startswith(f"{payload.book}:")}
        if not books_api.can_read(payload.chapter, payload.book, ids):
            raise HTTPException(403, "열람 권한이 없습니다")
        first = False
        if is_paid_chapter(payload.chapter):
            # 이 장을 열 수 있게 해 주는 권한(전권, 또는 해당 부) 중 아직 열람 시각이 없는 것에만 기록한다 — 한 번 기록되면 덮어쓰지 않는다
            part = books_api.chapter_part_no(payload.chapter)
            targets = [f"{payload.book}:full"] + ([f"{payload.book}:p{part}"] if part is not None else [])
            first = c.execute(text("""UPDATE entitlements SET first_accessed_at = NOW()
                WHERE user_id = :u AND product_id = ANY(:t) AND first_accessed_at IS NULL"""), {"u": viewer["id"], "t": targets}).rowcount > 0
    return {"ok": True, "first_access": first}


# ── 관리자 API ──────────────────────────────────────────────────────────────
def register_admin_routes(app_router: APIRouter, verify_admin) -> None:
    dep = [Depends(verify_admin)]

    @app_router.get("/admin/orders", dependencies=dep)
    def admin_orders(status: Optional[str] = None, q: Optional[str] = None, limit: int = 50):
        limit = max(1, min(limit, 200))
        where, args = [], {"n": limit}
        if status:
            where.append("o.status = :s"); args["s"] = status
        if q:
            where.append("(o.id ILIKE :q OR o.user_id ILIKE :q OR o.payment_key ILIKE :q)"); args["q"] = f"%{q}%"
        sql = f"""SELECT o.id, o.user_id, o.product_id, o.amount, o.status, o.method, o.approved_at, o.refunded_at, o.refund_amount, o.receipt_url, o.created_at,
                         (SELECT MIN(e.first_accessed_at) FROM entitlements e WHERE e.order_id = o.id) AS first_accessed_at
                  FROM orders o {('WHERE ' + ' AND '.join(where)) if where else ''} ORDER BY o.created_at DESC LIMIT :n"""
        with eng().connect() as c:
            return [dict(r) for r in c.execute(text(sql), args).mappings().all()]

    @app_router.post("/admin/orders/{order_id}/refund", dependencies=dep)
    def admin_refund(order_id: str, reason: str = "", force: bool = False):
        return refund_order(eng(), order_id, reason, admin="admin", force=force)

    @app_router.post("/admin/orders/{order_id}/regrant", dependencies=dep)
    def admin_regrant(order_id: str):
        """결제는 됐는데 권한이 없는 건 재처리: paid 주문이면 권한을 다시 부여, 미결제 주문은 토스 조회로 DONE이면 반영."""
        with eng().connect() as c:
            o = _order(c, order_id)
        if not o:
            raise HTTPException(404, "주문을 찾을 수 없습니다")
        if o["status"] == "paid":
            with eng().begin() as c:
                grant_for_order(c, order_id)
            return {"status": "granted", "order_id": order_id}
        if o["status"] in ("pending", "confirming"):
            info = toss_client.get_payment_by_order(order_id)
            if info and info.get("status") == "DONE" and int(info.get("totalAmount", -1)) == int(o["amount"]):
                with order_lock(eng(), order_id, wait_s=3.0):
                    with eng().begin() as c:
                        mark_paid(c, order_id, info, recovered=True)
                return {"status": "paid_and_granted", "order_id": order_id}
        raise HTTPException(409, "재처리할 수 없는 상태입니다")


def start(scheduler) -> None:
    """복구 잡 등록(2분마다). ORDERS_RECOVERY=1이 아니면 run_recovery가 아무것도 하지 않는다."""
    scheduler.add_job(run_recovery, "interval", minutes=2, id="orders_recovery", max_instances=1, coalesce=True)
