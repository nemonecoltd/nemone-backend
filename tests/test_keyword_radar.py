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


def test_candidates_seeds_first_then_related_each_by_volume(engine):
    put(engine, [row("연관큼", pc=5000, mo=5000), row("시드작음", pc=100, mo=300, source="seed"), row("시드큼", pc=500, mo=900, source="seed"), row("연관작음", pc=200, mo=300)])
    with engine.connect() as conn:
        got = [c["keyword"] for c in kr.candidates(conn)]
    assert got == ["시드큼", "시드작음", "연관큼", "연관작음"]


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


def test_pick_seeds_only_chosen_seeds_by_volume_and_skips_done(engine):
    put(engine, [row("큰연관", pc=2000, mo=2000), row("작은시드", pc=300, mo=300, source="seed"), row("큰시드", pc=700, mo=900, source="seed"),
                 row("확장끝", pc=900, mo=900, source="seed"), row("제외", pc=900, mo=900, source="seed"), row("높음", pc=900, mo=900, comp="높음", source="seed"),
                 row("중간", pc=900, mo=900, comp="중간", source="seed"), row("거대", pc=20000, mo=20000, source="seed")])
    with engine.begin() as conn:
        conn.execute(text("UPDATE keyword_radar SET seeded_at=:n WHERE keyword='확장끝'"), {"n": NOW})
        conn.execute(text("UPDATE keyword_radar SET status='skip' WHERE keyword='제외'"))
        seeds = kr.pick_seeds(conn, 10)
    assert seeds == ["큰시드", "작은시드"]      # 연관 키워드(큰연관)는 다시 확장하지 않는다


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
    put(engine, [row("락사", pc=900, mo=900, source="seed"), row("새연관", pc=500, mo=500)])   # 새연관은 연관 키워드라 확장 대상이 아님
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
    assert calls == [["락사"]] and s["calls"] == 1 and s["upserted"] == 2 and s["auto_done"] == 1
    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM keyword_radar WHERE seeded_at IS NOT NULL")).scalar() == 1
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
    r = client.get("/admin/keyword-radar?limit=20&tier=auto", headers=H).json()
    assert [i["keyword"] for i in r["items"]] == ["슈니첼", "타진"] and r["counts"]["candidates"] == 2
    assert client.post("/admin/keyword-radar/status", json={"keyword": "슈니첼", "status": "done"}, headers=H).status_code == 200
    r = client.get("/admin/keyword-radar?tier=auto", headers=H).json()
    assert [i["keyword"] for i in r["items"]] == ["타진"] and r["recent"][0]["keyword"] == "슈니첼" and r["recent"][0]["done_by"] == "manual"
    client.post("/admin/keyword-radar/status", json={"keyword": "슈니첼", "status": "open"}, headers=H)
    assert len(client.get("/admin/keyword-radar?tier=auto", headers=H).json()["items"]) == 2   # 되돌리기
    assert client.post("/admin/keyword-radar/status", json={"keyword": "슈니첼", "status": "bad"}, headers=H).status_code == 400
    assert client.post("/admin/keyword-radar/status", json={"keyword": "없음", "status": "done"}, headers=H).status_code == 404


def test_candidates_tiers_manual_always_shown_auto_only_related(engine):
    put(engine, [row("시드", pc=500, mo=900, source="seed"), row("시드중간", pc=500, mo=900, comp="중간", source="seed"),
                 row("직접높음", pc=10, mo=20, comp="높음", source="manual"),       # manual은 기준과 무관하게 표시(검색 수 30이어도 저장되도록 아래서 직접 삽입)
                 row("연관", pc=800, mo=900), row("연관중간", pc=800, mo=900, comp="중간")])
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO keyword_radar (keyword,total,pc,mobile,comp,source,first_seen,measured_at) VALUES ('직접작음',30,10,20,'높음','manual',:n,:n)"), {"n": NOW})
    with engine.connect() as conn:
        man = [c["keyword"] for c in kr.candidates(conn, 100, "manual")]
        auto = [c["keyword"] for c in kr.candidates(conn, 100, "auto")]
        allc = [c["keyword"] for c in kr.candidates(conn, 100)]
        cnt = kr.counts(conn)
    assert man == ["시드", "직접작음"] and auto == ["연관"]
    assert allc == ["시드", "직접작음", "연관"] and cnt["manual"] == 2 and cnt["auto"] == 1


