"""单公司分析：档案 CRUD（含影子组合）+ 四模块分析 job + 消息读取。

设计要点
--------
1. **影子组合**：档案创建时自动建 ``shadow_{aid}``（单标的 100% 权重，``strategy``
   标记 ``kind="analysis_shadow"``）。回测/评估/调仓复用现有组合链路，本域不另建
   计算管道；删除档案 → 档案软删 + 影子组合级联归档。
2. **分析 job**（``type="analysis"``）：读 ``sandbox/repo`` 的数据面——
   ``factors/fundamental_values.json``（基本面）、``industry/industry_index.json``
   （行业趋势/行业现状）、``market/daily_bars.json`` + ``applib.technical``（短线超卖）、
   ``news/stock_news.json``（最新消息）、``factors/financial_statements.json``（财务三表）、
   ``dim/valuation.json``（估值）、``news/announcements.json``（公告）→ 写 artifact +
   ``runs(type="analysis")``；并附 ``data_coverage``（数据缺失检测：逐数据面给出
   ok / degraded / stale / missing / unsupported）。
3. **降级**：任一模块数据缺失 → 该模块 ``available=false`` + ``note``，绝不使 job 失败
   （与 review 的 data_risk 提示同款思路）。
"""
from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from applib.ctx import Ctx, new_run_id
from applib.industry import match_sw_l1
from applib.technical import oversold_score
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.errors import AppError, ErrorCode
from app.db.session import session_scope
from app.models import AnalysisProfile, AuditLog, Portfolio, Position, Run, Security
from app.services import portfolios as pf_svc
from app.services.artifacts import put_run_artifacts

logger = logging.getLogger("app.analysis")

AUDIT_ENTITY = "analysis_profile"
AUDIT_ACTOR = "system"
SHADOW_KIND = "analysis_shadow"
DEFAULT_MODULES: dict[str, bool] = {
    "fundamental": True, "industry": True, "technical": True, "news": True,
    "statements": True, "valuation": True, "announcements": True,
}
NEWS_LIMIT = 10
ANNOUNCE_LIMIT = 20
STMT_PERIODS = 8
# 数据缺失检测：各数据面「最新时点」落后 as_of 超过该天数 → stale
STALE_DAYS = {"daily_bars": 7, "fundamentals": 200, "announcements": 365}
# 基金类品种：无财务三表 / PE·PB 口径不适用 → coverage 标 unsupported 而非 missing
FUND_ASSET_TYPES = {"ETF", "LOF", "FUND"}

_AID_AUTO_RE = re.compile(r"^ca_(\d+)$")


# ── 通用 ────────────────────────────────────────────────────────


def _load_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def shadow_pid(aid: str) -> str:
    """档案的影子组合 pid（单标的 100% 组合）。"""
    return f"shadow_{aid}"


def suggest_aid(db: Session) -> str:
    """自动生成 ``ca_<n>``（n = 现有最大编号 + 1）。"""
    existing = set(
        db.execute(select(AnalysisProfile.aid).where(AnalysisProfile.aid.like("ca_%"))).scalars()
    )
    nums = [int(m.group(1)) for aid in existing if (m := _AID_AUTO_RE.match(aid))]
    n = max(nums, default=0) + 1
    while f"ca_{n}" in existing:
        n += 1
    return f"ca_{n}"


def _audit(db: Session, aid: str, action: str, payload: dict[str, Any]) -> None:
    db.add(AuditLog(entity=AUDIT_ENTITY, entity_id=aid, action=action,
                    actor=AUDIT_ACTOR, payload=payload))


def get_or_404(db: Session, aid: str, *, include_archived: bool = True) -> AnalysisProfile:
    profile = db.execute(
        select(AnalysisProfile).where(AnalysisProfile.aid == aid)
    ).scalar_one_or_none()
    if profile is None or (not include_archived and profile.status != "active"):
        raise AppError(ErrorCode.NOT_FOUND, f"分析档案不存在：{aid}")
    return profile


