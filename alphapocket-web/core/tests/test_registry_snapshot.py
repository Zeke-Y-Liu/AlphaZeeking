"""注册表只读快照（D4/4A）测试。

- 纯逻辑（无 PG）：``snapshot_payload`` 读取/哈希/commit 解析；
- 需 PG：``capture`` 幂等（同 commit 一行）、``latest``、``verify_consistency``。

本环境通常无 PG → 后三个用例 skip（与仓库既有 PG 用例策略一致）。
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

from sqlalchemy.orm import sessionmaker

from app.models import Base, RegistrySnapshot
from app.services import registry_snapshot as RS
from applib.ctx import Ctx


def _ws(tmp_path, registry: dict | None = None) -> Ctx:
    ctx = Ctx(remote_dir=tmp_path / "remote", sandbox_dir=tmp_path / "sandbox")
    ctx.ensure_sandbox()
    if registry is not None:
        p = ctx.local_repo / "factors" / "registry.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(registry, ensure_ascii=False, indent=2), encoding="utf-8")
    return ctx


def test_snapshot_payload_reads_disk_and_hash(tmp_path):
    reg = {"version": 2, "engines": {"alpha": {"metrics": []}}}
    ctx = _ws(tmp_path, reg)
    payload = RS.snapshot_payload(ctx)
    assert payload["content"] == reg
    assert payload["commit"] == "worktree"          # 无版本面 → 占位
    assert len(payload["sha256"]) == 64


def test_snapshot_payload_none_without_registry(tmp_path):
    assert RS.snapshot_payload(_ws(tmp_path)) is None


def test_snapshot_payload_rejects_corrupt_file(tmp_path):
    ctx = _ws(tmp_path)
    p = ctx.local_repo / "factors" / "registry.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("{broken", encoding="utf-8")
    assert RS.snapshot_payload(ctx) is None         # 损坏文件不入快照


def test_capture_is_idempotent_per_commit(pg_engine):
    Base.metadata.create_all(pg_engine, tables=[RegistrySnapshot.__table__])
    ctx = _ws(Path(tempfile.mkdtemp()),
              {"version": 2, "engines": {"alpha": {"metrics": []}}})
    Session_ = sessionmaker(bind=pg_engine)
    with Session_() as db:
        first = RS.capture(db, ctx)
        db.commit()
        second = RS.capture(db, ctx)                # 同 commit → 跳过
        db.commit()
        assert first["captured"] is True and second["captured"] is False
        assert db.query(RegistrySnapshot).filter_by(commit="worktree").count() == 1
        assert RS.verify_consistency(db, ctx)["consistent"] is True


def test_verify_consistency_detects_disk_edit(pg_engine):
    Base.metadata.create_all(pg_engine, tables=[RegistrySnapshot.__table__])
    ctx = _ws(Path(tempfile.mkdtemp()),
              {"version": 2, "engines": {"alpha": {"metrics": []}}})
    Session_ = sessionmaker(bind=pg_engine)
    with Session_() as db:
        RS.capture(db, ctx)
        db.commit()
        (ctx.local_repo / "factors" / "registry.json").write_text(
            json.dumps({"version": 2, "engines": {"alpha": {"metrics": [{"id": "x"}]}}}),
            encoding="utf-8")
        out = RS.verify_consistency(db, ctx)
        assert out["consistent"] is False           # 盘上已改、未 push → 正常的不一致
