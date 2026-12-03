"""토스페이먼츠 API 래퍼 — 맛매치 북스 결제(2026-12-03).

공식 문서(docs.tosspayments.com/reference) 기준: Basic 인증(시크릿키 + ":" 의 base64).
산타 백엔드의 toss_client.py와 같은 패턴이되, 호출한 쪽이 "확정 거절"과 "일시 오류"를 구분할 수 있게
TossError에 HTTP 상태(status_code)와 토스 오류 코드(code)를 담는다. 네트워크 오류는 status_code=0.

키는 서버 환경변수 TOSS_SECRET_KEY에서만 읽는다(로그·응답에 싣지 않는다).
"""
from __future__ import annotations

import base64
import logging
import os

import httpx

logger = logging.getLogger(__name__)

_BASE = "https://api.tosspayments.com/v1/payments"


class TossError(Exception):
    def __init__(self, message: str, status_code: int = 0, detail: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.detail = detail or {}

    @property
    def code(self) -> str:
        return str(self.detail.get("code") or "")

    @property
    def definitive(self) -> bool:
        """토스가 요청 자체를 거절한 경우(4xx) — 같은 요청을 다시 보내도 결과가 같다. 5xx·네트워크 오류는 아니다."""
        return 400 <= self.status_code < 500


def _auth_header() -> dict:
    secret_key = os.getenv("TOSS_SECRET_KEY", "").strip()
    if not secret_key:
        raise TossError("TOSS_SECRET_KEY가 비어 있어요 — 토스 키를 서버 환경에 넣어야 합니다.")
    return {"Authorization": "Basic " + base64.b64encode(f"{secret_key}:".encode()).decode()}


def _json(resp: httpx.Response) -> dict:
    try:
        return resp.json() if resp.content else {}
    except ValueError:
        return {}


def _request(method: str, url: str, *, timeout: float, headers: dict | None = None, json: dict | None = None) -> httpx.Response:
    try:
        with httpx.Client(timeout=timeout) as client:
            return client.request(method, url, headers={**_auth_header(), **(headers or {})}, json=json)
    except httpx.HTTPError as e:
        raise TossError(f"토스 연결 실패: {type(e).__name__}", status_code=0)


def confirm_payment(payment_key: str, order_id: str, amount: int, idempotency_key: str | None = None) -> dict:
    """결제 승인(POST /v1/payments/confirm). amount는 반드시 서버가 들고 있는 금액이어야 한다."""
    headers = {"Content-Type": "application/json"}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key[:300]
    resp = _request("POST", f"{_BASE}/confirm", timeout=10.0, headers=headers,
                    json={"paymentKey": payment_key, "orderId": order_id, "amount": amount})
    if resp.status_code >= 400:
        logger.error("[toss] confirm 실패: %s %s", resp.status_code, resp.text[:300])
        raise TossError(f"토스 결제 승인 실패 ({resp.status_code})", status_code=resp.status_code, detail=_json(resp))
    return _json(resp)


def get_payment_by_order(order_id: str) -> dict | None:
    """주문번호로 결제 조회(GET /v1/payments/orders/{orderId}) — 인증 후 창이 닫힌 주문의 복구에 쓴다. 없으면 None."""
    resp = _request("GET", f"{_BASE}/orders/{order_id}", timeout=10.0)
    if resp.status_code == 404:
        return None
    if resp.status_code >= 400:
        raise TossError(f"토스 결제 조회 실패 ({resp.status_code})", status_code=resp.status_code, detail=_json(resp))
    return _json(resp)


def get_payment(payment_key: str) -> dict | None:
    """결제키로 결제 조회(GET /v1/payments/{paymentKey}) — 웹훅 검증·환불 전 상태 확인. 없으면 None."""
    resp = _request("GET", f"{_BASE}/{payment_key}", timeout=10.0)
    if resp.status_code == 404:
        return None
    if resp.status_code >= 400:
        raise TossError(f"토스 결제 조회 실패 ({resp.status_code})", status_code=resp.status_code, detail=_json(resp))
    return _json(resp)


def cancel_payment(payment_key: str, reason: str, idempotency_key: str) -> dict:
    """전액 취소(POST /v1/payments/{paymentKey}/cancel). 같은 Idempotency-Key로 다시 불러도 한 번만 취소된다.
    이미 취소된 결제는 TossError(code='ALREADY_CANCELED_PAYMENT')."""
    resp = _request("POST", f"{_BASE}/{payment_key}/cancel", timeout=15.0,
                    headers={"Content-Type": "application/json", "Idempotency-Key": idempotency_key[:300]},
                    json={"cancelReason": reason[:200]})
    if resp.status_code >= 400:
        logger.error("[toss] cancel 실패: %s %s", resp.status_code, resp.text[:300])
        raise TossError(f"토스 결제 취소 실패 ({resp.status_code})", status_code=resp.status_code, detail=_json(resp))
    return _json(resp)