def to_out(profile: AnalysisProfile, *, latest_run: dict[str, Any] | None = None,
           note_rating: str | None = None) -> dict[str, Any]:
    return {
        "id": profile.id,
        "aid": profile.aid,
        "secid": profile.secid,
        "name": profile.name,
        "note": profile.note,
        "modules": profile.modules or {},
        "status": profile.status,
        "shadow_pid": shadow_pid(profile.aid),
        "note_rating": note_rating,
        "created_at": profile.created_at,
        "updated_at": profile.updated_at,
        "latest_run": latest_run,
    }


def latest_run_of(db: Session, portfolio_id: int) -> dict[str, Any] | None:
    """影子组合最近一次 run（分析 job 落在此组合下）。"""
    return pf_svc.latest_run(db, portfolio_id)


def _module_flags(modules: dict[str, Any] | None) -> dict[str, bool]:
    merged = dict(DEFAULT_MODULES)
    for k, v in (modules or {}).items():
        if k in merged:
            merged[k] = bool(v)
    return merged


def list_profiles(db: Session, *, include_archived: bool = False) -> list[AnalysisProfile]:
    """档案列表（默认仅 active，按 id 升序）。"""
    stmt = select(AnalysisProfile).order_by(AnalysisProfile.id)
    if not include_archived:
        stmt = stmt.where(AnalysisProfile.status == "active")
    return list(db.execute(stmt).scalars().all())


# ── CRUD ────────────────────────────────────────────────────────

def create_profile(
    db: Session,
    *,
    secid: str,
    name: str | None,
    note: str | None,
    modules: dict[str, Any] | None,
    aid: str | None,
    settings: Settings,
) -> AnalysisProfile:
    """建档案 + 影子组合（单标的 100%）；标的必须已注册。"""
    security = db.execute(select(Security).where(Security.secid == secid)).scalar_one_or_none()
    if security is None:
        raise AppError(ErrorCode.SECURITY_NOT_FOUND, "标的不存在或未注册",
                       detail={"missing_secids": [secid]})

    aid = aid or suggest_aid(db)
    if db.execute(select(AnalysisProfile.id).where(AnalysisProfile.aid == aid)).scalar_one_or_none():
        raise AppError(ErrorCode.VALIDATION_ERROR, f"aid 已存在：{aid}",
                       detail={"field": "aid", "conflict": aid})
    pid = shadow_pid(aid)
    pf_svc.ensure_pid_available(db, pid)

    profile = AnalysisProfile(
        aid=aid,
        secid=secid,
        name=name or f"{security.name} · 单公司分析",
        note=note,
        modules=_module_flags(modules),
        status="active",
    )
    db.add(profile)
    db.flush()

    portfolio = Portfolio(
        pid=pid,
        name=f"{profile.name}（影子组合）",
        note=f"单公司分析 {aid} 的影子组合：{secid} 100% 权重，供回测/评估复用",
        base_ccy="CNY",
        strategy={"kind": SHADOW_KIND, "aid": aid},
        status="active",
    )
    db.add(portfolio)
    db.flush()
    db.add(Position(portfolio_id=portfolio.id, secid=secid, weight=100))
    _audit(db, aid, "create", {"aid": aid, "secid": secid, "name": profile.name,
                               "modules": profile.modules, "shadow_pid": pid})
    db.commit()
    db.refresh(profile)

    secmap = pf_svc.validate_securities(db, [secid])
    pf_svc.materialize(portfolio, [(secid, Decimal("100"))], secmap, settings)
    _trigger_bg_sync()                   # 新建档案：标的行情自动拉取（尽力而为）
    return profile


def _trigger_bg_sync() -> None:
    """新建分析档案后自动触发一次增量同步（尽力而为，绝不阻断创建响应）。

    与 portfolios.create 的后台同步同款：universe=PG securities 全集，
    sync 互斥/熔断 → 静默跳过（详情页「拉取行情」与数据页手动入口兜底）。
    """
    try:
        from app.api.v1.data import _run_sync
        from app.main import get_job_runner_sync

        runner = get_job_runner_sync()
        runner.submit(type="data_sync", params={"mode": "incremental", "secid": None},
                      portfolio_id=None, fn=_run_sync, lock="sync")
    except Exception:                    # noqa: BLE001 - 尽力而为，创建成功是红线
        pass


