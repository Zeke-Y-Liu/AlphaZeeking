"""因子引擎测试：单 SQL 引擎（PIT 模板 + 窗口量价 + PIT 自连接）与路由拒绝。

P2 收敛：qlib_expr / python_udf 两套后端已下线，其示例定义改写为等价 SQL；
原三引擎的黄金断言（动量首值 / 窗口历史 / 截面排名 / EPS 同比修正）原样保留，
用于证明 SQL 改写与旧后端数值口径一致。

运行：``cd alphapocket && python -m pytest tests/test_factorlib_engines.py -q``
"""
from __future__ import annotations

from datetime import date

import pytest

from factorlib.engine import EngineError, SqlEngine, get_engine
from factorlib.registry import load_factor


def _rows_by_dt(rows):
    out = {}
    for r in rows:
        out.setdefault(str(r["dt"]), {})[r["secid"]] = r
    return out


def _repo_of(db):
    return db.parent / "repo"


# ── SQL 引擎：val_pe_ttm（PIT 模板）─────────────────────
def test_sql_engine_golden_spot(fl_db, golden):
    db, _ = fl_db
    meta = load_factor(_repo_of(db), "val_pe_ttm")
    rows = get_engine(meta).run(db, date(2021, 1, 4), date(2021, 6, 30))
    by_dt = _rows_by_dt(rows)
    for case in golden["cases"]:
        r = by_dt[case["dt"]][case["secid"]]
        assert r["value"] == pytest.approx(case["expected"], rel=1e-9)
        assert r["value"] == pytest.approx(case["close"] / case["ttm_eps"], rel=1e-9)  # 独立算术
        assert str(r["used_period"]) == case["used_period"]
        assert str(r["used_announce"]) == case["used_announce"]
        assert r["used_announce"] <= r["dt"]               # PIT 红线：公告日不晚于取值日


def test_sql_engine_loss_making_absent(fl_db):
    """S07 自 2021-05-28（Q1'21 公告）起 ttm_eps = -0.15 → PE 缺席。"""
    db, _ = fl_db
    meta = load_factor(_repo_of(db), "val_pe_ttm")
    rows = get_engine(meta).run(db, date(2021, 1, 4), date(2021, 6, 30))
    s07 = {str(r["dt"]) for r in rows if r["secid"] == "600007.SH" and r["value"] is not None}
    assert "2021-05-27" in s07 and not any(d >= "2021-05-28" for d in s07)


def test_sql_engine_requires_output_columns(fl_db):
    db, _ = fl_db
    meta = load_factor(_repo_of(db), "val_pe_ttm")
    bad = type(meta)(**{**meta.to_dict(),
                        "sql": "SELECT dt, secid FROM fl_daily_bar "
                               "WHERE dt BETWEEN $start AND $end",
                        "source_path": None})
    with pytest.raises(EngineError, match="缺少列"):
        get_engine(bad).run(db, date(2021, 4, 29), date(2021, 4, 29))


# ── SQL 窗口量价因子（原 qlib_expr 示例改写）──────────────
def test_sql_mom_first_value_and_value(fl_db):
    """Ref 20：前 20 个交易日无值；首值日 2021-02-01。
    CP1（01-29）已跳档 → 02-01 的 Ref 落在 01-04（上一平台）：值 = (9.5+i)/(9+i) - 1。"""
    db, _ = fl_db
    meta = load_factor(_repo_of(db), "mom_20d_fl")
    rows = get_engine(meta).run(db, date(2021, 1, 4), date(2021, 6, 30))
    dts = {str(r["dt"]) for r in rows if r["value"] is not None}
    assert not any(d < "2021-02-01" for d in dts)
    first = {r["secid"]: r["value"] for r in rows
             if str(r["dt"]) == "2021-02-01" and r["value"] is not None}
    assert len(first) == 10
    for i in range(1, 11):
        assert first[f"6000{i:02d}.SH"] == pytest.approx((9.5 + i) / (9 + i) - 1)
    # 02-26 是 CP2 跳档日：close = 10+i，Ref20 落在 01-29（CP1 平台 9.5+i）→ 跳档算术
    jump = {r["secid"]: r["value"] for r in rows
            if str(r["dt"]) == "2021-02-26" and r["value"] is not None}
    assert len(jump) == 10
    for i in range(1, 11):
        assert jump[f"6000{i:02d}.SH"] == pytest.approx((10 + i) / (9.5 + i) - 1)
    # 06-30 深处平台 4（Ref20 = 06-02，同为平台 4）→ 恰为 0.0
    flat = [r["value"] for r in rows
            if str(r["dt"]) == "2021-06-30" and r["value"] is not None]
    assert len(flat) == 10 and all(v == pytest.approx(0.0, abs=1e-12) for v in flat)


