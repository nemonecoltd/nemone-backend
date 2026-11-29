"""키워드 레이더 — 후보 선정·자동 제거·확장 순서·텔레그램 선택·관리자 API. 메모리 SQLite만 쓴다(운영 DB·네트워크 없음)."""
import base64
import hashlib
import hmac
import os
import sys
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.pool import StaticPool

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import keyword_radar as kr

NOW = datetime(2026, 11, 30, 9, 10)


@pytest.fixture()
def engine():
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with eng.begin() as conn:
        kr.init_tables(conn)
        conn.execute(text("CREATE TABLE posts (id INTEGER PRIMARY KEY, title TEXT)"))
    return eng


def row(kw, pc=300, mo=500, comp="낮음", source="related"):
    return {"keyword": kw, "pc": pc, "mobile": mo, "comp": comp, "source": source}


def put(eng, rows):
    with eng.begin() as conn:
        return kr.upsert_rows(conn, rows, NOW)


def test_sign_is_hmac_sha256_base64():
    got = kr.sign("secret", "1700000000000", "GET", "/keywordstool")
    want = base64.b64encode(hmac.new(b"secret", b"1700000000000.GET./keywordstool", hashlib.sha256).digest()).decode()
    assert got == want


def test_upsert_filters_noise_small_and_handles_lt10(engine):
    n = put(engine, [row("슈니첼"), row("충남천안날씨"), row("아주작음", pc=10, mo=20), row("문자열", pc="< 10", mo=500), row("", pc=900, mo=900)])
    assert n == 2   # 슈니첼, 문자열("< 10"→5 + 500)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT total FROM keyword_radar WHERE keyword='문자열'")).scalar() == 505


def test_upsert_keeps_status_and_seeded(engine):
    put(engine, [row("타진", pc=100, mo=300)])
    with engine.begin() as conn:
        conn.execute(text("UPDATE keyword_radar SET status='skip', seeded_at=:n WHERE keyword='타진'"), {"n": NOW})
    put(engine, [row("타진", pc=400, mo=900, comp="중간")])
    with engine.connect() as conn:
        r = conn.execute(text("SELECT total, comp, status, seeded_at FROM keyword_radar WHERE keyword='타진'")).fetchone()
    assert (r[0], r[1], r[2]) == (1300, "중간", "skip") and r[3] is not None


def test_candidates_low_comp_range_and_volume_order(engine):
    put(engine, [row("큰낮음", pc=500, mo=1500, comp="낮음"),
                 row("작은낮음", pc=100, mo=400, comp="낮음"),
                 row("중간제외", pc=1000, mo=2000, comp="중간"),
                 row("높음제외", pc=3000, mo=3000, comp="높음"),
                 row("거대일반어", pc=20000, mo=20000, comp="낮음"),      # 40000 > MAX_TOTAL
                 row("너무작음", pc=100, mo=200, comp="낮음"),           # 300 < 400
                 row("이미함", pc=900, mo=900, comp="낮음")])
    with engine.begin() as conn:
        conn.execute(text("UPDATE keyword_radar SET status='done' WHERE keyword='이미함'"))
    with engine.connect() as conn:
        got = [c["keyword"] for c in kr.candidates(conn)]
    assert got == ["큰낮음", "작은낮음"]


def test_auto_done_matches_title_ignoring_spaces_and_only_open(engine):
    put(engine, [row("피시앤칩스"), row("슈니첼"), row("락사"), row("제외됨", pc=500, mo=500)])
    with engine.begin() as conn:
        conn.execute(text("UPDATE keyword_radar SET status='skip' WHERE keyword='제외됨'"))
        n = kr.auto_done(conn, [(11, "영국의 국민 음식, 피시 앤 칩스"), (12, "제외됨에 관한 글"), (13, "전혀 다른 글")], NOW)
    assert n == 1
    with engine.connect() as conn:
        r = conn.execute(text("SELECT status, done_by, matched_post_id FROM keyword_radar WHERE keyword='피시앤칩스'")).fetchone()
        assert tuple(r) == ("done", "auto", 11)
        assert conn.execute(text("SELECT status FROM keyword_radar WHERE keyword='슈니첼'")).scalar() == "open"
        assert conn.execute(text("SELECT status FROM keyword_radar WHERE keyword='제외됨'")).scalar() == "skip"   # 수동 제외는 그대로