def update_profile(
    db: Session,
    profile: AnalysisProfile,
    *,
    name: str | None,
    note: str | None,
    modules: dict[str, Any] | None,
) -> AnalysisProfile:
    if name is None and note is None and modules is None:
        raise AppError(ErrorCode.VALIDATION_ERROR, "无更新字段")
    changed: dict[str, Any] = {}
    if name is not None:
        profile.name = name
        changed["name"] = name
    if note is not None:
        profile.note = note
        changed["note"] = note
    if modules is not None:
        profile.modules = _module_flags(modules)
        changed["modules"] = profile.modules
    _audit(db, profile.aid, "update", changed)
    db.commit()
    db.refresh(profile)
    return profile


def archive_profile(db: Session, profile: AnalysisProfile) -> AnalysisProfile:
    """软删档案 + 级联归档影子组合（组合记录保留，回测产物仍可追溯）。"""
    profile.status = "archived"
    pf = db.execute(
        select(Portfolio).where(Portfolio.pid == shadow_pid(profile.aid))
    ).scalar_one_or_none()
    if pf is not None:
        pf.status = "archived"
    _audit(db, profile.aid, "delete", {"aid": profile.aid, "shadow_pid": shadow_pid(profile.aid)})
    db.commit()
    db.refresh(profile)
    return profile


def shadow_portfolio(db: Session, aid: str) -> Portfolio:
    pid = shadow_pid(aid)
    pf = db.execute(select(Portfolio).where(Portfolio.pid == pid)).scalar_one_or_none()
    if pf is None:
        raise AppError(ErrorCode.NOT_FOUND, f"影子组合不存在：{pid}")
    return pf


# ── 四模块分析 ──────────────────────────────────────────────────

def _ret(closes: list[float], n: int) -> float | None:
    if len(closes) <= n or not closes[-1 - n]:
        return None
    return round(closes[-1] / closes[-1 - n] - 1, 4)


def _ma(values: list[float], n: int) -> float | None:
    if len(values) < n:
        return None
    return sum(values[-n:]) / n


def _fundamental(repo: Path, secid: str, as_of: str) -> dict[str, Any]:
    fund = _load_json(repo / "factors" / "fundamental_values.json", {})
    reps = (fund.get(secid) or {}).get("reports") or []
    avail = [r for r in reps if (r.get("announce_date") or "") <= as_of]
    avail.sort(key=lambda r: r.get("period") or "")
    if not avail:
        return {"available": False, "note": "无可用财报（未拉取或标的无财报数据）"}

    def pick(r: dict) -> dict[str, Any]:
        return {
            "period": r.get("period"),
            "announce_date": r.get("announce_date"),
            "revenue": r.get("revenue"),
            "net_profit": r.get("net_profit"),
            "roe": r.get("roe"),
            "rev_growth": r.get("rev_g"),
            "np_growth": r.get("np_g"),
            "margin": r.get("margin"),
            "eps_ytd": r.get("eps_ytd"),
            "eps_ttm": r.get("eps_ttm"),
            "bps": r.get("bps"),
        }

    recent = [pick(r) for r in avail[-4:]]
    latest = recent[-1]
    return {
        "available": True,
        "as_of": as_of,
        "reports": recent,
        "latest": latest,
        "trend": {
            "roe": latest.get("roe"),
            "rev_growth": latest.get("rev_growth"),
            "np_growth": latest.get("np_growth"),
            "margin": latest.get("margin"),
            "roe_prev": recent[-2].get("roe") if len(recent) > 1 else None,
        },
        "periods_n": len(avail),
    }


