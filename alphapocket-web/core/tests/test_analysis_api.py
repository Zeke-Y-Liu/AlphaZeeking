"""M10/M11 单公司分析 API 测试（档案 CRUD + 自动同步触发语义）。

- 自带 fixture（同 test_securities / test_portfolios 约定），PG 不可达 → skip；
- 不依赖外网：自动同步经 conftest ``_no_auto_sync`` 桩 runner 记录提交参数，
  绝不产生真实 ``data_sync`` job（真实链路验证见 MANUAL-TEST-CHECKLIST M11）；
- 每用例硬删本次创建的 analysis_profiles / 影子组合 / positions / audit 行，
  避免污染运行库（测试与运行共库的既有隔离缺陷下尤为必要）。
"""
from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from applib.ctx import Ctx
from fastapi.testclient import TestClient
from sqlalchemy import delete, select, text

from app.core.config import get_settings
from app.core.errors import ErrorCode
from app.db.session import session_scope
from app.models import AnalysisProfile, AuditLog, Portfolio, Position, ResearchNote

# P0：新增 statements / valuation / announcements 三模块（默认开启）
DEFAULT_MODULES = {"fundamental": True, "industry": True, "technical": True, "news": True,
                   "statements": True, "valuation": True, "announcements": True}


# ── fixtures ────────────────────────────────────────────────────


@pytest.fixture(scope="session")
def pg_ready():
    """真实 PG 可达性探测；不可达则跳过依赖它的用例。"""
    from app.db.session import engine

    try:
        with engine.connect() as conn:
            conn.execute(text("select 1"))
    except Exception as exc:  # noqa: BLE001 - 探测失败即跳过
        pytest.skip(f"PostgreSQL 不可达：{type(exc).__name__}: {exc}")
    yield engine


@pytest.fixture
def ws_root(tmp_path, monkeypatch) -> Iterator[Path]:
    """以临时目录覆盖 workspace_root；建档物化的影子组合 JSON 落在其中。"""
    root = tmp_path / "ws"
    monkeypatch.setenv("AP_WORKSPACE_ROOT", str(root))
    get_settings.cache_clear()
    yield root
    get_settings.cache_clear()


@pytest.fixture
def seeded(pg_ready, alembic_config) -> None:
    """确保 schema 已迁移且 seed（601058.SH 等 15 标的）存在（幂等重放）。"""
    from alembic import command

    from app.seed import run_seed

    try:
        command.upgrade(alembic_config, "head")
        run_seed()
    except Exception as exc:  # noqa: BLE001 - PG 未就绪/不可用时跳过
        pytest.skip(f"seed 数据不可用（PG 未迁移？）：{type(exc).__name__}: {exc}")


@pytest.fixture
def api_client(ws_root, seeded) -> Iterator[TestClient]:
    from app.main import create_app

    with TestClient(create_app()) as client:
        yield client


@pytest.fixture
def tracked(pg_ready) -> Iterator[list[str]]:
    """收集本用例创建的 aid，结束后硬删档案 / 影子组合 / 审计行。"""
    aids: list[str] = []
    yield aids
    with session_scope() as db:
        for aid in aids:
            pid = f"shadow_{aid}"
            pf_ids = list(
                db.execute(select(Portfolio.id).where(Portfolio.pid == pid)).scalars()
            )
            if pf_ids:
                db.execute(delete(Position).where(Position.portfolio_id.in_(pf_ids)))
                db.execute(delete(Portfolio).where(Portfolio.id.in_(pf_ids)))
            db.execute(delete(ResearchNote).where(ResearchNote.aid == aid))
            db.execute(delete(AnalysisProfile).where(AnalysisProfile.aid == aid))
            db.execute(
                delete(AuditLog).where(
                    AuditLog.entity == "analysis_profile", AuditLog.entity_id == aid
                )
            )
            db.execute(
                delete(AuditLog).where(
                    AuditLog.entity == "research_note", AuditLog.entity_id == aid
                )
            )
            db.execute(
                delete(AuditLog).where(
                    AuditLog.entity == "portfolio", AuditLog.entity_id == pid
                )
            )