def test_pick_seeds_prefers_chosen_seeds_then_volume_and_skips_done(engine):
    put(engine, [row("큰연관", pc=2000, mo=2000), row("작은시드", pc=300, mo=300, source="seed"), row("확장끝", pc=900, mo=900), row("제외", pc=900, mo=900), row("높음", pc=900, mo=900, comp="높음"), row("중간", pc=900, mo=900, comp="중간"), row("거대", pc=20000, mo=20000)])
    with engine.begin() as conn:
        conn.execute(text("UPDATE keyword_radar SET seeded_at=:n WHERE keyword='확장끝'"), {"n": NOW})
        conn.execute(text("UPDATE keyword_radar SET status='skip' WHERE keyword='제외'"))
        seeds = kr.pick_seeds(conn, 10)
    assert seeds == ["작은시드", "큰연관"]


def test_pick_for_telegram_skips_recent_and_falls_back(engine):
    put(engine, [row("가", pc=1000, mo=1000), row("나", pc=900, mo=900), row("다", pc=800, mo=800), row("라", pc=700, mo=700)])
    with engine.begin() as conn:
        conn.execute(text("UPDATE keyword_radar SET last_sent=:t WHERE keyword='가'"), {"t": NOW - timedelta(days=3)})
        got = [c["keyword"] for c in kr.pick_for_telegram(conn, NOW)]
    assert got == ["나", "다", "라"]
    with engine.begin() as conn:
        conn.execute(text("UPDATE keyword_radar SET last_sent=:t"), {"t": NOW - timedelta(days=1)})
        again = [c["keyword"] for c in kr.pick_for_telegram(conn, NOW)]
    assert again == ["가", "나", "다"]   # 전부 최근에 보냈으면 다시 상위부터


def test_format_message():
    msg = kr.format_message([{"keyword": "슈니첼", "total": 5790, "comp": "낮음"}, {"keyword": "타진", "total": 3400, "comp": None}])
    assert "TOP 2" in msg and "1. 슈니첼 — 월 5,790회 · 경쟁 낮음" in msg and "2. 타진 — 월 3,400회 · 경쟁 -" in msg and kr.ADMIN_URL in msg


def test_run_refresh_expands_marks_seeded_and_auto_dones(engine, monkeypatch):
    put(engine, [row("락사", pc=900, mo=900, source="seed"), row("새연관", pc=500, mo=500)])
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO posts (id, title) VALUES (5, '말레이시아 락사 한 그릇')"))
    calls = []

    def fake_tool(hints, cfg=None):
        calls.append(list(hints))
        return [{"relKeyword": "락사", "monthlyPcQcCnt": 1000, "monthlyMobileQcCnt": 1200, "compIdx": "낮음"},
                {"relKeyword": "락사맛집", "monthlyPcQcCnt": 500, "monthlyMobileQcCnt": "< 10", "compIdx": "중간"}]
    monkeypatch.setattr(kr, "_cfg", lambda: {"access": "a", "secret": "s", "customer": "c"})
    monkeypatch.setattr(kr, "keywordstool", fake_tool)
    monkeypatch.setattr(kr.time, "sleep", lambda *_: None)
    s = kr.run_refresh(engine, expand=10)
    assert calls == [["락사", "새연관"]] and s["calls"] == 1 and s["upserted"] == 2 and s["auto_done"] == 1
    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM keyword_radar WHERE seeded_at IS NOT NULL")).scalar() == 2
        assert conn.execute(text("SELECT total FROM keyword_radar WHERE keyword='락사'")).scalar() == 2200       # 최신 측정으로 갱신
        assert conn.execute(text("SELECT status FROM keyword_radar WHERE keyword='락사'")).scalar() == "done"     # 제목 매칭