def _industry(repo: Path, security: Security, bars: list[dict]) -> dict[str, Any]:
    index = _load_json(repo / "industry" / "industry_index.json", {})
    if not index:
        return {"available": False, "note": "行业指数数据未就绪（请先完成数据同步）"}

    label = security.industry or ""
    board = match_sw_l1(label)
    if board not in index:
        board = next((k for k in index if k and (k in label or (label and label in k))), None)
    if board is None:
        return {"available": False, "note": f"行业未归一（标注：{label or '无'}）",
                "available_boards": sorted(index)}

    rows = index[board]
    closes = [r["close"] for r in rows if r.get("close") is not None]
    amounts = [r["amount"] for r in rows if r.get("amount") is not None]
    stock_closes = [b["close"] for b in bars if b.get("close") is not None]
    stock_ret20 = _ret(stock_closes, 20)
    board_ret20 = _ret(closes, 20)
    ma5, ma60 = _ma(amounts, 5), _ma(amounts, 60)
    return {
        "available": True,
        "board": board,
        "label": label,
        "as_of": rows[-1]["dt"] if rows else None,
        "ret_20d": board_ret20,
        "ret_60d": _ret(closes, 60),
        "close": closes[-1] if closes else None,
        "amount_ma5": round(ma5, 2) if ma5 else None,
        "amount_ma60": round(ma60, 2) if ma60 else None,
        "amount_ratio_5_60": round(ma5 / ma60, 3) if (ma5 and ma60) else None,
        "stock_ret_20d": stock_ret20,
        "relative_strength_20d": (round(stock_ret20 - board_ret20, 4)
                                  if (stock_ret20 is not None and board_ret20 is not None) else None),
        "bars_n": len(rows),
    }


def _technical(bars: list[dict]) -> dict[str, Any]:
    if not bars:
        return {"available": False, "note": "无行情数据"}
    tech = oversold_score(bars[-250:])
    tech.update({"available": True, "as_of": bars[-1]["dt"], "close": bars[-1].get("close")})
    return tech


def _news(repo: Path, security: Security, limit: int = NEWS_LIMIT) -> dict[str, Any]:
    news = _load_json(repo / "news" / "stock_news.json", {})
    items = news.get(security.secid) or []
    if not items:
        note = ("该标的暂无新闻（东财新闻源已覆盖 A/港/美股；可尝试刷新或先完成数据同步）"
                if security.market != "A" else "暂无新闻（可尝试刷新）")
        return {"available": False, "note": note, "items": []}
    return {"available": True, "items": items[:limit], "count": len(items)}


# ── P0 数据完整度：财务三表 / 估值 / 公告 + 数据缺失检测 ─────────────────

def _div(num: Any, den: Any) -> float | None:
    try:
        return round(float(num) / float(den), 4)
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def _growth(cur: Any, prev: Any) -> float | None:
    return _div(_sub(cur, prev), prev)


def _sub(a: Any, b: Any) -> Any:
    return a - b if (a is not None and b is not None) else None


def _stmt_np(inc: dict[str, Any]) -> Any:
    return inc.get("np_parent") if inc.get("np_parent") is not None else inc.get("net_profit")


def _stmt_ratios(p: dict[str, Any], prev: dict[str, Any] | None) -> dict[str, Any]:
    """单期比率（累计口径；``prev`` = 上年同期 → 同比）。缺失科目 → None，不臆造。"""
    inc, bal, cf = p["income"], p["balance"], p["cashflow"]
    rev, np_ = inc.get("revenue"), _stmt_np(inc)
    ocf, capex = cf.get("ocf"), cf.get("capex")
    if capex is not None:                       # 美股上游以负数表示流出 → 统一为正
        capex = abs(capex)
    prev_inc = (prev or {}).get("income") or {}
    equity = bal.get("equity_parent") if bal.get("equity_parent") is not None else bal.get("equity_total")
    return {
        "rev_yoy": _growth(rev, prev_inc.get("revenue")),
        "np_yoy": _growth(np_, _stmt_np(prev_inc)),
        "gross_margin": _div(_sub(rev, inc.get("cost")), rev),
        "op_margin": _div(inc.get("op_profit"), rev),
        "net_margin": _div(np_, rev),
        "rd_ratio": _div(inc.get("rd_expense"), rev),
        "debt_ratio": _div(bal.get("total_liab"), bal.get("total_assets")),
        "current_ratio": _div(bal.get("current_assets"), bal.get("current_liab")),
        "ar_to_rev": _div(bal.get("ar"), rev),
        "goodwill_to_equity": _div(bal.get("goodwill"), equity),
        "cash_to_assets": _div(bal.get("cash"), bal.get("total_assets")),
        "ocf_to_np": _div(ocf, np_),
        "fcf": _sub(ocf, capex),
        "capex_to_ocf": _div(capex, ocf),
    }


