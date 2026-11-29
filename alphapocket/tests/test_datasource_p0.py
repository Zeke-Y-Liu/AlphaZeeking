"""P0 数据完整度：三表研究视图 / 估值 / 公告 数据集（applib.datasource）离线回归

覆盖（不联网，ak 以假对象注入）：
- ``statements_from_wide``（A股新浪宽表：列名映射、真实公告日 YYYYMMDD→ISO、币种、缺列→None）；
- ``statements_from_long``（港/美东财长表：STD_ITEM_CODE 映射、未知代码忽略）；
- ``_finish_statements``（起始期截断、公告日兜底 = 报告期+披露窗口、剔除全空期）；
- ``_fetch_a_statement_frames`` 与 ``_fetch_a_statements`` 共用宽表（同一标的不重复请求）；
- ``_fetch_hk_statements`` / ``_fetch_us_statements``：单表失败 → 该组缺省，不阻断；
- ``_fetch_valuation``：A股 → 估值 + market_cap（自 start 起）；港股 → 仅估值；
  单指标失败 → 缺省；三指标全缺 → 标的跳过；
- ``_fetch_announcements``：倒序截断、单标的失败跳过。

运行：``cd alphapocket && python -m pytest tests/test_datasource_p0.py -q``
"""
from __future__ import annotations

import pandas as pd
import pytest

from applib import datasource as DS


def _ak(monkeypatch, **funcs):
    """构造假 akshare 模块：缺失接口一律抛错（确保只调用被注入的接口）。"""
    class FakeAk:
        def __getattr__(self, name):
            raise AssertionError(f"unexpected ak.{name}")
    ak = FakeAk()
    for name, fn in funcs.items():
        setattr(ak, name, fn)
    monkeypatch.setattr(DS, "_retry", lambda fn, *a, **k: fn())
    monkeypatch.setattr(DS.time, "sleep", lambda *_: None)
    return ak


# ── 宽表（A股）──────────────────────────────────────────────────

def test_statements_from_wide_maps_cols_announce_and_ccy():
    frames = {
        "income": pd.DataFrame([{"报告日": "20250930", "公告日期": "20261031", "币种": "CNY",
                                 "营业总收入": "30885123603.56", "营业成本": 23202634110.97,
                                 "研发费用": None}]),
        "balance": pd.DataFrame([{"报告日": "20250930", "公告日期": "20261031", "币种": "CNY",
                                  "资产总计": 5.3e10, "负债合计": 2.9e10}]),
    }
    periods, ccy = DS.statements_from_wide(frames, DS.A_STMT_VIEW_COLS)
    rec = periods["2025-09-30"]
    assert ccy == "CNY"
    assert rec["announce_date"] == "2026-10-31"            # 真实公告日
    assert rec["income"]["revenue"] == 30885123603.56
    assert rec["income"]["cost"] == 23202634110.97
    assert rec["income"]["rd_expense"] is None               # 缺值 → None
    assert rec["balance"]["total_assets"] == 5.3e10
    assert rec["cashflow"] == {}                             # 未提供的表 → 空
    assert all(rec[g].get("pretax_profit") is None for g in ("income",))   # 缺列 → None


def test_finish_statements_cutoff_fallback_and_drop_empty():
    periods = {
        "2018-12-31": DS._stmt_record({}, "2018-12-31"),
        "2025-12-31": {"period": "2025-12-31", "announce_date": None, "income": {"revenue": 1.0},
                       "balance": {}, "cashflow": {}},
        "2026-03-31": {"period": "2026-03-31", "announce_date": "2026-04-28", "income": {},
                       "balance": {}, "cashflow": {}},                       # 全空期 → 剔除
        "2026-09-30": {"period": "2026-09-30", "announce_date": "2026-10-31", "income": {},
                       "balance": {"total_assets": 2.0}, "cashflow": {}},
    }
    out = DS._finish_statements(periods, lo="2019-01-01", lag_days=DS.PIT_LAG_DAYS,
                                ccy="CNY", source="sina")
    assert out["ccy"] == "CNY" and out["source"] == "sina"
    assert [r["period"] for r in out["periods"]] == ["2025-12-31", "2026-09-30"]
    assert out["periods"][0]["announce_date"] == "2026-04-30"   # 年报兜底：+120d（4 月底披露截止）
    assert out["periods"][1]["announce_date"] == "2026-10-31"   # 真实公告日不被覆盖