def test_sql_window_sees_pre_start_history(fl_db):
    """历史截断修复：区间仅 5 日（2021-02-01..05），lag(20) 仍取到 1 月 K 线 → 无 NULL 截断。"""
    db, _ = fl_db
    meta = load_factor(_repo_of(db), "mom_20d_fl")
    rows = get_engine(meta).run(db, date(2021, 2, 1), date(2021, 2, 5))
    assert len(rows) == 50                                  # 10 股 × 5 日，全部有值
    for r in rows:
        i = int(r["secid"][4:6])
        assert r["value"] == pytest.approx((9.5 + i) / (9 + i) - 1)


def _mom_reference(db, near, far):
    """独立 Python 算术：P(t−near)/P(t−far) − 1（合成库仅 128 个交易日/股，252 窗口在库内无值）。"""
    import duckdb

    con = duckdb.connect(str(db), read_only=True)
    try:
        bars = con.execute("SELECT secid, dt, close FROM fl_daily_bar ORDER BY secid, dt").fetchall()
    finally:
        con.close()
    hist: dict = {}
    expect = {}
    for secid, dt, close in bars:
        hist.setdefault(secid, []).append((str(dt), close))
        seq = hist[secid]
        if len(seq) > far:                                 # lag(close, n) 需要 n+1 根 K 线
            expect[(seq[-1][0], secid)] = seq[-(near + 1)][1] / seq[-(far + 1)][1] - 1
    return expect


@pytest.mark.parametrize("fid,near,far", [("mom_6_1", 21, 126), ("mom_12_1", 21, 252)])
def test_sql_mom_jt_matches_reference(fl_db, fid, near, far):
    """JT 动量（原 qlib_expr）改写为 lag 窗口：与独立 Python 算术逐行对拍，PIT 元数据豁免为空。"""
    db, _ = fl_db
    expect = _mom_reference(db, near, far)
    meta = load_factor(_repo_of(db), fid)
    rows = [r for r in get_engine(meta).run(db, date(2021, 1, 4), date(2021, 6, 30))
            if r["value"] is not None]
    assert len(rows) == len(expect)
    if fid == "mom_6_1":
        assert rows                                        # 128 日库内 126 窗口有值（非空验证）
    for r in rows:
        assert r["value"] == pytest.approx(expect[(str(r["dt"]), r["secid"])])
        assert r["used_period"] is None and r["used_announce"] is None   # 量价因子 PIT 豁免


def test_sql_signal_rank_range(fl_db):
    db, _ = fl_db
    meta = load_factor(_repo_of(db), "sig_mom20_rank_fl")
    rows = get_engine(meta).run(db, date(2021, 2, 1), date(2021, 6, 30))
    assert rows and all(0.0 <= r["value"] <= 1.0 for r in rows)
    # 截面语义：首日（02-01）平台内各股动量两两不同 → 截面极值为 0.0 / 1.0
    first = {r["secid"]: r["value"] for r in rows if str(r["dt"]) == "2021-02-01"}
    assert len(first) == 10
    assert min(first.values()) == pytest.approx(0.0) and max(first.values()) == pytest.approx(1.0)