def _stmt_ttm(periods: list[dict[str, Any]]) -> dict[str, Any]:
    """TTM（利润表/现金流累计口径）：最近年报 + 最新期 − 上年同期；最新期即年报 → 直接取。"""
    last = periods[-1]
    annual = last if last["period"][5:] == "12-31" else next(
        (p for p in reversed(periods) if p["period"][5:] == "12-31"), None)
    if annual is None:
        return {}
    if annual is last:
        base, cur, prev = None, last, None
    else:
        y = int(last["period"][:4])
        cur = last
        prev = next((p for p in periods if p["period"] == f"{y - 1}-{last['period'][5:]}"), None)
        base = annual
        if prev is None:
            return {}
    out = {}
    for key, grp, field in (("revenue", "income", "revenue"), ("np_parent", "income", None),
                            ("ocf", "cashflow", "ocf")):
        v = _stmt_np(cur["income"]) if field is None else cur[grp].get(field)
        if base is not None:
            b = _stmt_np(base["income"]) if field is None else base[grp].get(field)
            pv = _stmt_np(prev["income"]) if field is None else prev[grp].get(field)
            v = _sub(_add(v, b), pv)
        if v is not None:
            out[key] = v
    out["as_of_period"] = cur["period"]
    return out


def _add(a: Any, b: Any) -> Any:
    return a + b if (a is not None and b is not None) else None


def _statements(repo: Path, secid: str, as_of: str) -> dict[str, Any]:
    """财务三表研究视图（``factors/financial_statements.json``）：近 N 期 + 比率 + TTM。"""
    entry = _load_json(repo / "factors" / "financial_statements.json", {}).get(secid) or {}
    periods = [p for p in (entry.get("periods") or [])
               if (p.get("announce_date") or "") <= as_of]
    periods.sort(key=lambda p: p.get("period") or "")
    if not periods:
        return {"available": False, "note": "无三表数据（未同步或该标的无财务报表，如 ETF/基金）"}
    by_period = {p["period"]: p for p in periods}
    rows = []
    for p in periods[-STMT_PERIODS:]:
        y = int(p["period"][:4])
        prev = by_period.get(f"{y - 1}{p['period'][4:]}")
        rows.append({
            "period": p["period"], "announce_date": p.get("announce_date"),
            "income": {k: v for k, v in p["income"].items() if v is not None},
            "balance": {k: v for k, v in p["balance"].items() if v is not None},
            "cashflow": {k: v for k, v in p["cashflow"].items() if v is not None},
            "ratios": _stmt_ratios(p, prev),
        })
    return {
        "available": True, "ccy": entry.get("ccy"), "source": entry.get("source"),
        "note": "金额为上游原币口径（未折算）；A股/港股为年初至今累计口径，美股仅年报",
        "as_of": rows[-1]["announce_date"], "periods": rows, "periods_n": len(periods),
        "ttm": _stmt_ttm(periods),
    }


def _pctl(series: list, value: Any, since: str | None = None) -> int | None:
    vals = [v for d, v in series if v is not None and v > 0 and (since is None or d >= since)]
    return round(sum(1 for v in vals if v <= value) / len(vals), 4) if (vals and value is not None) else None


