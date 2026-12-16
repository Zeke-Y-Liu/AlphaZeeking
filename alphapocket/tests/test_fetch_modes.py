"""fetch_all(mode=) 模式解析与网络调用前的显式拒绝（现役契约，T-R10）。

现役实现（``applib/datasource.py``）：
- ``_resolve_mode(mode, incremental_from) -> str``：显式 mode 校验 + 缺省推导
  （incremental_from 非空 → incremental，否则 bootstrap）；无告警返回值、无冲突拒绝；
- 无 ``_refresh_window`` / ``REFRESH_WINDOW_DAYS``（refresh 窗口由调用方以
  ``universe`` 指定，模式本身只做「必须给 secid」校验）；
- 破坏性重写守卫：bootstrap/refresh + 显式 universe 子集 + 非 allow_rebuild → 拒绝。

本文件只钉「解析 + 拒绝」两段（均在 ``import akshare`` 之前返回），不触网。
"""
from __future__ import annotations

import pytest

from applib import datasource as DS
from applib.ctx import Ctx


# ── _resolve_mode 纯函数 ─────────────────────────────────────────────────
def test_resolve_mode_explicit_valid():
    assert DS._resolve_mode("bootstrap", None) == "bootstrap"
    assert DS._resolve_mode("incremental", {"s1": "2026-10-01"}) == "incremental"
    assert DS._resolve_mode("refresh", None) == "refresh"


def test_resolve_mode_rejects_invalid():
    with pytest.raises(ValueError, match="mode 非法"):
        DS._resolve_mode("sync", None)


def test_resolve_mode_derived_when_absent():
    # mode=None：兼容层从参数推导（incremental_from 非空 → incremental）
    assert DS._resolve_mode(None, {"s1": "2026-10-01"}) == "incremental"
    assert DS._resolve_mode(None, None) == "bootstrap"
    assert DS._resolve_mode(None, {}) == "bootstrap"


# ── fetch_all 顶层：网络调用前的显式拒绝 ─────────────────────────────────
def test_fetch_all_rejects_invalid_mode_before_network(tmp_path):
    ctx = Ctx(remote_dir=tmp_path / "r", sandbox_dir=tmp_path / "s")
    with pytest.raises(ValueError, match="mode 非法"):
        DS.fetch_all(ctx, mode="sync")


def test_fetch_all_refresh_requires_secid(tmp_path):
    ctx = Ctx(remote_dir=tmp_path / "r", sandbox_dir=tmp_path / "s")
    with pytest.raises(ValueError, match="refresh 模式必须提供 secid"):
        DS.fetch_all(ctx, mode="refresh")


def test_fetch_all_rejects_subset_rebuild_without_authorization(tmp_path):
    """破坏性重写守卫：bootstrap + 显式子集 + 未授权 → 拒绝（指引 incremental）。"""
    ctx = Ctx(remote_dir=tmp_path / "r", sandbox_dir=tmp_path / "s")
    with pytest.raises(ValueError, match="破坏性重写守卫"):
        DS.fetch_all(ctx, mode="bootstrap", universe=["600519.SH"])
    with pytest.raises(ValueError, match="破坏性重写守卫"):
        DS.fetch_all(ctx, mode="refresh", universe=["600519.SH"])