def test_fetch_a_frames_shared_with_key_items(monkeypatch):
    calls = []

    def fake(stock, symbol):
        calls.append((stock, symbol))
        return pd.DataFrame([{"报告日": "20250930", "公告日期": "20261031", "币种": "CNY",
                              "营业总收入": 100.0, "净利润": 10.0, "资产总计": 50.0,
                              "货币资金": 20.0, "经营活动产生的现金流量净额": 8.0}])
    ak = _ak(monkeypatch, stock_financial_report_sina=fake)
    frames = DS._fetch_a_statement_frames(ak, "sh600000")
    key_items = DS._fetch_a_statements(ak, "sh600000", frames)
    view = DS._a_statements(frames, "2019")
    assert len(calls) == 3                                     # 三表各 1 次，研究视图零额外请求
    assert set(frames) == {"income", "balance", "cashflow"}
    assert key_items["2025-09-30"]["revenue"] == 100.0
    assert view["periods"][0]["income"]["revenue"] == 100.0
    assert view["periods"][0]["cashflow"]["ocf"] == 8.0


def test_fetch_a_frames_single_table_failure(monkeypatch):
    def fake(stock, symbol):
        if symbol == "现金流量表":
            raise RuntimeError("boom")
        return pd.DataFrame([{"报告日": "20250930", "营业总收入": 1.0}])
    ak = _ak(monkeypatch, stock_financial_report_sina=fake)
    frames = DS._fetch_a_statement_frames(ak, "sh600000")
    assert set(frames) == {"income", "balance"}
    assert DS._a_statements(frames, "2019")["periods"][0]["cashflow"] == {}


# ── 长表（港/美）────────────────────────────────────────────────

def test_statements_from_long_maps_codes_and_ignores_unknown():
    df = pd.DataFrame([
        {"REPORT_DATE": "2026-09-30", "STD_ITEM_CODE": "004001001", "AMOUNT": 601461.0},
        {"REPORT_DATE": "2026-09-30", "STD_ITEM_CODE": "999999", "AMOUNT": 1.0},     # 未映射 → 忽略
        {"REPORT_DATE": pd.Timestamp("2025-12-31"), "STD_ITEM_CODE": "004025002", "AMOUNT": "3.5"},
    ])
    periods: dict = {}
    DS.statements_from_long("income", df, DS.HK_STMT_VIEW_CODES["income"], periods)
    assert periods["2026-09-30"]["income"] == {"revenue": 601461.0}
    assert periods["2025-12-31"]["income"] == {"np_parent": 3.5}     # Timestamp → ISO
    DS.statements_from_long("income", None, DS.HK_STMT_VIEW_CODES["income"], periods)  # None 不抛


@pytest.mark.parametrize("fetcher, api, codes, lag", [
    (DS._fetch_hk_statements, "stock_financial_hk_report_em", DS.HK_STMT_VIEW_CODES, DS.FOREIGN_PIT_LAG_DAYS["HK"]),
    (DS._fetch_us_statements, "stock_financial_us_report_em", DS.US_STMT_VIEW_CODES, DS.FOREIGN_PIT_LAG_DAYS["US"]),
])
def test_fetch_foreign_statements_single_table_failure(monkeypatch, fetcher, api, codes, lag):
    def fake(stock, symbol, indicator):
        if symbol == "现金流量表":
            raise RuntimeError("upstream down")
        code = next(iter(codes["income" if "损益" in symbol or symbol == "利润表" else "balance"].values()))
        return pd.DataFrame([{"REPORT_DATE": "2026-09-30", "STD_ITEM_CODE": code, "AMOUNT": 7.0}])
    ak = _ak(monkeypatch, **{api: fake})
    out = fetcher(ak, "000001", "2019")
    p = out["periods"][0]
    assert p["period"] == "2026-09-30" and p["cashflow"] == {}     # 失败表缺省
    assert p["income"] and p["balance"]                            # 其余表照常
    assert p["announce_date"] == DS._pit_announce("2026-09-30", lag)