def _valuation(repo: Path, secid: str, as_of: str, bars: list[dict]) -> dict[str, Any]:
    """估值：百度序列（PE_TTM/PB/总市值 + 历史分位）；无序列 → 由 EPS_TTM/BPS 与收盘价推导。"""
    data = _load_json(repo / "dim" / "valuation.json", {}).get(secid) or {}
    five_y = f"{int(as_of[:4]) - 5}{as_of[4:]}"

    def last(key: str) -> tuple[str | None, Any]:
        pts = [(d, v) for d, v in data.get(key, []) if d <= as_of and v is not None]
        return pts[-1] if pts else (None, None)

    def pack(key: str) -> dict[str, Any]:
        d, v = last(key)
        series = data.get(key) or []
        return {"value": v, "date": d, "pct": _pctl(series, v), "pct_5y": _pctl(series, v, five_y),
                "hist_n": len(series), "hist_from": series[0][0] if series else None}

    pe, pb, mv = pack("pe_ttm"), pack("pb"), pack("total_mv")
    source = "baidu" if (pe["value"] is not None or pb["value"] is not None) else None
    if pe["value"] is None or pb["value"] is None:
        close = (bars[-1].get("close") if bars else None)
        reps = (_load_json(repo / "factors" / "fundamental_values.json", {}).get(secid) or {}).get("reports") or []
        avail = [r for r in reps if (r.get("announce_date") or "") <= as_of]
        rep = avail[-1] if avail else {}
        if pe["value"] is None:
            pe.update({"value": _div(close, rep.get("eps_ttm")), "date": bars[-1]["dt"] if bars else None,
                       "derived": True})
        if pb["value"] is None:
            pb.update({"value": _div(close, rep.get("bps")), "date": bars[-1]["dt"] if bars else None,
                       "derived": True})
        if pe["value"] is not None or pb["value"] is not None:
            source = "derived"
    if source is None:
        return {"available": False, "note": "无估值数据（未同步估值序列，且无 EPS/BPS 可推导）"}
    return {
        "available": True, "source": source, "as_of": pe["date"] or pb["date"],
        "pe_ttm": pe, "pb": pb,
        "total_mv": {**mv, "unit": "亿元"},
        "note": ("百度股市通口径；分位 = 当前值在历史序列中的分位（pct 全历史 / pct_5y 近五年）"
                 if source == "baidu" else
                 "无独立估值序列（美股未接入百度估值）：PE/PB 由收盘价 ÷ 最新 EPS_TTM/BPS 推导，无历史分位"),
    }


def _announcements(repo: Path, secid: str, market: str | None,
                   limit: int = ANNOUNCE_LIMIT) -> dict[str, Any]:
    """公司公告（``news/announcements.json``，仅 A 股接入）。"""
    if market != "A":
        return {"available": False, "items": [], "reason": "unsupported",
                "note": "港/美股无公开个股公告接口（仅 A 股接入）"}
    items = _load_json(repo / "news" / "announcements.json", {}).get(secid) or []
    if not items:
        return {"available": False, "items": [], "reason": "missing",
                "note": "暂无公告数据（随数据同步拉取，窗口近 180 日）"}
    return {"available": True, "items": items[:limit], "count": len(items), "latest": items[0].get("dt")}


