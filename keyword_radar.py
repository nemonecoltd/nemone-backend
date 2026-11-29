"""키워드 레이더 — 네이버 검색광고 API(키워드 도구)로 맛매치 미식 글감 후보를 매일 갱신한다(2026-11-29).

- 후보 = 월 검색 수 MIN_TOTAL~MAX_TOTAL · 광고 경쟁도 '낮음' · 아직 상태가 open인 키워드(사용자 기준 "경쟁 낮음, 월 400회 이상"). 상한은 근처카페(43만)·빼빼로 같은 거대 일반어가 상위를 채우는 것을 막는다. 관리자 화면은 두 탭: **수동**(source 'seed'=직접 고른 음식명 + 'manual'=관리자가 입력창으로 추가한 키워드, manual은 기준과 무관하게 항상 표시)과 **자동**(source 'related'=연관 확장, 프랜차이즈·매장이 많음). 텔레그램·전체 정렬은 수동 탭이 먼저, 각각 월 검색 수 큰 순(2026-11-30 사용자 결정).
- 매일(KST 06:10) 한 번: ①연관 키워드 자동 확장(직접 고른 음식명 중 아직 확장 안 한 EXPAND_PER_RUN개를 힌트로 호출 — 연관 키워드에서 다시 확장하지 않아 프랜차이즈가 연쇄로 불어나지 않는다) ②맛매치 글 제목에 키워드가 들어간 글이 있으면 자동 '작성함' 처리 ③상위 3개를 텔레그램으로 알림.
- 관리자 화면(/keywords)에서 후보 상위 20개를 보고 '작성함'·'제외'로 체크하면 목록에서 빠진다. 확장 결과는 브랜드·매장도 섞이지만 사용자 결정으로 그대로 둔다(NOISE만 최소한으로 거름).
- 검색광고 API 키는 서버 .env(NAVER_SEARCHAD_ACCESS/SECRET/CUSTOMER)에만 둔다. 키가 없으면 갱신은 건너뛰고 나머지(자동 제거·목록)는 동작한다.
"""
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel
from sqlalchemy import text

logger = logging.getLogger("keyword_radar")

KST = timezone(timedelta(hours=9))
MIN_TOTAL = 400            # 후보로 보는 최소 월 검색 수(PC+모바일)
MAX_TOTAL = 30000          # 이보다 크면 거대 일반어(대형 매체와 경쟁) — 후보·확장 대상에서 제외
MIN_STORE = 100            # 이 미만은 DB에 저장하지 않는다(표 비대화 방지)
EXPAND_PER_RUN = 40        # 하루에 새로 확장하는 힌트 수(API 8번 호출)
TOP_N = 20
TELEGRAM_TOP = 3
RESEND_AFTER_DAYS = 14     # 같은 키워드는 이 기간 안에는 텔레그램으로 다시 보내지 않는다
ADMIN_URL = "https://admin.nemoneai.com/keywords"
SEED_FILE = os.path.join(os.path.dirname(__file__), "keyword_radar_seed.json")
# 미식과 전혀 무관한 것만 최소한으로 거른다(브랜드·매장은 의도적으로 남김).
NOISE = re.compile(r"날씨|채용|학원|자격증|웹툰|애니|게임|노래|주식|부동산|대출|보험|병원|약국|렌터카|항공권|펜션")
STATUSES = ("open", "done", "skip")

_run_lock = threading.Lock()


def verify_admin(x_admin_secret: Optional[str] = Header(None)):
    secret = os.getenv("ADMIN_SECRET_KEY")
    if not secret or not hmac.compare_digest(x_admin_secret or "", secret):
        raise HTTPException(status_code=401, detail="Unauthorized")


# 모든 관리자 엔드포인트에 인증을 건다(함수별 Depends 누락 방지).
router = APIRouter(prefix="/admin/keyword-radar", dependencies=[Depends(verify_admin)])


def now_kst() -> datetime:
    return datetime.now(KST).replace(tzinfo=None)