def _rand_aid() -> str:
    return f"ca_t{uuid.uuid4().hex[:8]}"


# ── 用例 ────────────────────────────────────────────────────────


def test_create_profile_triggers_bg_sync(api_client, tracked, _no_auto_sync) -> None:
    """M11：新建档案 → 自动提交一次增量同步 job（桩 runner 记录，不触外网）。"""
    aid = _rand_aid()

    resp = api_client.post(
        "/api/v1/analysis", json={"secid": "601058.SH", "aid": aid, "name": "触发测试"}
    )

    assert resp.status_code == 201, resp.text
    tracked.append(aid)
    body = resp.json()
    assert body["aid"] == aid
    assert body["secid"] == "601058.SH"
    assert body["shadow_pid"] == f"shadow_{aid}"
    assert body["modules"] == DEFAULT_MODULES
    assert len(_no_auto_sync) == 1, "新建档案应触发一次自动同步"
    assert _no_auto_sync[0]["type"] == "data_sync"
    assert _no_auto_sync[0]["params"] == {"mode": "incremental", "secid": None}
    assert _no_auto_sync[0]["lock"] == "sync"


def test_create_profile_unregistered_secid_no_sync(api_client, _no_auto_sync) -> None:
    """未注册标的 → 422 SECURITY_NOT_FOUND，且不触发任何自动同步。"""
    resp = api_client.post("/api/v1/analysis", json={"secid": "NOT_EXIST.SH"})

    assert resp.status_code == 422, resp.text
    assert resp.json()["code"] == ErrorCode.SECURITY_NOT_FOUND.value
    assert _no_auto_sync == [], "校验失败的建档不应触发自动同步"


def test_delete_archives_profile_and_shadow(api_client, tracked, _no_auto_sync) -> None:
    """删除档案 → 档案与影子组合级联 archived；默认列表不再可见；不追加同步。"""
    aid = _rand_aid()
    create = api_client.post(
        "/api/v1/analysis", json={"secid": "601058.SH", "aid": aid, "name": "级联测试"}
    )
    assert create.status_code == 201, create.text
    tracked.append(aid)

    resp = api_client.delete(f"/api/v1/analysis/{aid}")
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "archived"

    listing = api_client.get("/api/v1/analysis").json()
    assert all(p["aid"] != aid for p in listing), "默认列表不应包含已归档档案"

    with session_scope() as db:
        shadow = db.execute(
            select(Portfolio).where(Portfolio.pid == f"shadow_{aid}")
        ).scalar_one()
        assert shadow.status == "archived", "影子组合应级联归档"

    assert len(_no_auto_sync) == 1, "删除档案不应再触发同步（仅创建时 1 次）"


# ── P0：结构化研究笔记 ────────────────────────────────────────────

_NOTE = {
    "conclusion": {"rating": "overweight", "horizon": "6-12m", "summary": "出海产能释放 + 市占率提升"},
    "thesis": [{"id": "t1", "text": "海外工厂毛利率高于国内 5pct", "weight": "high"}],
    "evidence": [{"thesis_id": "t1", "source": "财报", "ref": "2026Q3 季报", "text": "海外收入占比 62%"}],
    "valuation": {"method": "PE", "fair_low": 12.0, "fair_high": 15.0, "upside_pct": 18.5},
    "catalysts": [{"event": "柬埔寨二期投产", "date": "2027-03-31", "impact": "high"}],
    "risks": [{"text": "海运费反弹", "severity": "medium", "monitor": "SCFI 周度"}],
    "tracking": [{"metric": "季度海外收入占比", "target": "≥60%", "current": "62%"}],
}