def _data_coverage(repo: Path, secid: str, market: str | None, as_of: str,
                   bars: list[dict], asset_type: str | None = None) -> dict[str, Any]:
    """数据缺失检测：逐数据面给出 ``ok / degraded / stale / missing / unsupported`` 与时点。

    - ``missing``：数据集内无该标的（未同步 / 上游无覆盖）；
    - ``stale``：最新时点落后 as_of 超过 ``STALE_DAYS``；
    - ``degraded``：有数据但口径受限（如美股三表仅年报、估值靠推导）；
    - ``unsupported``：该市场/品种无公开接口或口径不适用（结构性缺失，透明声明而非静默）。
    """
    is_fund = asset_type in FUND_ASSET_TYPES
    ref = date.fromisoformat(as_of[:10])

    def lag(latest: str | None) -> int | None:
        return (ref - date.fromisoformat(latest[:10])).days if latest else None

    checks: dict[str, dict[str, Any]] = {}

    def put(name: str, status: str, **kw: Any) -> None:
        checks[name] = {"status": status, **kw}

    def sec(name: str, rel: str) -> Any:
        return _load_json(repo / rel, {}).get(secid)

    last_bar = bars[-1]["dt"] if bars else None
    d = lag(last_bar)
    put("daily_bars", "missing" if d is None else ("stale" if d > STALE_DAYS["daily_bars"] else "ok"),
        as_of=last_bar, n=len(bars))

    reps = (sec("fundamentals", "factors/fundamental_values.json") or {}).get("reports") or []
    latest = reps[-1] if reps else None
    d = lag(latest.get("announce_date") if latest else None)
    put("fundamentals", "missing" if d is None else ("stale" if d > STALE_DAYS["fundamentals"] else "ok"),
        as_of=latest.get("announce_date") if latest else None, period=latest.get("period") if latest else None,
        n=len(reps))

    stmt = sec("financial_statements", "factors/financial_statements.json")
    if not (stmt or {}).get("periods"):
        put("financial_statements", "unsupported" if is_fund else "missing",
            note="基金/ETF 无财务三表" if is_fund else "未同步到三表数据（或标的无财务报表）")
    elif market == "US":
        put("financial_statements", "degraded", note="美股三表仅年报口径（上游限制）",
            as_of=stmt["periods"][-1].get("announce_date"), n=len(stmt["periods"]))
    else:
        put("financial_statements", "ok", as_of=stmt["periods"][-1].get("announce_date"),
            n=len(stmt["periods"]))

    val = sec("valuation", "dim/valuation.json")
    if val:
        put("valuation", "ok", as_of=(val.get("pe_ttm") or val.get("pb") or [[None]])[-1][0],
            indicators=sorted(val))
    elif is_fund:
        put("valuation", "unsupported", note="基金/ETF 无 PE/PB 口径（不接入估值序列）")
    elif market == "US":
        put("valuation", "degraded", note="美股未接入百度估值：以 EPS/BPS 推导 PE/PB，无历史分位")
    else:
        put("valuation", "missing", note="未同步到估值序列（百度股市通）")

    ann = sec("announcements", "news/announcements.json")
    if market != "A":
        put("announcements", "unsupported", note="港/美股无公开个股公告接口")
    elif ann:
        d = lag(ann[0].get("dt"))
        put("announcements", "stale" if (d is None or d > STALE_DAYS["announcements"]) else "ok",
            as_of=ann[0].get("dt"), n=len(ann))
    else:
        put("announcements", "missing", note="未同步到公告数据（窗口近 180 日）")

    if market != "A":
        put("industry_index", "unsupported", note="行业指数仅覆盖 A 股申万板块")
    elif _load_json(repo / "industry" / "industry_index.json", {}):
        put("industry_index", "ok")
    else:
        put("industry_index", "missing", note="行业指数数据未同步")

    news = sec("stock_news", "news/stock_news.json")
    put("stock_news", "ok" if news else "missing", n=len(news or []),
        note=None if news else "暂无新闻（可手动刷新）")

    gaps = [{"dataset": k, "status": v["status"],
             **({"note": v["note"]} if v.get("note") else {})}
            for k, v in checks.items() if v["status"] != "ok"]
    return {"status": "ok" if not gaps else "gap",
            "checks": checks, "gaps": gaps}