def test_run_refresh_without_key_still_auto_dones(engine, monkeypatch):
    put(engine, [row("취두부", pc=900, mo=900)])
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO posts (id, title) VALUES (9, '취두부의 냄새')"))
    monkeypatch.setattr(kr, "_cfg", lambda: None)
    s = kr.run_refresh(engine)
    assert s["skipped_no_key"] and s["calls"] == 0 and s["auto_done"] == 1


def test_run_refresh_survives_failed_chunk(engine, monkeypatch):
    put(engine, [row(f"시드{i}", pc=900, mo=900, source="seed") for i in range(7)])
    n = {"i": 0}

    def flaky(hints, cfg=None):
        n["i"] += 1
        if n["i"] == 1:
            raise RuntimeError("boom")
        return [{"relKeyword": "신규", "monthlyPcQcCnt": 500, "monthlyMobileQcCnt": 500, "compIdx": "낮음"}]
    monkeypatch.setattr(kr, "_cfg", lambda: {"access": "a", "secret": "s", "customer": "c"})
    monkeypatch.setattr(kr, "keywordstool", flaky)
    monkeypatch.setattr(kr.time, "sleep", lambda *_: None)
    s = kr.run_refresh(engine, expand=10)
    assert s["errors"] == 1 and s["calls"] == 1
    with engine.connect() as conn:   # 실패한 묶음(앞 5개)은 확장 표시가 안 남아 내일 다시 시도된다
        assert conn.execute(text("SELECT COUNT(*) FROM keyword_radar WHERE seeded_at IS NULL AND source='seed'")).scalar() == 5


def test_load_seed_only_when_empty(engine, tmp_path):
    p = tmp_path / "seed.json"
    p.write_text('[{"keyword":"슈니첼","pc":100,"mobile":300,"comp":"낮음","source":"seed"}]', encoding="utf-8")
    with engine.begin() as conn:
        assert kr.load_seed_if_empty(conn, str(p)) == 1
        assert kr.load_seed_if_empty(conn, str(p)) == 0


def test_shipped_seed_file_is_valid():
    import json
    rows = json.load(open(kr.SEED_FILE, encoding="utf-8"))
    assert len(rows) > 1000 and all({"keyword", "pc", "mobile", "comp", "source"} <= set(r) for r in rows[:50])


@pytest.fixture()
def client(engine, monkeypatch):
    monkeypatch.setenv("ADMIN_SECRET_KEY", "adm")
    monkeypatch.setattr(kr, "_engine", engine)
    app = FastAPI()
    app.include_router(kr.router)
    return TestClient(app)


H = {"x-admin-secret": "adm"}


def test_admin_requires_secret(client):
    assert client.get("/admin/keyword-radar").status_code == 401
    assert client.get("/admin/keyword-radar", headers={"x-admin-secret": "x"}).status_code == 401
    assert client.post("/admin/keyword-radar/status", json={"keyword": "a", "status": "done"}).status_code == 401
    assert client.post("/admin/keyword-radar/run").status_code == 401


def test_admin_list_and_status_flow(client, engine):
    put(engine, [row("슈니첼", pc=1000, mo=2000), row("타진", pc=500, mo=1000)])
    r = client.get("/admin/keyword-radar?limit=20", headers=H).json()
    assert [i["keyword"] for i in r["items"]] == ["슈니첼", "타진"] and r["counts"]["candidates"] == 2
    assert client.post("/admin/keyword-radar/status", json={"keyword": "슈니첼", "status": "done"}, headers=H).status_code == 200
    r = client.get("/admin/keyword-radar", headers=H).json()
    assert [i["keyword"] for i in r["items"]] == ["타진"] and r["recent"][0]["keyword"] == "슈니첼" and r["recent"][0]["done_by"] == "manual"
    client.post("/admin/keyword-radar/status", json={"keyword": "슈니첼", "status": "open"}, headers=H)
    assert len(client.get("/admin/keyword-radar", headers=H).json()["items"]) == 2   # 되돌리기
    assert client.post("/admin/keyword-radar/status", json={"keyword": "슈니첼", "status": "bad"}, headers=H).status_code == 400
    assert client.post("/admin/keyword-radar/status", json={"keyword": "없음", "status": "done"}, headers=H).status_code == 404
