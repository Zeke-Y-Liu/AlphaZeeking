"""workspace 解析与进程级互斥锁（T1.1 薄封装 + T1.2 ``WorkspaceManager``；P1 单用户收敛）。

职责
----
1. ``resolve_workspace(settings)``：T1.1 保留的路径解析接缝（勿删）。
2. ``WorkspaceManager``：workspace 目录幂等初始化（复用 α ``applib.ctx.Ctx`` +
   ``ensure_sandbox()``），以及两把进程级互斥锁——
   - ``try_acquire_compute()/release_compute()``：同一时刻最多 1 个计算 job；
   - ``try_acquire_sync()/release_sync()``：sync 全局唯一。

锁语义（§6.1 · 单用户 · 单工作区）
--------------------------------
系统只有一个 workspace（``settings.workspace_path``），不再按 ``ws_name`` 分桶；
§6.1 语义不变：同一时刻最多 1 个计算 job（互斥），sync 全局唯一。**提交时若锁被
占用即抛 ``JOB_LOCKED``（不排队）**，由 HTTP 层转 409；前端提示稍后重试。判定点
位于服务层（``WorkspaceManager.try_acquire_*`` → ``JobRunner.submit``），HTTP 层
只负责把 ``AppError(JOB_LOCKED)`` 映射为 409（见 ``app/core/errors.py``）。

跨线程约定
----------
锁在 ``JobRunner.submit``（调用方线程）非阻塞获取、在 job 线程结束时释放。因此
底层使用 ``threading.Lock``（非 RLock：RLock 要求同线程释放，跨线程释放会报错）。

α 坑（关键不变量）
------------------
DuckDB 是**单文件单写**：``sandbox/data/ap.duckdb`` 在同一时刻只能有一个写者。
因此**所有 applib 调用**（review/backtest/rebalance_plan 等）**必须在 compute 锁内
串行执行**；sync 亦然（sync 锁）。持 compute 锁的 job 如需内联同步（如 review 缺口
自愈），必须再取 sync 锁（``JobContext.hold_sync_lock``），锁被占即跳过，绝不并发
改写数据集。任何时候都不得绕开 ``JobRunner``/本管理器直接并发调用 applib。
"""
from __future__ import annotations

import threading
from pathlib import Path

from applib.ctx import Ctx

from app.core.config import Settings


def resolve_workspace(settings: Settings) -> Path:
    """返回当前配置的工作区根目录（绝对路径）。"""
    return settings.workspace_path


class WorkspaceManager:
    """workspace 目录初始化 + 进程级互斥锁（单工作区：compute 锁 + sync 锁）。"""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._compute_lock = threading.Lock()
        self._sync_lock = threading.Lock()

    def ensure(self) -> Path:
        """幂等初始化 workspace 目录，返回工作区根。

        - sandbox 侧交由 α ``Ctx.ensure_sandbox()``（repo/data/artifacts/logs/.ap +
          profile.json），不另写一套目录结构；
        - remote 侧仅保证根目录存在（``repo/objects/refs.json`` 由后续 sync/clone 落盘）。
        """
        root = self._settings.workspace_path
        root.mkdir(parents=True, exist_ok=True)
        ctx = Ctx(root=root)
        ctx.ensure_sandbox()
        ctx.remote_dir.mkdir(parents=True, exist_ok=True)
        return root

    # ── 锁：compute（计算 job 互斥） ───────────────────────────
    def try_acquire_compute(self) -> bool:
        """非阻塞获取计算锁；成功返回 True 并**持锁**，失败返回 False（勿再释放）。"""
        return self._compute_lock.acquire(blocking=False)

    def release_compute(self) -> None:
        self._compute_lock.release()

    # ── 锁：sync（全局唯一） ────────────────────────────────────
    def try_acquire_sync(self) -> bool:
        """非阻塞获取 sync 锁；成功返回 True 并**持锁**，失败返回 False。"""
        return self._sync_lock.acquire(blocking=False)

    def release_sync(self) -> None:
        self._sync_lock.release()