def test_pick_seeds_includes_manual_first_regardless_of_filters(engine):
    put(engine, [row("시드큼", pc=700, mo=900, source="seed")])
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO keyword_radar (keyword,total,pc,mobile,comp,source,first_seen,measured_at) VALUES ('직접작음',30,10,20,'높음','manual',:n,:n)"), {"n": NOW})
        assert kr.pick_seeds(conn, 10) == ["직접작음", "시드큼"]


def test_add_manual_measures_normalizes_promotes_and_reopens(engine, monkeypatch):
    put(engine, [row("락사", pc=100, mo=300), row("타진", pc=100, mo=300)])       # 연관으로 이미 있음
    with engine.begin() as conn:
        conn.execute(text("UPDATE keyword_radar SET status='skip', seeded_at=:n WHERE keyword='타진'"), {"n": NOW})
    calls = []

    def fake(hints, cfg=None):
        calls.append(list(hints))
        out = [{"relKeyword": "락사", "monthlyPcQcCnt": 1000, "monthlyMobileQcCnt": 1700, "compIdx": "낮음"},
               {"relKeyword": "타진", "monthlyPcQcCnt": "< 10", "monthlyMobileQcCnt": 3000, "compIdx": "낮음"},
               {"relKeyword": "락사맛집", "monthlyPcQcCnt": 400, "monthlyMobileQcCnt": 600, "compIdx": "중간"}]
        return out
    monkeypatch.setattr(kr, "keywordstool", fake)
    monkeypatch.setattr(kr.time, "sleep", lambda *_: None)
    res = kr.add_manual(engine, ["락 사", "타진", "타진", "없는음식", " "], cfg={"x": 1})
    assert calls == [["락사", "타진", "없는음식"]]                                  # 공백 제거·중복 제거·빈 값 제외, 한 묶음
    by = {r["keyword"]: r for r in res}
    assert by["락사"]["total"] == 2700 and by["락사"]["measured"] and by["타진"]["total"] == 3005
    assert by["없는음식"]["total"] == 0 and by["없는음식"]["measured"] is False      # 네이버 측정값 없음 — 그래도 수동 탭에 들어간다
    with engine.connect() as conn:
        r = conn.execute(text("SELECT source, status, seeded_at FROM keyword_radar WHERE keyword='타진'")).fetchone()
        assert tuple(r) == ("manual", "open", None)                                 # 승격 + 제외였던 것 다시 열림 + 확장 대상 복귀
        assert conn.execute(text("SELECT source FROM keyword_radar WHERE keyword='락사맛집'")).scalar() == "related"   # 함께 온 연관어는 자동 탭 재료로
        assert "없는음식" in [c["keyword"] for c in kr.candidates(conn, 100, "manual")]


def test_add_manual_caps_at_20_and_chunks_by_5(engine, monkeypatch):
    calls = []
    monkeypatch.setattr(kr, "keywordstool", lambda h, cfg=None: calls.append(list(h)) or [])
    monkeypatch.setattr(kr.time, "sleep", lambda *_: None)
    res = kr.add_manual(engine, [f"음식{i}" for i in range(30)], cfg={"x": 1})
    assert len(res) == 20 and [len(c) for c in calls] == [5, 5, 5, 5]


def test_admin_add_and_tier_api(client, engine, monkeypatch):
    assert client.post("/admin/keyword-radar/add", json={"keywords": ["락사"]}, headers=H).status_code == 503   # 서버 키 없음
    monkeypatch.setattr(kr, "_cfg", lambda: {"access": "a", "secret": "s", "customer": "c"})
    monkeypatch.setattr(kr, "keywordstool", lambda h, cfg=None: [{"relKeyword": "락사", "monthlyPcQcCnt": 500, "monthlyMobileQcCnt": 700, "compIdx": "중간"}])
    monkeypatch.setattr(kr.time, "sleep", lambda *_: None)
    r = client.post("/admin/keyword-radar/add", json={"keywords": ["락사"]}, headers=H)
    assert r.status_code == 200 and r.json()["results"][0]["total"] == 1200
    man = client.get("/admin/keyword-radar?tier=manual", headers=H).json()
    assert [i["keyword"] for i in man["items"]] == ["락사"] and man["counts"]["manual"] == 1       # 경쟁 중간이어도 직접 추가는 보인다
    assert client.get("/admin/keyword-radar?tier=auto", headers=H).json()["items"] == []
    assert client.get("/admin/keyword-radar?tier=bad", headers=H).status_code == 400
    assert client.post("/admin/keyword-radar/add", json={"keywords": ["락사"]}).status_code == 401