def run_analysis_job(
    ws_root: Path,
    aid: str,
    params: dict[str, Any],
    job_id: str | None,
    progress: Callable[[int, str], None],
) -> dict[str, Any]:
    """分析 job：四模块 → artifact + runs(type="analysis")。"""
    with session_scope() as db:
        profile = get_or_404(db, aid)
        portfolio = shadow_portfolio(db, aid)
        security = db.execute(
            select(Security).where(Security.secid == profile.secid)
        ).scalar_one_or_none()
        if security is None:
            raise AppError(ErrorCode.SECURITY_NOT_FOUND, "标的不存在或未注册")
        portfolio_id = portfolio.id
        modules = _module_flags(profile.modules)
        secid, name = profile.secid, profile.name
        sec_payload = {
            "secid": security.secid, "name": security.name, "market": security.market,
            "asset_type": security.asset_type, "industry": security.industry,
            "currency": security.currency,
        }

    ctx = Ctx(root=Path(ws_root))
    repo = ctx.local_repo
    bars = (_load_json(repo / "market" / "daily_bars.json", {}) or {}).get(secid) or []
    as_of = bars[-1]["dt"] if bars else date.today().isoformat()

    out: dict[str, Any] = {"aid": aid, "secid": secid, "name": name, "as_of": as_of,
                           "security": sec_payload, "modules": {}}
    steps = [("fundamental", "基本面", lambda: _fundamental(repo, secid, as_of)),
             ("industry", "行业趋势", lambda: _industry(repo, security_stub(sec_payload), bars)),
             ("technical", "短线超卖", lambda: _technical(bars)),
             ("news", "最新消息", lambda: _news(repo, security_stub(sec_payload))),
             ("statements", "财务三表", lambda: _statements(repo, secid, as_of)),
             ("valuation", "估值", lambda: _valuation(repo, secid, as_of, bars)),
             ("announcements", "公司公告",
              lambda: _announcements(repo, secid, sec_payload.get("market")))]
    total = max(1, sum(1 for k, _, _ in steps if modules.get(k)))
    done = 0
    for key, label, fn in steps:
        if not modules.get(key):
            out["modules"][key] = {"available": False, "note": "模块已关闭"}
            continue
        progress(int(10 + 70 * done / total), f"计算{label}")
        try:
            out["modules"][key] = fn()
        except Exception as exc:  # noqa: BLE001 - 单模块失败降级，不使 job 失败
            logger.exception("分析模块 %s 失败（降级）", key)
            out["modules"][key] = {"available": False, "note": f"模块计算失败：{exc}"}
        done += 1

    # 数据缺失检测（P0）：始终执行，不随模块开关
    try:
        out["data_coverage"] = _data_coverage(repo, secid, sec_payload.get("market"), as_of, bars,
                                              sec_payload.get("asset_type"))
    except Exception as exc:  # noqa: BLE001 - 检测失败不影响分析产物
        logger.exception("数据缺失检测失败（降级）")
        out["data_coverage"] = {"status": "gap", "checks": {}, "gaps": [{"dataset": "coverage",
                                                                       "status": "error", "note": str(exc)}]}

    # artifact + runs
    progress(85, "写入产物")
    run_uid = new_run_id("run")
    art_dir = ctx.artifacts_dir / run_uid
    art_dir.mkdir(parents=True, exist_ok=True)
    (art_dir / "analysis_report.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    files = {p.name: p for p in sorted(art_dir.glob("*")) if p.is_file()}
    keys = put_run_artifacts(run_uid, files)

    tech = out["modules"].get("technical") or {}
    ind = out["modules"].get("industry") or {}
    summary = {
        "aid": aid, "secid": secid, "name": name, "as_of": as_of,
        "oversold": tech.get("oversold"),
        "technical_score": tech.get("score"),
        "rsi": tech.get("rsi"),
        "industry_board": ind.get("board"),
        "industry_ret_20d": ind.get("ret_20d"),
        "news_count": (out["modules"].get("news") or {}).get("count", 0),
        "pe_ttm": ((out["modules"].get("valuation") or {}).get("pe_ttm") or {}).get("value"),
        "pb": ((out["modules"].get("valuation") or {}).get("pb") or {}).get("value"),
        "valuation_source": (out["modules"].get("valuation") or {}).get("source"),
        "data_status": (out.get("data_coverage") or {}).get("status"),
        "data_gaps": (out.get("data_coverage") or {}).get("gaps", []),
        "available_modules": [k for k, v in out["modules"].items() if (v or {}).get("available")],
    }
    progress(95, "写入运行记录")
    with session_scope() as db:
        db.add(Run(
            run_uid=run_uid, job_id=job_id, portfolio_id=portfolio_id,
            type="analysis", as_of=date.fromisoformat(as_of[:10]) if as_of else None,
            summary=summary, artifact_keys=keys,
        ))
    return {"run_uid": run_uid, "artifact_keys": keys, "summary": summary}


class security_stub:
    """轻量标的视图（避免跨事务持有 ORM 对象）。"""

    def __init__(self, payload: dict[str, Any]) -> None:
        self.secid = payload["secid"]
        self.name = payload.get("name")
        self.market = payload.get("market")
        self.asset_type = payload.get("asset_type")
        self.industry = payload.get("industry")
        self.currency = payload.get("currency")


def read_news(repo: Path, secid: str, limit: int = NEWS_LIMIT) -> dict[str, Any]:
    """直读新闻数据集（不跑 job）；无数据 → available=false + 原因。"""
    news = _load_json(repo / "news" / "stock_news.json", {})
    items = news.get(secid) or []
    if not items:
        return {"secid": secid, "available": False, "items": [],
                "note": "暂无新闻数据（可调用刷新接口或先完成数据同步）"}
    return {"secid": secid, "available": True, "items": items[:limit], "count": len(items)}
