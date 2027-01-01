"""注册表只读快照服务（D4/4A）。

权威方向
--------
``factors/registry.json``（唯一工作树内）是注册表**唯一可写权威**——

- 离线 CLI / MCP 工具直接写盘（``engine.metrics.*``）；
- ``ap push`` 以 local↔HEAD 的条目 diff 做因子门禁；
- 同步链 ``fetch_all`` 不合并、不改写，rmtree 前取字节、尾部原样回写。

PG 侧 ``registry_snapshots`` 只是**只读镜像**：同步结束后按 HEAD commit 幂等对齐，
供审计与 Web 查询。它不参与任何写回路，也不存在"PG → JSON 反向同步"。
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import RegistrySnapshot
from applib.ctx import Ctx


def snapshot_payload(ctx: Ctx) -> dict[str, Any] | None:
    """读工作树注册表 → ``{commit, content, sha256}``；无注册表 → ``None``。

    ``commit`` 取版本面 ``refs.json`` 的 main；无版本面（未 clone/未 sync）时用
    ``worktree`` 占位（同一工作区只留一行，不重复堆积）。
    """
    path = ctx.local_repo / "factors" / "registry.json"
    if not path.exists():
        return None
    raw = path.read_bytes()
    try:
        content = json.loads(raw)
    except ValueError:
        return None                            # 损坏文件不入快照（留待 reconcile/prune）
    commit = "worktree"
    if ctx.refs_file.exists():
        try:
            commit = json.loads(ctx.refs_file.read_text(encoding="utf-8")).get("main") or commit
        except (OSError, ValueError):
            pass
    return {"commit": commit, "content": content,
            "sha256": hashlib.sha256(raw).hexdigest()}


def capture(db: Session, ctx: Ctx, *, source: str = "sync") -> dict[str, Any]:
    """把当前注册表快照幂等写入 PG（同 commit 已存在则跳过）。"""
    payload = snapshot_payload(ctx)
    if payload is None:
        return {"captured": False, "reason": "注册表不存在或不可解析"}
    exists = db.execute(
        select(RegistrySnapshot.id).where(RegistrySnapshot.commit == payload["commit"])
    ).first()
    if exists:
        return {"captured": False, "reason": "该 commit 已有快照", "commit": payload["commit"][:12]}
    db.add(RegistrySnapshot(commit=payload["commit"], content=payload["content"],
                            sha256=payload["sha256"], source=source))
    return {"captured": True, "commit": payload["commit"][:12], "sha256": payload["sha256"][:12]}


def latest(db: Session, limit: int = 20) -> list[dict[str, Any]]:
    """最近 N 条快照（倒序；审计/Web 查询用，只读）。"""
    rows = db.execute(
        select(RegistrySnapshot).order_by(RegistrySnapshot.created_at.desc()).limit(limit)
    ).scalars().all()
    return [{"commit": r.commit, "sha256": r.sha256, "source": r.source,
             "created_at": r.created_at.isoformat() if r.created_at else None}
            for r in rows]


def verify_consistency(db: Session, ctx: Ctx) -> dict[str, Any]:
    """一致性校验：盘上注册表 sha256 vs 最新快照 sha256。

    返回 ``{"consistent": bool, "disk": sha[:12], "snapshot": sha[:12], "commit": …}``；
    不一致说明"自上次同步以来注册表被改过（未 push）"，属正常状态而非错误。
    """
    payload = snapshot_payload(ctx)
    if payload is None:
        return {"consistent": False, "reason": "注册表不存在或不可解析"}
    row = db.execute(
        select(RegistrySnapshot).order_by(RegistrySnapshot.created_at.desc()).limit(1)
    ).scalars().first()
    if row is None:
        return {"consistent": False, "reason": "PG 侧尚无快照", "disk": payload["sha256"][:12]}
    return {"consistent": row.sha256 == payload["sha256"],
            "disk": payload["sha256"][:12], "snapshot": row.sha256[:12],
            "commit": row.commit[:12]}