def test_research_note_template_then_upsert(api_client, tracked, _no_auto_sync) -> None:
    """未写过 → 空白模板（exists=false）；PUT upsert 两版；列表带评级徽章；审计双落。"""
    aid = _rand_aid()
    assert api_client.post("/api/v1/analysis", json={"secid": "601058.SH", "aid": aid}).status_code == 201
    tracked.append(aid)

    empty = api_client.get(f"/api/v1/analysis/{aid}/note")
    assert empty.status_code == 200, empty.text
    body = empty.json()
    assert body["exists"] is False and body["rating"] is None and body["updated_at"] is None
    assert set(body["content"]) == {"conclusion", "thesis", "evidence", "valuation",
                                    "catalysts", "risks", "tracking"}
    assert body["content"]["conclusion"]["rating"] == "neutral"

    created = api_client.put(f"/api/v1/analysis/{aid}/note", json=_NOTE)
    assert created.status_code == 200, created.text
    assert created.json()["exists"] is True and created.json()["rating"] == "overweight"
    assert created.json()["content"]["conclusion"]["summary"] == _NOTE["conclusion"]["summary"]

    listing = api_client.get("/api/v1/analysis").json()
    assert next(p for p in listing if p["aid"] == aid)["note_rating"] == "overweight"
    assert api_client.get(f"/api/v1/analysis/{aid}").json()["note_rating"] == "overweight"

    changed = {**_NOTE, "conclusion": {"rating": "neutral", "summary": "估值已到位"}}
    changed.pop("thesis")
    changed.pop("evidence")
    updated = api_client.put(f"/api/v1/analysis/{aid}/note", json=changed)
    assert updated.status_code == 200 and updated.json()["rating"] == "neutral"
    got = api_client.get(f"/api/v1/analysis/{aid}/note").json()
    assert got["content"]["thesis"] == [] and got["content"]["catalysts"] == _NOTE["catalysts"]

    with session_scope() as db:
        actions = sorted(db.execute(
            select(AuditLog.action).where(AuditLog.entity == "research_note", AuditLog.entity_id == aid)
        ).scalars())
        assert actions == ["create", "update"]


@pytest.mark.parametrize("bad, loc", [
    ({**_NOTE, "conclusion": {"rating": "buy"}}, "conclusion"),
    ({**_NOTE, "evidence": [{"thesis_id": "nope", "text": "x"}]}, "evidence"),
    ({**_NOTE, "valuation": {"fair_low": 20.0, "fair_high": 10.0}}, "valuation"),
    ({**_NOTE, "thesis": [{"id": "", "text": "x"}]}, "thesis"),
])
def test_research_note_validation(api_client, tracked, _no_auto_sync, bad, loc) -> None:
    """结构校验：非法评级 / 证据悬空引用 / 区间倒挂 / 空论点 id → 422 VALIDATION_ERROR。"""
    aid = _rand_aid()
    assert api_client.post("/api/v1/analysis", json={"secid": "601058.SH", "aid": aid}).status_code == 201
    tracked.append(aid)
    resp = api_client.put(f"/api/v1/analysis/{aid}/note", json=bad)
    assert resp.status_code == 422, resp.text
    assert resp.json()["code"] == ErrorCode.VALIDATION_ERROR.value
    assert any(loc in str(d.get("loc")) for d in resp.json().get("detail") or []), resp.json()
    assert api_client.get(f"/api/v1/analysis/{aid}/note").json()["exists"] is False


def test_research_note_archived_profile_readonly(api_client, tracked, _no_auto_sync) -> None:
    """归档档案：笔记仍可读，PUT → 404；未知 aid → 404。"""
    aid = _rand_aid()
    assert api_client.post("/api/v1/analysis", json={"secid": "601058.SH", "aid": aid}).status_code == 201
    tracked.append(aid)
    assert api_client.put(f"/api/v1/analysis/{aid}/note", json=_NOTE).status_code == 200
    assert api_client.delete(f"/api/v1/analysis/{aid}").status_code == 200
    assert api_client.get(f"/api/v1/analysis/{aid}/note").json()["exists"] is True
    assert api_client.put(f"/api/v1/analysis/{aid}/note", json=_NOTE).status_code == 404
    assert api_client.get("/api/v1/analysis/nope_x/note").status_code == 404


# ── P0：分析 job 新增模块（三表/估值/公告）+ 数据缺失检测 ────────────

