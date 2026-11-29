"""P1-a Brinson 归因（``applib/backtest.py`` close 路径 ``attribution``）回归。

口径锁定：
- 逐日 Σ(配置+选择+交互)+交易成本 = r_p − r_b（精确，含 CASH 组）；
- 两级 Carino 链接：按组合计 + 交易成本 = ``excess.total``；各期合计 = 该期主动收益；
- 基准组配置效应恒 0；Σw≠1 → 显式 CASH 组；单组退化（超额全部落在选择效应）；
- 基准缺失 / next_vwap 路径 → ``None``；渲染含归因节且其后各节序号顺延。

纯合成数据，不依赖 PG / 外网。
"""
from __future__ import annotations

import math
from datetime import date, timedelta

import pytest
from applib import backtest as BT


def _dates(n: int, start: str = "2024-01-02") -> list[str]:
    d0 = date.fromisoformat(start)
    return [(d0 + timedelta(days=i)).isoformat() for i in range(n)]


def _wave(base: float, amp: float, period: float, n: int = 70) -> list[float]:
    return [round(base + amp * math.sin(i / period), 6) for i in range(n)]


def _bars(spec: dict[str, list[float | None]]) -> dict:
    """{secid: [日收益...]} → bars（日期跨 3 个月，触发 2 次月度再平衡）。"""
    dts = _dates(max(len(v) for v in spec.values()))
    return {s: [{"dt": dts[i], "pct": p} for i, p in enumerate(v)] for s, v in spec.items()}


def _pf(secids: list[str]) -> dict:
    return {"id": "attr", "name": "归因测试", "positions": [{"secid": s, "name": s} for s in secids]}


BENCH = "510300.SH"
# 四标的跨三市场：A 股（含基准）/ 港股 / 美股
BARS_4 = _bars({
    BENCH: _wave(0.0004, 0.008, 5.0),
    "513100.SH": _wave(0.0009, 0.011, 7.0),
    "00700.HK": _wave(-0.0003, 0.016, 4.0),
    "AAPL.US": _wave(0.0012, 0.013, 9.0),
})


def _tot(row: dict) -> float:
    return row["allocation"] + row["selection"] + row["interaction"]


# ── 单日分解：手算对账 ──────────────────────────────────────────


def test_brinson_day_manual_with_cash():
    """w={A:0.5, HK:0.3}（现金 0.2），r={A:+2%, HK:−1%}，r_b=+1%：逐项手算精确。"""
    w = {"510300.SH": 0.5, "00700.HK": 0.3}
    r = {"510300.SH": 0.02, "00700.HK": -0.01}
    gmap = {"510300.SH": "A", "00700.HK": "HK"}
    out = BT._brinson_day(w, r, gmap, "A", 0.01)
    assert set(out) == {"A", "HK", "CASH"}
    assert out["A"]["allocation"] == 0.0 and out["A"]["selection"] == pytest.approx(0.01)
    assert out["A"]["interaction"] == pytest.approx(-0.005)          # (0.5−1)×(2%−1%)
    assert out["HK"]["allocation"] == pytest.approx(-0.003)          # 0.3×(0−1%)：持有非基准组的配置拖累
    assert out["HK"]["selection"] == 0.0 and out["HK"]["interaction"] == pytest.approx(-0.003)
    assert out["CASH"]["allocation"] == pytest.approx(-0.002)        # 0.2×(0−1%)
    assert out["CASH"]["interaction"] == 0.0
    total = sum(_tot(v) for v in out.values())
    pr = 0.5 * 0.02 + 0.3 * -0.01
    assert total == pytest.approx(pr - 0.01, abs=1e-15)
    assert out["CASH"]["wp"] == pytest.approx(0.2) and out["A"]["wp"] == 0.5


def test_brinson_day_no_cash_when_fully_invested():
    w = {"510300.SH": 0.5, "00700.HK": 0.5}
    r = {"510300.SH": 0.01, "00700.HK": -0.02}
    out = BT._brinson_day(w, r, {"510300.SH": "A", "00700.HK": "HK"}, "A", 0.01)
    assert "CASH" not in out


def test_default_group_by_market_suffix():
    g = BT._default_group
    assert g("510300.SH") == "A" and g("000001.SZ") == "A"
    assert g("00700.HK") == "HK" and g("AAPL.US") == "US" and g("XYZ.XY") == "其他"


