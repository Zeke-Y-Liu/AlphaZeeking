"""engine.metrics 工具只读面 smoke（现役注册表 v2 口径）。

现役实现：``applib/tools.py`` 的 ``engine_metrics_list`` 读 sandbox
``factors/registry.json``（v2：``engines.{alpha,beta,macro}.metrics``），
缺失/损坏经 ``load_registry`` 透明降级为内置默认。

写路径（add/update/remove 的字段级留痕）当前无自动化覆盖，登记为缺口
（见 架构梳理与改造建议 阶段 0 基线说明），本文件只钉只读契约。
"""
from __future__ import annotations

import json

from applib import tools as T
from applib.ctx import Ctx
from applib.engines.base import export_registry_v2


def _mk_ctx(tmp_path):
    """sandbox 副本内写一份默认 v2 注册表（工具面读写 local_repo）。"""
    p = tmp_path / "sandbox" / "repo" / "factors" / "registry.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(export_registry_v2(), ensure_ascii=False, indent=2),
                 encoding="utf-8")
    return Ctx(remote_dir=tmp_path, sandbox_dir=tmp_path / "sandbox")


def test_list_all_engines_from_default_registry(tmp_path):
    out = T.engine_metrics_list({}, _mk_ctx(tmp_path))
    assert out["changelog_n"] == 0
    assert len(out["metrics"]) == 19 + 6 + 13                  # alpha/beta/macro 全量
    assert {m["engine"] for m in out["metrics"]} == {"alpha", "beta", "macro"}
    m = next(x for x in out["metrics"] if x["id"] == "m2_yoy")
    assert m["dataset"] == "macro_liquidity" and m["market"] == "A"
    assert m["status"] == "active"


def test_list_filters_and_missing_registry_degrades(tmp_path):
    ctx = _mk_ctx(tmp_path)
    assert len(T.engine_metrics_list({"engine": "beta"}, ctx)["metrics"]) == 6
    assert T.engine_metrics_list({"engine": "nope"}, ctx)["metrics"] == []
    assert T.engine_metrics_list({"status": "inactive"}, ctx)["metrics"] == []
    # 注册表缺失 → 内置默认透明降级（不抛、仍给全量清单）
    empty = Ctx(remote_dir=tmp_path / "r2", sandbox_dir=tmp_path / "s2")
    assert len(T.engine_metrics_list({}, empty)["metrics"]) == 38