def _write_dataset(ws_root: Path, rel: str, data: dict) -> None:
    from applib.ctx import Ctx


    target = Ctx(root=ws_root).local_repo / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _run_analysis(ws_root: Path, aid: str) -> tuple[dict, dict]:
    """直跑分析 job（预置 jobs 行满足 runs 外键），返回 ``(result, report)`` 并即时清理。"""
    from app.models import Job, Run
    from app.services import analysis as svc

    with session_scope() as db:
        job_id = f"job_p0_{aid}"
        db.add(Job(id=job_id, type="analysis", portfolio_id=svc.shadow_portfolio(db, aid).id,
                   status="running", params={"aid": aid}))
    result = svc.run_analysis_job(ws_root, aid, {}, job_id, lambda *_: None)
    report = json.loads((Ctx(root=ws_root).artifacts_dir / result["run_uid"] / "analysis_report.json")
                        .read_text(encoding="utf-8"))
    with session_scope() as db:
        db.execute(delete(Run).where(Run.run_uid == result["run_uid"]))
        db.execute(delete(Job).where(Job.id == job_id))
    return result, report


def _period(p: str, ann: str, rev: float, np_: float, ocf: float) -> dict:
    return {"period": p, "announce_date": ann,
            "income": {"revenue": rev, "cost": rev * 0.75, "np_parent": np_},
            "balance": {"total_assets": 100.0, "total_liab": 40.0, "cash": 15.0,
                        "current_assets": 50.0, "current_liab": 25.0},
            "cashflow": {"ocf": ocf, "capex": ocf * 0.5}}


def test_analysis_job_p0_modules_and_coverage(api_client, tracked, _no_auto_sync, ws_root) -> None:
    """三表/估值/公告三模块读数据面产出；``data_coverage`` 逐面给出状态与缺口清单。"""
    aid = _rand_aid()
    assert api_client.post("/api/v1/analysis", json={"secid": "601058.SH", "aid": aid}).status_code == 201
    tracked.append(aid)

    _write_dataset(ws_root, "market/daily_bars.json", {
        "601058.SH": [{"dt": "2026-11-27", "close": 12.0, "high": 12.5, "low": 11.8, "open": 12.2,
                       "pct": 0.01}] * 30 + [{"dt": "2026-11-30", "close": 12.5, "high": 13.0, "low": 12.1,
                                               "open": 12.6, "pct": 0.02}]})
    _write_dataset(ws_root, "factors/fundamental_values.json", {
        "601058.SH": {"reports": [{"period": "2026-09-30", "announce_date": "2026-10-31",
                                   "eps_ttm": 1.04, "bps": 7.0}]}})
    _write_dataset(ws_root, "factors/financial_statements.json", {
        "601058.SH": {"ccy": "CNY", "source": "sina", "periods": [
            _period("2025-12-31", "2026-04-30", 250.0, 25.0, 30.0),
            _period("2026-03-31", "2026-04-30", 60.0, 6.0, 2.0),
            _period("2025-09-30", "2025-10-31", 180.0, 18.0, 20.0),
            _period("2026-09-30", "2026-10-31", 200.0, 22.0, 24.0),
            _period("2026-12-31", "2027-04-30", 999.0, 99.0, 99.0),    # 未披露 → PIT 过滤
        ]}})
    _write_dataset(ws_root, "dim/valuation.json", {
        "601058.SH": {"pe_ttm": [["2024-01-02", 8.0], ["2025-01-02", 10.0], ["2026-11-27", 12.0]],
                      "pb": [["2026-11-27", 1.5]],
                      "total_mv": [["2026-11-27", 403.8]]}})
    _write_dataset(ws_root, "news/announcements.json", {
        "601058.SH": [{"dt": "2026-11-21", "title": "关于增资的公告", "type": "担保", "url": "https://x/a"},
                      {"dt": "2026-10-31", "title": "2026 年三季报", "type": "财务报告", "url": "https://x/b"}]})

    result, report = _run_analysis(ws_root, aid)
    assert result["summary"]["valuation_source"] == "baidu"
    assert result["summary"]["pe_ttm"] == 12.0 and result["summary"]["pb"] == 1.5
    assert result["summary"]["data_status"] == "gap"
    gaps = {g["dataset"]: g["status"] for g in result["summary"]["data_gaps"]}
    assert gaps.get("financial_statements") is None and gaps.get("valuation") is None   # ok 的不在缺口清单
    assert "announcements" not in gaps
    assert gaps["stock_news"] == "missing" and gaps["industry_index"] == "missing"

    mods = report["modules"]
    stmt = mods["statements"]
    assert stmt["available"] is True and stmt["ccy"] == "CNY"
    assert [p["period"] for p in stmt["periods"]] == ["2025-09-30", "2025-12-31", "2026-03-31", "2026-09-30"]
    latest = stmt["periods"][-1]["ratios"]
    assert latest["rev_yoy"] == pytest.approx(200.0 / 180.0 - 1, abs=1e-4)
    assert latest["np_yoy"] == pytest.approx(22.0 / 18.0 - 1, abs=1e-4)
    assert latest["gross_margin"] == pytest.approx(0.25, abs=1e-4)
    assert latest["debt_ratio"] == pytest.approx(0.4, abs=1e-4)
    assert latest["ocf_to_np"] == pytest.approx(24.0 / 22.0, abs=1e-4)
    assert latest["fcf"] == pytest.approx(12.0, abs=1e-4)
    assert stmt["ttm"]["revenue"] == pytest.approx(250.0 + 200.0 - 180.0)        # 年报 + 最新期 − 上年同期
    assert stmt["ttm"]["np_parent"] == pytest.approx(25.0 + 22.0 - 18.0)

    val = mods["valuation"]
    assert val["available"] is True and val["source"] == "baidu"
    assert val["pe_ttm"]["value"] == 12.0 and val["pe_ttm"]["pct"] == 1.0      # 历史最高 → 分位 1.0
    assert val["pb"]["value"] == 1.5 and val["total_mv"]["value"] == 403.8

    ann = mods["announcements"]
    assert ann["available"] is True and [i["title"] for i in ann["items"]] == ["关于增资的公告", "2026 年三季报"]

    cov = report["data_coverage"]
    assert cov["checks"]["financial_statements"]["status"] == "ok"
    assert cov["checks"]["valuation"]["status"] == "ok" and cov["checks"]["valuation"]["indicators"] == [
        "pb", "pe_ttm", "total_mv"]
    assert cov["checks"]["announcements"]["status"] == "ok" and cov["checks"]["announcements"]["n"] == 2
    assert cov["checks"]["daily_bars"]["status"] == "ok"