# ── 集成：跨市场四标的（等权、月度再平衡、含佣金）────────────────


@pytest.fixture(scope="module")
def bt4() -> dict:
    return BT.run_backtest(BARS_4, _pf(list(BARS_4)), benchmark_secid=BENCH)


def test_groups_and_bench_group(bt4):
    att = bt4["attribution"]
    assert [g["group"] for g in att["groups"]] == ["A", "HK", "US"]      # 无 CASH（满仓）
    assert att["benchmark_group"] == "A" and att["group_by"] == "market"
    assert att["group_of"] == {"510300.SH": "A", "513100.SH": "A", "00700.HK": "HK", "AAPL.US": "US"}
    assert att["groups"][0]["w_bench"] == 1.0 and att["groups"][1]["w_bench"] == 0.0
    # 基准组配置效应恒 0（rb,g = r_b）；平均权重和为 1
    assert abs(att["groups"][0]["allocation"]) < 1e-15
    assert sum(g["avg_weight"] for g in att["groups"]) == pytest.approx(1.0, abs=1e-9)
    assert att["groups"][0]["avg_active_weight"] == pytest.approx(
        att["groups"][0]["avg_weight"] - 1.0, abs=1e-12)


def test_linked_total_equals_excess(bt4):
    """按组合计 + 交易成本 = excess.total（Carino 链接，算术超额）。"""
    att = bt4["attribution"]
    assert att["active_total"] == pytest.approx(bt4["excess"]["total"], abs=1e-12)
    got = sum(g["total"] for g in att["groups"]) + att["cost"]
    assert got == pytest.approx(bt4["excess"]["total"], abs=1e-12)
    assert att["cost"] < 0                                   # 佣金只拖累
    assert all(p["cost"] <= 0 for p in att["periods"])
    # 窗口与「累计收益」同基期：首个交易日收盘净值为基期
    assert att["start"] == bt4["series"][1][0] and att["end"] == bt4["end"]
    assert att["n_days"] == bt4["n_days"] - 1


def test_periods_reconcile_and_cover_window(bt4):
    """各期 Σ(组效应)+成本 = 该期主动收益；各期拼接恰好覆盖归因窗口且首尾衔接。"""
    att = bt4["attribution"]
    ps = att["periods"]
    assert len(ps) == att["n_periods"] == bt4["n_rebalances"]   # 月度含区间末月 → 每期均以再平衡日收尾
    for p in ps:
        assert sum(_tot(g) for g in p["groups"]) + p["cost"] == pytest.approx(p["active"], abs=1e-12)
        assert p["active"] == pytest.approx(p["port_ret"] - p["bench_ret"], abs=1e-15)
        for g in p["groups"]:
            assert g["total"] == pytest.approx(_tot(g), abs=1e-15)
            assert abs(g["w_start"]) <= 1.0 and abs(g["w_end"]) <= 1.0
    assert ps[0]["start"] == att["start"] and ps[-1]["end"] == att["end"]
    for k in range(1, len(ps)):                             # 期间首尾衔接、不重叠
        assert ps[k - 1]["end"] < ps[k]["start"]
    # 组合各期复利 = 全期组合收益（与基准各期复利同理）
    rp = math.prod(1 + p["port_ret"] for p in ps) - 1
    rb = math.prod(1 + p["bench_ret"] for p in ps) - 1
    assert rp == pytest.approx(att["port_total"], abs=1e-12)
    assert rb == pytest.approx(att["bench_total"], abs=1e-12)


def test_single_group_degenerates_to_selection():
    """组合与基准同组（全部 A 股、满权）→ 配置 = 交互 = 0，超额全部落在选择效应。"""
    bars = _bars({BENCH: _wave(0.0002, 0.006, 5.0), "511260.SH": _wave(0.0004, 0.003, 11.0)})
    bt = BT.run_backtest(bars, _pf(list(bars)), benchmark_secid=BENCH, cost_bps=0.0)
    att = bt["attribution"]
    assert [g["group"] for g in att["groups"]] == ["A"]
    g = att["groups"][0]
    assert abs(g["allocation"]) < 1e-15 and abs(g["interaction"]) < 1e-15
    assert g["selection"] == pytest.approx(bt["excess"]["total"], abs=1e-12)
    assert abs(att["cost"]) < 1e-15
    assert att["active_total"] == pytest.approx(bt["excess"]["total"], abs=1e-15)