# ── 估值（百度）──────────────────────────────────────────────────

def _fake_baidu(fail=()):
    def make(symbol, indicator, period):
        if (symbol, indicator) in fail or indicator in fail:
            raise RuntimeError("timeout")
        base = {"总市值": 100.0, "市盈率(TTM)": 12.0, "市净率": 1.5}[indicator]
        rows = [("2018-01-01", base), ("2022-01-04", base + 1), ("2026-11-28", base + 2)]
        return pd.DataFrame([{"date": d, "value": v} for d, v in rows])
    return make


def test_fetch_valuation_a_share_feeds_market_cap_from_start(monkeypatch):
    ak = _ak(monkeypatch, stock_zh_valuation_baidu=_fake_baidu())
    val, mc = DS._fetch_valuation(ak, [{"code": "601058", "secid": "601058.SH", "name": "赛轮"}], "2021-01-01")
    assert set(val["601058.SH"]) == {"total_mv", "pe_ttm", "pb"}
    assert len(val["601058.SH"]["pe_ttm"]) == 3                      # 全历史（供估值分位）
    assert [x[0] for x in mc["601058.SH"]] == ["2022-01-04", "2026-11-28"]   # market_cap 自 start 起


def test_fetch_valuation_hk_only_and_indicator_failure(monkeypatch):
    ak = _ak(monkeypatch, stock_hk_valuation_baidu=_fake_baidu(fail=("市净率",)))
    val, mc = DS._fetch_valuation(ak, [{"code": "00700", "secid": "00700.HK", "name": "腾讯"}], "2021-01-01")
    assert set(val["00700.HK"]) == {"total_mv", "pe_ttm"}        # 单指标失败 → 缺省
    assert mc == {}                                               # 港股不进 market_cap（A股口径）


def test_fetch_valuation_all_fail_skips_security(monkeypatch):
    ak = _ak(monkeypatch, stock_zh_valuation_baidu=_fake_baidu(fail=("总市值", "市盈率(TTM)", "市净率")))
    val, mc = DS._fetch_valuation(ak, [{"code": "601058", "secid": "601058.SH", "name": "赛轮"}], "2021-01-01")
    assert val == {} and mc == {}


# ── 公告（东财个股公告，仅 A 股）─────────────────────────────────

def test_fetch_announcements_sort_limit_and_skip(monkeypatch):
    def fake(security, begin_date, end_date):
        if security == "000001":
            raise RuntimeError("boom")
        assert (begin_date, end_date) == ("20260602", "20261129")      # 近 180 日窗口
        return pd.DataFrame([
            {"公告日期": "2026-11-21 00:00:00", "公告标题": " 关于增资的公告 ", "公告类型": "担保",
             "网址": "https://x/a.html"},
            {"公告日期": "2026-11-28", "公告标题": " 三季报 ", "公告类型": "财务报告", "网址": "https://x/b.html"},
            {"公告日期": "2026-11-01", "公告标题": None, "公告类型": "其他", "网址": ""},   # 无标题 → 剔除
        ])
    ak = _ak(monkeypatch, stock_individual_notice_report=fake)
    stocks = [{"code": "601058", "secid": "601058.SH"}, {"code": "000001", "secid": "000001.SZ"}]
    out = DS._fetch_announcements(ak, stocks, limit=1, today="2026-11-29")
    assert list(out) == ["601058.SH"]                                 # 失败标的跳过
    assert out["601058.SH"] == [{"dt": "2026-11-28", "title": "三季报", "type": "财务报告",
                                 "url": "https://x/b.html"}]            # 倒序 + 截断