def test_analysis_job_p0_degrades_and_coverage_flags(api_client, tracked, _no_auto_sync, ws_root) -> None:
    """无三表/估值/公告数据：三模块 available=false 不使 job 失败；coverage 标 missing。"""
    aid = _rand_aid()
    assert api_client.post("/api/v1/analysis", json={"secid": "601058.SH", "aid": aid}).status_code == 201
    tracked.append(aid)
    _write_dataset(ws_root, "market/daily_bars.json", {
        "601058.SH": [{"dt": "2026-11-30", "close": 12.5, "high": 13.0, "low": 12.1, "open": 12.6,
                       "pct": 0.02}]})
    _write_dataset(ws_root, "factors/fundamental_values.json", {
        "601058.SH": {"reports": [{"period": "2026-09-30", "announce_date": "2026-10-31",
                                   "eps_ttm": 1.25, "bps": 10.0}]}})

    result, report = _run_analysis(ws_root, aid)
    assert result["summary"]["valuation_source"] == "derived"          # 无百度序列 → EPS/BPS 推导
    assert result["summary"]["pe_ttm"] == pytest.approx(10.0) and result["summary"]["pb"] == pytest.approx(1.25)
    mods = report["modules"]
    assert mods["statements"]["available"] is False and mods["announcements"]["available"] is False
    assert mods["valuation"]["pe_ttm"].get("derived") is True
    gaps = {g["dataset"]: g["status"] for g in report["data_coverage"]["gaps"]}
    assert gaps["financial_statements"] == "missing"
    assert gaps["valuation"] == "missing"                                  # 数据面缺失（推导不算已同步）
    assert gaps["announcements"] == "missing"
    assert report["data_coverage"]["status"] == "gap"