def test_cash_group_when_under_invested():
    """rule_fn 仅投 60%（A 30% / HK 30%）→ CASH 组（基准权重 0）；基准上行时 HK/CASH 配置效应为负。"""
    bars = _bars({BENCH: _wave(0.0005, 0.002, 6.0), "513100.SH": _wave(0.0004, 0.009, 5.0),
                  "00700.HK": _wave(0.0003, 0.009, 8.0)})
    def rule(d):
        return {"513100.SH": 0.3, "00700.HK": 0.3}
    bt = BT.run_backtest(bars, _pf(list(bars)), benchmark_secid=BENCH, rule_fn=rule)
    att = bt["attribution"]
    groups = {g["group"]: g for g in att["groups"]}
    assert set(groups) == {"A", "HK", "CASH"}
    assert groups["CASH"]["w_bench"] == 0.0
    assert 0.35 < groups["CASH"]["avg_weight"] < 0.45
    assert groups["CASH"]["selection"] == 0.0 and groups["CASH"]["interaction"] == 0.0
    assert groups["CASH"]["allocation"] < 0 and groups["HK"]["allocation"] < 0
    assert sum(g["avg_weight"] for g in att["groups"]) == pytest.approx(1.0, abs=1e-9)
    assert sum(g["total"] for g in att["groups"]) + att["cost"] == pytest.approx(
        bt["excess"]["total"], abs=1e-12)


def test_custom_groups_override():
    pf = _pf(list(BARS_4))
    bt = BT.run_backtest(BARS_4, pf, benchmark_secid=BENCH,
                         groups={"AAPL.US": "科技", "00700.HK": "科技"})
    att = bt["attribution"]
    assert att["group_by"] == "custom"
    assert [g["group"] for g in att["groups"]] == ["A", "科技"]
    assert att["group_of"]["AAPL.US"] == "科技" and att["group_of"]["513100.SH"] == "A"
    assert sum(g["total"] for g in att["groups"]) + att["cost"] == pytest.approx(
        bt["excess"]["total"], abs=1e-12)


def test_buyhold_single_period_and_drift():
    """buyhold → 仅 1 期；期末漂移权重 = 期末实际漂移权重（target_weights）。"""
    pf = _pf(list(BARS_4))
    bt = BT.run_backtest(BARS_4, pf, benchmark_secid=BENCH, rebalance="buyhold")
    att = bt["attribution"]
    assert att["n_periods"] == 1 and abs(att["cost"]) < 1e-12
    p = att["periods"][0]
    assert p["start"] == att["start"] and p["end"] == att["end"]
    # 期初权重 = 期初等权经首个交易日（基期日，归因窗口外）漂移后的权重
    r0 = {s: BARS_4[s][0]["pct"] for s in BARS_4}
    pr0 = sum(r0.values()) / len(r0)
    w1 = {s: 0.25 * (1 + r0[s]) / (1 + pr0) for s in BARS_4}
    for g in p["groups"]:
        members = [s for s, x in att["group_of"].items() if x == g["group"]]
        assert g["w_start"] == pytest.approx(sum(w1[s] for s in members), abs=1e-12)
        assert g["w_end"] == pytest.approx(sum(bt["target_weights"][s] for s in members), abs=1e-12)
    drift = {g["group"]: g["w_end"] - g["w_start"] for g in p["groups"]}
    for g in att["groups"]:                                  # 单期：平均漂移 = 该期漂移
        assert g["avg_drift"] == pytest.approx(drift[g["group"]], abs=1e-12)
    assert p["active"] == pytest.approx(bt["excess"]["total"], abs=1e-12)


