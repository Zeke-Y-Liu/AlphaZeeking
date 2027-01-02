"""flkit（因子库原型，applib/flkit）测试共享 fixture：golden 合成 repo 副本 + prepare 后的 DuckDB。

运行约定：``cd alphapocket && python -m pytest tests/ -q``（cwd 在 sys.path → import applib.flkit）。
fixture 产物提交于 tests/fixtures/fl_golden（由 make_fixture.py 生成，期望值为手工核对表）。
"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "fl_golden"
CHECKPOINTS = ("2021-01-29", "2021-02-26", "2021-04-29", "2021-04-30")


@pytest.fixture(scope="session", autouse=True)
def _bootstrap_default_data():
    """D5/5B：行情/财务数据已出 git，缺默认工作区数据时铺小样本夹具。

    仅在 ``alphapocket/remote/repo`` 与 ``alphapocket/sandbox/repo`` **同时为空**
    （新克隆 / CI）时动作——正是"未下载全量数据"的场景；已有真实数据的开发机
    行为不变（夹具绝不覆盖真实数据）。铺完后工作树=``tests/fixtures/data_small``
    的 10 个文件（30 交易日 / 7 标的），与旧 ``seed_remote`` 同口径。
    """
    from applib.artifacts import ensure_local_data
    from applib.ctx import Ctx

    ctx = Ctx()
    if not any(ctx.local_repo.rglob("*")) and not any(ctx.legacy_remote_repo.rglob("*")):
        ensure_local_data(ctx, mode="fixture")


@pytest.fixture
def fl_repo(tmp_path) -> Path:
    """golden 合成 repo 的可变副本（状态文件/物化产物写入 tmp，不污染提交物）。"""
    repo = tmp_path / "repo"
    shutil.copytree(FIXTURE_DIR / "repo", repo)
    return repo


@pytest.fixture
def fl_db(fl_repo, tmp_path):
    """repo → fl_* 输入表（prepare）。返回 (db_path, prepare摘要)。"""
    from applib.flkit.prepare import prepare
    db = tmp_path / "fl.duckdb"
    summary = prepare(fl_repo, db)
    return db, summary


@pytest.fixture
def golden():
    """手工期望值表：{factor_id, checkpoints, cases:[{secid, dt, close, ttm_eps, expected,
    used_period, used_announce}]}。"""
    import json
    return json.loads((FIXTURE_DIR / "golden" / "golden_pe_ttm.json").read_text(encoding="utf-8"))