# ── SQL PIT 自连接（原 python_udf 示例改写）─────────────────
def test_sql_eps_revise_golden_spot(fl_db, golden):
    """PIT 在 SQL 自连接内自持：晚公告组 2021-04-30 仍用年报（修正值 0.0），早公告组已切 Q1（0.10）。"""
    db, _ = fl_db
    meta = load_factor(_repo_of(db), "eps_revise_fl")
    rows = get_engine(meta).run(db, date(2021, 1, 4), date(2021, 6, 30))
    by_dt = _rows_by_dt(rows)
    r = by_dt["2021-04-30"]["600001.SH"]
    assert r["value"] == pytest.approx(0.35 - 0.25)         # Q1'21 vs Q1'20 eps_ytd
    assert str(r["used_period"]) == "2021-03-31"
    assert str(r["used_announce"]) == "2021-04-30"
    r6 = by_dt["2021-04-30"]["600006.SH"]
    assert r6["value"] == pytest.approx(0.0)                # 年报 vs 去年年报
    assert str(r6["used_period"]) == "2020-12-31"
    # CP1：全部为 0.00（2020Q3 vs 2019Q3 同值）
    assert all(by_dt["2021-01-29"][s]["value"] == pytest.approx(0.0)
               for s in by_dt["2021-01-29"])


def test_sql_eps_revise_pit_self_enforced(fl_db):
    """输出的 used_announce 全部 <= dt（审计主检查在数据面成立的先决条件）。"""
    db, _ = fl_db
    meta = load_factor(_repo_of(db), "eps_revise_fl")
    rows = get_engine(meta).run(db, date(2021, 1, 4), date(2021, 6, 30))
    assert rows and all(r["used_announce"] <= r["dt"] for r in rows)
    assert all(r["used_period"] is not None for r in rows)


def test_sql_eps_revise_matches_reference(fl_db):
    """独立 Python 参考（原 UDF 算法）逐行对拍：值 / used_period / used_announce 全等。"""
    import duckdb

    db, _ = fl_db
    con = duckdb.connect(str(db), read_only=True)
    try:
        bars = con.execute("SELECT secid, dt FROM fl_daily_bar ORDER BY secid, dt").fetchall()
        reports = con.execute(
            "SELECT secid, period, announce_date, eps_ytd FROM fl_fin_report "
            "ORDER BY secid, period").fetchall()
    finally:
        con.close()
    by_secid: dict = {}
    for secid, period, ann, eps in reports:
        by_secid.setdefault(secid, []).append((str(period)[:10], str(ann)[:10], eps))
    expect = {}
    for secid, dt in bars:
        d = str(dt)[:10]
        cur = None
        for period, ann, eps in by_secid.get(secid, []):
            if ann <= d and (cur is None or period > cur[0]):
                cur = (period, ann, eps)
        if cur is None:
            continue
        py = f"{int(cur[0][:4]) - 1}{cur[0][4:10]}"
        prev = None
        for period, ann, eps in by_secid.get(secid, []):
            if period == py and ann <= d:
                prev = eps
        if prev is None or cur[2] is None or prev is None:
            continue
        expect[(d, secid)] = (cur[2] - prev, cur[0], cur[1])
    meta = load_factor(_repo_of(db), "eps_revise_fl")
    rows = get_engine(meta).run(db, date(2021, 1, 4), date(2021, 6, 30))
    assert len(rows) == len(expect)
    for r in rows:
        v, period, ann = expect[(str(r["dt"]), r["secid"])]
        assert r["value"] == pytest.approx(v)
        assert (str(r["used_period"]), str(r["used_announce"])) == (period, ann)


# ── 引擎路由：仅 sql，其余拒绝 ──────────────────────────
def test_get_engine_routes_by_meta(fl_repo):
    for fid in ("val_pe_ttm", "mom_20d_fl", "sig_mom20_rank_fl", "eps_revise_fl"):
        assert type(get_engine(load_factor(fl_repo, fid))) is SqlEngine
    m = load_factor(fl_repo, "val_pe_ttm")
    for gone in ("excel", "python_udf", "qlib_expr"):       # 已下线后端按未知引擎拒绝
        m.engine = gone
        with pytest.raises(EngineError, match="未知引擎"):
            get_engine(m)