def test_zero_returns_and_portfolio_equals_benchmark():
    """组合 = 基准本身、含全零收益日（ln diff = 0 分支）：全部效应为 0，不除零。"""
    bars = _bars({BENCH: [0.0, 0.01, 0.0, -0.01, 0.0, 0.02],
                  "510500.SH": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0]})
    bt = BT.run_backtest(bars, _pf([BENCH]), benchmark_secid=BENCH, rebalance="buyhold")
    att = bt["attribution"]
    assert abs(att["active_total"]) < 1e-15 and all(abs(g["total"]) < 1e-15 for g in att["groups"])
    bt2 = BT.run_backtest(bars, _pf(list(bars)), benchmark_secid=BENCH, rebalance="daily")
    att2 = bt2["attribution"]
    assert sum(g["total"] for g in att2["groups"]) + att2["cost"] == pytest.approx(
        bt2["excess"]["total"], abs=1e-12)
    assert all(p["active"] == pytest.approx(
        sum(_tot(g) for g in p["groups"]) + p["cost"], abs=1e-12) for p in att2["periods"])


# ── 降级 / 渲染 ─────────────────────────────────────────────────


def test_attribution_none_without_benchmark_or_on_vwap_path():
    bars = _bars({"600100.SH": [0.01, -0.02, 0.03], BENCH: [0.01, 0.01, 0.01]})
    pf = _pf(["600100.SH"])
    assert BT.run_backtest(bars, pf, benchmark_secid="999999.XX")["attribution"] is None
    # next_vwap：份额制路径需 OHLCV（VWAP = amount/volume = close，落在日内可行域）
    px, prev = [], None
    for r in bars["600100.SH"]:
        close = 10.0 * (1 + r["pct"])
        px.append({"dt": r["dt"], "pct": r["pct"], "close": close, "open": prev or close,
                   "high": close * 1.01, "low": close * 0.99, "volume": 1_000_000,
                   "amount": close * 1_000_000})
        prev = close
    bt = BT.run_backtest({"600100.SH": px}, pf, benchmark_secid=BENCH, exec_mode="next_vwap",
                         rule_fn=lambda d: {"600100.SH": 1.0})
    assert bt["attribution"] is None


def test_render_sections_and_numbering(bt4):
    md, html = BT.render_md(bt4), BT.render_html(bt4, "<style></style>")
    for txt in ("收益归因", "持仓期基准偏离", "交易成本"):
        assert txt in md and txt in html
    assert "## ④ 收益归因" in md and "⑤ 收益归因" in html
    assert "## ⑤ 假设与局限" in md and "⑥ 假设与局限" in html
    assert "None" not in md and "None" not in html
    # 无归因（基准缺失）→ 不出归因节，序号不变
    nb = BT.run_backtest(BARS_4, _pf(list(BARS_4)), benchmark_secid="999999.XX")
    assert "收益归因" not in BT.render_md(nb) and "收益归因" not in BT.render_html(nb, "")
    assert "## ④ 假设与局限" in BT.render_md(nb) and "⑤ 假设与局限" in BT.render_html(nb, "")


def test_factor_report_numbering_shifts_after_attribution():
    """因子报告（factor_spec 在场）在归因节之后各节顺延一位；无归因时保持原序号。"""
    def mk(att):
        s = [("2024-01-02", 1.0), ("2024-01-03", 1.01), ("2024-01-04", 1.02)]
        rets = [s[i][1] / s[i - 1][1] - 1 for i in range(1, 3)]
        return {"portfolio": "p", "portfolio_name": "n", "strategy": "equal", "rebalance": "monthly",
                "start": s[0][0], "end": s[-1][0], "n_days": 2, "n_rebalances": 0, "rf": 0.0,
                "series": s, "strategy_metrics": BT._metrics(s, rets), "benchmark": None,
                "excess": {"total": None, "cagr": None}, "monthly": {}, "yearly": {},
                "cost": {"n": 0, "total": 0.0, "avg_turnover": 0.0, "events": []},
                "factor_spec": {"factors": []}, "attribution": att}
    att4 = BT.run_backtest(BARS_4, _pf(list(BARS_4)))["attribution"]
    md = BT.render_md(mk(None))
    assert "## ⑤ 年度收益分布" in md and "## ④ 假设与局限" in md
    md2 = BT.render_md(mk(att4))
    assert "## ⑥ 年度收益分布" in md2 and "## ⑤ 假设与局限" in md2
    html2 = BT.render_html(mk(att4), "")
    assert "⑦ 年度收益分布" in html2 and "⑥ 假设与局限" in html2 and "⑤ 收益归因" in html2
