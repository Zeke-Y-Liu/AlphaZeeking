"""数据资产托管（D5/5B）离线用例：manifest / 上传下载 / 校验 / 夹具回落。

覆盖（全部不依赖 MinIO、不触网）：
- manifest 结构与幂等（同内容重复构建 → sha256 不变）；
- dir 后端（5C 降级）上传 → 删盘 → 下载 → tree 摘要还原；
- 归档 sha256 被篡改时下载必须拒绝（不能把坏数据铺进工作树）；
- verify 报出 missing / extra；
- 工作树为空时 ensure_local_data 回落小样本夹具（`AP_DATA_MODE=fixture`）；
- 数据本体已出 git（.gitignore 覆盖 remote/repo、remote/objects、ap-data、.uploads）。

运行：cd alphapocket && python -m pytest tests/test_artifacts.py -q
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from applib import artifacts as A
from applib.ctx import Ctx

ROOT = Path(__file__).resolve().parent.parent


def _mk_ctx(tmp_path: Path) -> Ctx:
    return Ctx(remote_dir=tmp_path / "remote", sandbox_dir=tmp_path / "sandbox")


def _seed_data(ctx: Ctx) -> None:
    """造两套小数据：repo（数据面）+ objects（版本面对象库）。"""
    (ctx.remote_dir / "repo" / "market").mkdir(parents=True)
    (ctx.remote_dir / "repo" / "factors").mkdir(parents=True)
    (ctx.remote_dir / "repo" / "market" / "daily_bars.json").write_text(
        json.dumps({"600519.SH": [{"dt": "2026-09-30", "close": 1450.0}]}), encoding="utf-8")
    (ctx.remote_dir / "repo" / "factors" / "registry.json").write_text(
        json.dumps({"version": 2, "engines": {}}), encoding="utf-8")
    (ctx.remote_dir / "objects" / "ab").mkdir(parents=True)
    (ctx.remote_dir / "objects" / "ab" / ("ab" + "0" * 62)).write_text("blob", encoding="utf-8")


# ── manifest ────────────────────────────────────────────────
def test_manifest_structure_and_idempotent(tmp_path):
    ctx = _mk_ctx(tmp_path)
    _seed_data(ctx)

    m1 = A.build_manifest(ctx)
    repo = m1["datasets"]["repo"]
    assert repo["uri"] == "datasets/repo.tar.gz"
    assert repo["files"] == 2 and repo["bytes"] > 0
    assert len(repo["sha256"]) == 64 and len(repo["tree"]) == 64
    assert repo["paths"] == ["factors/registry.json", "market/daily_bars.json"]
    assert set(m1["datasets"]) == {"repo", "objects"}

    # 幂等：内容不变 → 归档字节与摘要不变（打包规范化 mtime/uid/gid）
    m2 = A.build_manifest(ctx)
    assert m2["datasets"]["repo"]["sha256"] == repo["sha256"]
    assert m2["datasets"]["objects"]["sha256"] == m1["datasets"]["objects"]["sha256"]
    assert json.loads(A.manifest_path(ctx).read_text(encoding="utf-8"))["version"] == 1


def test_manifest_skips_empty_dataset(tmp_path):
    ctx = _mk_ctx(tmp_path)
    (ctx.remote_dir / "repo" / "market").mkdir(parents=True)
    (ctx.remote_dir / "repo" / "market" / "fx.json").write_text("{}", encoding="utf-8")
    m = A.build_manifest(ctx)
    assert set(m["datasets"]) == {"repo"}          # objects 目录不存在 → 不登记


# ── 上传 / 下载（dir 后端 = 5C 降级路径）──────────────────────
def test_roundtrip_via_dir_backend(tmp_path, monkeypatch):
    ctx = _mk_ctx(tmp_path)
    _seed_data(ctx)
    cache = tmp_path / "ap-data"
    monkeypatch.setenv("AP_DATA_BACKEND", "dir")
    monkeypatch.setenv("AP_DATA_DIR", str(cache))
    tree_repo = A.tree_digest(ctx.remote_dir / "repo")

    up = A.upload(ctx)
    assert up["backend"] == "dir"
    assert {u["dataset"] for u in up["uploaded"]} == {"repo", "objects"}
    assert (cache / "datasets" / "repo.tar.gz").is_file()
    assert (cache / "manifest.json").is_file()

    # 模拟"数据出 git 后的新克隆"：盘上数据全丢，只剩 manifest
    import shutil
    shutil.rmtree(ctx.remote_dir / "repo")
    shutil.rmtree(ctx.remote_dir / "objects")
    assert A.verify(ctx)["ok"] is False

    res = A.download(ctx, force=True)
    assert {r["dataset"] for r in res["restored"]} == {"repo", "objects"}
    assert A.tree_digest(ctx.remote_dir / "repo") == tree_repo
    assert A.verify(ctx)["ok"] is True


def test_download_rejects_corrupted_archive(tmp_path, monkeypatch):
    ctx = _mk_ctx(tmp_path)
    _seed_data(ctx)
    cache = tmp_path / "ap-data"
    monkeypatch.setenv("AP_DATA_BACKEND", "dir")
    monkeypatch.setenv("AP_DATA_DIR", str(cache))
    A.upload(ctx, datasets=("repo",))
    (cache / "datasets" / "repo.tar.gz").write_bytes(b"not-a-tarball")

    import shutil
    shutil.rmtree(ctx.remote_dir / "repo")
    with pytest.raises(A.BackendError):
        A.download(ctx, datasets=("repo",), force=True)
    assert not (ctx.remote_dir / "repo").exists()     # 坏归档绝不落盘（无半套数据）


def test_download_skips_consistent_local_copy(tmp_path, monkeypatch):
    ctx = _mk_ctx(tmp_path)
    _seed_data(ctx)
    monkeypatch.setenv("AP_DATA_BACKEND", "dir")
    monkeypatch.setenv("AP_DATA_DIR", str(tmp_path / "ap-data"))
    A.upload(ctx, datasets=("repo",))

    res = A.download(ctx, datasets=("repo",))          # 本地一致 → 跳过，不重复解包
    assert res["restored"] == [] and res["skipped"][0]["reason"] == "本地已一致"


# ── verify ─────────────────────────────────────────────────
def test_verify_reports_missing_and_extra(tmp_path):
    ctx = _mk_ctx(tmp_path)
    _seed_data(ctx)
    A.build_manifest(ctx)
    (ctx.remote_dir / "repo" / "market" / "daily_bars.json").unlink()      # missing
    (ctx.remote_dir / "repo" / "market" / "rogue.json").write_text("{}", encoding="utf-8")

    v = A.verify(ctx)
    repo = v["datasets"]["repo"]
    assert v["ok"] is False
    assert repo["missing"] == ["market/daily_bars.json"]
    assert repo["extra"] == ["market/rogue.json"]
    assert repo["missing_count"] == 1 and repo["extra_count"] == 1


# ── 小样本夹具 / 离线回落 ────────────────────────────────────
def test_fixture_available_and_offline_clone(tmp_path, monkeypatch):
    """空缓存 + 空工作树 → 回落夹具，且夹具内容可直接被引擎读取。"""
    from applib.repo import repo_clone, repo_status

    assert A.fixture_repo_dir() is not None, "小样本夹具缺失（跑 tests/fixtures/data_small/make_fixture.py）"
    monkeypatch.setenv("AP_DATA_DIR", str(tmp_path / "empty-cache"))
    monkeypatch.delenv("AP_MINIO_ENDPOINT", raising=False)

    ctx = _mk_ctx(tmp_path)
    res = repo_clone({}, ctx)
    assert res["cloned"] is True and res["data_source"] == "fixture"
    bars = json.loads((ctx.local_repo / "market" / "daily_bars.json").read_text(encoding="utf-8"))
    assert len(bars) >= 7 and all(len(v) >= 20 for v in bars.values())   # 多市场 + ≥20 交易日
    marker = json.loads((ctx.sandbox_dir / ".data_mode.json").read_text(encoding="utf-8"))
    assert marker["mode"] == "fixture" and marker["source"] == "fixture"
    assert repo_status({}, ctx)["dirty"] is False      # 基线 commit 覆盖全部夹具文件


def test_ensure_local_data_keeps_existing_workspace(tmp_path):
    """已有数据的工作树不被夹具覆盖（回落只发生在空树）。"""
    ctx = _mk_ctx(tmp_path)
    (ctx.local_repo / "market").mkdir(parents=True)
    (ctx.local_repo / "market" / "daily_bars.json").write_text('{"X": []}', encoding="utf-8")

    res = A.ensure_local_data(ctx, mode="fixture")
    assert res["source"] == "existing"
    assert (ctx.local_repo / "market" / "daily_bars.json").read_text(encoding="utf-8") == '{"X": []}'


def test_status_shape(tmp_path):
    ctx = _mk_ctx(tmp_path)
    _seed_data(ctx)
    A.build_manifest(ctx)
    st = A.status(ctx)
    assert st["manifest"]["exists"] is True and st["manifest"]["datasets"]["repo"]["files"] == 2
    assert st["disk"]["repo"]["files"] == 2 and st["disk"]["objects"]["files"] == 1
    assert st["fixture"]["available"] is True


# ── 数据出 git 的静态断言（不跑 git，避免测试依赖工作区状态）──────
def test_data_assets_ignored_by_git():
    ignore = (ROOT.parent / ".gitignore").read_text(encoding="utf-8")
    for pattern in ("alphapocket/remote/repo/", "alphapocket/remote/objects/",
                    "ap-data/", ".uploads/", "checkpoints.json"):
        assert pattern in ignore, f".gitignore 缺少 {pattern}"
    assert "alphapocket/remote/manifest.json" not in ignore    # 清单必须继续入库