def norm(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


def _num(v) -> int:
    """검색광고 API는 월 10 미만을 '< 10' 문자열로 준다 — 5로 간주."""
    return 5 if isinstance(v, str) else int(v)


def score(total: int, comp: Optional[str]) -> float:
    return float(total)


# ───────────────────────── 검색광고 API ─────────────────────────
def _cfg() -> Optional[dict]:
    a, s, c = (os.getenv("NAVER_SEARCHAD_ACCESS"), os.getenv("NAVER_SEARCHAD_SECRET"), os.getenv("NAVER_SEARCHAD_CUSTOMER"))
    return {"access": a, "secret": s, "customer": c} if a and s and c else None


def sign(secret: str, ts: str, method: str, uri: str) -> str:
    return base64.b64encode(hmac.new(secret.encode(), f"{ts}.{method}.{uri}".encode(), hashlib.sha256).digest()).decode()


def keywordstool(hints: list, cfg: Optional[dict] = None) -> list:
    """hints 최대 5개. [{relKeyword, monthlyPcQcCnt, monthlyMobileQcCnt, compIdx, ...}]"""
    cfg = cfg or _cfg()
    if not cfg:
        raise RuntimeError("검색광고 API 키 없음")
    ts, uri = str(int(time.time() * 1000)), "/keywordstool"
    q = urllib.parse.urlencode({"hintKeywords": ",".join(norm(h) for h in hints), "showDetail": "1"})
    req = urllib.request.Request(f"https://api.searchad.naver.com{uri}?{q}", headers={
        "X-Timestamp": ts, "X-API-KEY": cfg["access"], "X-Customer": cfg["customer"], "X-Signature": sign(cfg["secret"], ts, "GET", uri)})
    return json.loads(urllib.request.urlopen(req, timeout=30).read().decode())["keywordList"]


# ───────────────────────── DB ─────────────────────────
def init_tables(conn) -> None:
    conn.execute(text("""
        CREATE TABLE IF NOT EXISTS keyword_radar (
            keyword TEXT PRIMARY KEY,
            total INTEGER NOT NULL,
            pc INTEGER NOT NULL DEFAULT 0,
            mobile INTEGER NOT NULL DEFAULT 0,
            comp TEXT,
            status TEXT NOT NULL DEFAULT 'open',
            done_by TEXT,
            source TEXT NOT NULL DEFAULT 'related',
            seeded_at TIMESTAMP,
            first_seen TIMESTAMP NOT NULL,
            measured_at TIMESTAMP NOT NULL,
            status_at TIMESTAMP,
            last_sent TIMESTAMP,
            matched_post_id INTEGER
        )
    """))


def load_seed_if_empty(conn, path: str = SEED_FILE) -> int:
    if conn.execute(text("SELECT COUNT(*) FROM keyword_radar")).scalar():
        return 0
    if not os.path.exists(path):
        return 0
    rows = json.load(open(path, encoding="utf-8"))
    return upsert_rows(conn, rows, now_kst(), default_source="related")


def upsert_rows(conn, rows: list, now: datetime, default_source: str = "related") -> int:
    """측정값을 반영한다. 상태(open/done/skip)와 확장 여부는 보존하고 검색 수·경쟁도만 갱신."""
    n = 0
    for r in rows:
        kw = (r.get("keyword") or r.get("relKeyword") or "").strip()
        if not kw or NOISE.search(kw):
            continue
        pc = _num(r.get("pc", r.get("monthlyPcQcCnt", 0)))
        mo = _num(r.get("mobile", r.get("monthlyMobileQcCnt", 0)))
        total = pc + mo
        if total < MIN_STORE:
            continue
        conn.execute(text("""
            INSERT INTO keyword_radar (keyword, total, pc, mobile, comp, source, first_seen, measured_at)
            VALUES (:k, :t, :p, :m, :c, :s, :now, :now)
            ON CONFLICT (keyword) DO UPDATE SET total = :t, pc = :p, mobile = :m, comp = :c, measured_at = :now
        """), {"k": kw, "t": total, "p": pc, "m": mo, "c": r.get("comp", r.get("compIdx")), "s": r.get("source", default_source), "now": now})
        n += 1
    return n


def pick_seeds(conn, n: int = EXPAND_PER_RUN) -> list:
    """아직 연관 확장을 안 한 수동 키워드 중 검색 수 큰 순(직접 추가한 manual은 먼저). 연관 키워드는 다시 확장하지 않는다."""
    rows = conn.execute(text("""
        SELECT keyword FROM keyword_radar
        WHERE seeded_at IS NULL AND status != 'skip' AND (source = 'manual' OR
              (source = 'seed' AND total >= :min AND total <= :max AND comp = '낮음'))
        ORDER BY (CASE WHEN source = 'manual' THEN 0 ELSE 1 END), total DESC
        LIMIT :n
    """), {"min": MIN_TOTAL, "max": MAX_TOTAL, "n": n}).fetchall()
    return [r[0] for r in rows]


def mark_seeded(conn, keywords: list, now: datetime) -> None:
    for k in keywords:
        conn.execute(text("UPDATE keyword_radar SET seeded_at = :now WHERE keyword = :k"), {"now": now, "k": k})


def auto_done(conn, posts: list, now: Optional[datetime] = None) -> int:
    """맛매치 글 제목에 키워드(공백 제거 기준)가 들어 있으면 자동으로 '작성함'. posts = [(id, title)]."""
    now = now or now_kst()
    titles = [(pid, norm(t)) for pid, t in posts if t]
    n = 0
    for (kw,) in conn.execute(text("SELECT keyword FROM keyword_radar WHERE status = 'open'")).fetchall():
        nk = norm(kw)
        hit = next((pid for pid, t in titles if nk in t), None)
        if hit is not None:
            conn.execute(text("UPDATE keyword_radar SET status = 'done', done_by = 'auto', status_at = :now, matched_post_id = :pid WHERE keyword = :k"),
                         {"now": now, "pid": hit, "k": kw})
            n += 1
    return n


def _qualifies(total: int, comp: Optional[str]) -> bool:
    return MIN_TOTAL <= total <= MAX_TOTAL and comp == "낮음"


def candidates(conn, limit: int = TOP_N, tier: Optional[str] = None) -> list:
    """tier: 'manual'(직접 고른 음식명+직접 추가), 'auto'(연관 확장), None=둘 다(수동 먼저). manual 출처는 기준과 무관하게 항상 포함."""
    rows = conn.execute(text("SELECT keyword, total, pc, mobile, comp, first_seen, last_sent, source FROM keyword_radar WHERE status = 'open'")).fetchall()
    out = []
    for r in rows:
        src = r[7]
        t = "auto" if src == "related" else "manual"
        if tier and t != tier:
            continue
        if src != "manual" and not _qualifies(r[1], r[4]):
            continue
        out.append(dict(keyword=r[0], total=r[1], pc=r[2], mobile=r[3], comp=r[4], first_seen=str(r[5])[:10], last_sent=r[6], source=src, tier=t))
    out.sort(key=lambda x: (0 if x["tier"] == "manual" else 1, -score(x["total"], x["comp"]), x["keyword"]))
    return out[:limit]


def counts(conn) -> dict:
    d = {s: 0 for s in STATUSES}
    for s, c in conn.execute(text("SELECT status, COUNT(*) FROM keyword_radar GROUP BY status")).fetchall():
        d[s] = c
    allc = candidates(conn, 100000)
    d["candidates"] = len(allc)
    d["manual"] = sum(1 for c in allc if c["tier"] == "manual")
    d["auto"] = d["candidates"] - d["manual"]
    last = conn.execute(text("SELECT MAX(measured_at) FROM keyword_radar")).scalar()
    d["last_measured"] = str(last)[:16] if last else None
    d["seeds_left"] = conn.execute(text("SELECT COUNT(*) FROM keyword_radar WHERE seeded_at IS NULL AND status != 'skip' AND (source = 'manual' OR (source = 'seed' AND total >= :m AND total <= :x AND comp = '낮음'))"), {"m": MIN_TOTAL, "x": MAX_TOTAL}).scalar()
    return d


def pick_for_telegram(conn, now: Optional[datetime] = None, n: int = TELEGRAM_TOP) -> list:
    """상위 후보 중 최근 RESEND_AFTER_DAYS일 안에 보낸 적 없는 것 n개. 전부 보냈으면 오래된 순으로 다시."""
    now = now or now_kst()
    cands = candidates(conn, 100000)
    cut = now - timedelta(days=RESEND_AFTER_DAYS)

    def sent_recently(c):
        ls = c["last_sent"]
        if not ls:
            return False
        if isinstance(ls, str):
            ls = datetime.fromisoformat(ls)
        return ls > cut
    fresh = [c for c in cands if not sent_recently(c)]
    return (fresh or cands)[:n]


def format_message(items: list) -> str:
    lines = ["📈 오늘의 글감 후보 TOP %d (네이버 월 검색 수 기준)" % len(items)]
    for i, c in enumerate(items, 1):
        lines.append(f"{i}. {c['keyword']} — 월 {c['total']:,}회 · 경쟁 {c['comp'] or '-'}")
    lines.append(f"전체 20위·체크: {ADMIN_URL}")
    return "\n".join(lines)


# ───────────────────────── 실행 ─────────────────────────
def run_refresh(engine, expand: int = EXPAND_PER_RUN) -> dict:
    """연관 확장 + 자동 제거. API 키가 없으면 확장만 건너뛴다."""
    summary = {"calls": 0, "upserted": 0, "auto_done": 0, "errors": 0, "skipped_no_key": False}
    cfg = _cfg()
    if not cfg:
        summary["skipped_no_key"] = True
    else:
        with engine.begin() as conn:
            seeds = pick_seeds(conn, expand)
        for i in range(0, len(seeds), 5):
            chunk = seeds[i:i + 5]
            try:
                res = keywordstool(chunk, cfg)
                summary["calls"] += 1
                now = now_kst()
                with engine.begin() as conn:
                    summary["upserted"] += upsert_rows(conn, res, now)
                    mark_seeded(conn, chunk, now)
            except Exception as e:  # noqa: BLE001 — 한 번 실패해도 다음 묶음 계속, 실패한 묶음은 내일 다시
                summary["errors"] += 1
                logger.warning("[keyword_radar] 호출 실패 %s: %s", chunk, str(e)[:100])
            time.sleep(0.6)
    with engine.begin() as conn:
        posts = [(r[0], r[1]) for r in conn.execute(text("SELECT id, title FROM posts")).fetchall()]
        summary["auto_done"] = auto_done(conn, posts)
    return summary


def daily_job(engine) -> None:
    if not _run_lock.acquire(blocking=False):
        return
    try:
        summary = run_refresh(engine)
        logger.info("[keyword_radar] 일일 갱신 %s", summary)
        with engine.begin() as conn:
            items = pick_for_telegram(conn)
            if items:
                try:
                    from notification import send_alert
                    send_alert(format_message(items))
                    now = now_kst()
                    for c in items:
                        conn.execute(text("UPDATE keyword_radar SET last_sent = :now WHERE keyword = :k"), {"now": now, "k": c["keyword"]})
                except Exception as e:  # noqa: BLE001
                    logger.warning("[keyword_radar] 텔레그램 실패: %s", str(e)[:100])
    except Exception as e:  # noqa: BLE001
        logger.exception("[keyword_radar] 일일 갱신 실패: %s", e)
    finally:
        _run_lock.release()


_engine = None


def start(scheduler, engine) -> None:
    """서버 기동 시: 테이블·시드 준비 + 자동 제거 1회(API 호출 없음) + 매일 KST 06:10(=UTC 21:10, 전날) 갱신. 기동 때 API를 부르지 않는다(재시작 폭주 방지)."""
    global _engine
    _engine = engine
    with engine.begin() as conn:
        init_tables(conn)
        seeded = load_seed_if_empty(conn)
        if seeded:
            logger.info("[keyword_radar] 시드 %d개 적재", seeded)
    scheduler.add_job(daily_job, "cron", hour=21, minute=10, id="keyword_radar_daily", kwargs={"engine": engine}, max_instances=1, coalesce=True)

    def _boot_auto_done():
        try:
            with engine.begin() as conn:
                posts = [(r[0], r[1]) for r in conn.execute(text("SELECT id, title FROM posts")).fetchall()]
                auto_done(conn, posts)
        except Exception as e:  # noqa: BLE001
            logger.warning("[keyword_radar] 기동 자동 제거 실패: %s", str(e)[:100])
    threading.Timer(45.0, _boot_auto_done).start()


# ───────────────────────── 관리자 API ─────────────────────────
class StatusBody(BaseModel):
    keyword: str
    status: str


@router.get("")
def admin_list(limit: int = TOP_N, tier: str = "manual"):
    limit = max(1, min(limit, 100))
    if tier not in ("manual", "auto"):
        raise HTTPException(status_code=400, detail="tier는 manual/auto 중 하나")
    with _engine.connect() as conn:
        items = candidates(conn, limit, tier)
        for c in items:
            c.pop("last_sent", None)
        recent = conn.execute(text("""
            SELECT keyword, status, done_by, status_at FROM keyword_radar
            WHERE status != 'open' AND status_at IS NOT NULL ORDER BY status_at DESC LIMIT 10
        """)).fetchall()
        return {"items": items, "counts": counts(conn),
                "recent": [dict(keyword=r[0], status=r[1], done_by=r[2], at=str(r[3])[:16]) for r in recent]}


@router.post("/status")
def admin_set_status(body: StatusBody):
    if body.status not in STATUSES:
        raise HTTPException(status_code=400, detail="status는 open/done/skip 중 하나")
    with _engine.begin() as conn:
        res = conn.execute(text("UPDATE keyword_radar SET status = :s, done_by = :by, status_at = :now WHERE keyword = :k"),
                           {"s": body.status, "by": "manual" if body.status != "open" else None, "now": now_kst(), "k": body.keyword})
        if not res.rowcount:
            raise HTTPException(status_code=404, detail="없는 키워드")
    return {"ok": True}


class AddBody(BaseModel):
    keywords: list


def add_manual(engine, keywords: list, cfg: Optional[dict] = None) -> list:
    """관리자가 직접 넣은 키워드를 검색광고 API로 재서 수동 탭에 넣는다(이미 있으면 수동으로 승격·다시 열기). 최대 20개."""
    cfg = cfg or _cfg()
    if not cfg:
        raise RuntimeError("검색광고 API 키 없음")
    kws = list(dict.fromkeys(norm(k) for k in keywords if norm(k)))[:20]
    results = []
    for i in range(0, len(kws), 5):
        chunk = kws[i:i + 5]
        data = keywordstool(chunk, cfg)
        by = {norm(r["relKeyword"]): r for r in data}
        now = now_kst()
        with engine.begin() as conn:
            for k in chunk:
                r = by.get(k)
                pc, mo, comp = (_num(r["monthlyPcQcCnt"]), _num(r["monthlyMobileQcCnt"]), r["compIdx"]) if r else (0, 0, None)
                conn.execute(text("""
                    INSERT INTO keyword_radar (keyword, total, pc, mobile, comp, source, status, first_seen, measured_at, status_at)
                    VALUES (:k, :t, :p, :m, :c, 'manual', 'open', :now, :now, :now)
                    ON CONFLICT (keyword) DO UPDATE SET total = :t, pc = :p, mobile = :m, comp = :c, source = 'manual',
                        status = 'open', done_by = NULL, seeded_at = NULL, measured_at = :now
                """), {"k": k, "t": pc + mo, "p": pc, "m": mo, "c": comp, "now": now})
                results.append({"keyword": k, "total": pc + mo, "comp": comp, "measured": bool(r)})
            upsert_rows(conn, [x for x in data if norm(x["relKeyword"]) not in chunk], now)   # 연관 키워드는 자동 탭 재료로 함께 저장
        time.sleep(0.6)
    return results


@router.post("/add")
def admin_add(body: AddBody):
    if not _cfg():
        raise HTTPException(status_code=503, detail="검색광고 API 키가 서버에 없습니다")
    try:
        results = add_manual(_engine, [str(k) for k in body.keywords])
    except Exception as e:  # noqa: BLE001
        logger.warning("[keyword_radar] 수동 추가 실패: %s", str(e)[:120])
        raise HTTPException(status_code=502, detail="네이버 API 호출에 실패했습니다")
    return {"results": results}


@router.post("/run")
def admin_run():
    """관리자 '지금 갱신' — 백그라운드로 일일 갱신(텔레그램 제외)을 한 번 실행."""
    if _run_lock.locked():
        return {"started": False, "detail": "이미 실행 중"}

    def _go():
        if not _run_lock.acquire(blocking=False):
            return
        try:
            logger.info("[keyword_radar] 수동 갱신 %s", run_refresh(_engine))
        except Exception as e:  # noqa: BLE001
            logger.exception("[keyword_radar] 수동 갱신 실패: %s", e)
        finally:
            _run_lock.release()
    threading.Thread(target=_go, daemon=True).start()
    return {"started": True}

