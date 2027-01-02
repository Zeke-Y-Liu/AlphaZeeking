"""数据资产托管（D5/5B：manifest + 对象存储；无对象存储时降级 5C）。

边界
----
- **唯一跟踪**的是 ``<remote>/manifest.json``（小文件，进 git）；数据本体
  （``remote/repo/`` 与 ``remote/objects/``，合计 ~30MB）**不入 git**，按 manifest
  打包为 ``datasets/{dataset}.tar.gz`` 存放在对象存储/本地缓存里。
- 后端优先级：MinIO（``AP_MINIO_*``，bucket 默认 ``ap-data``）→ **本地目录**
  （``AP_DATA_DIR``，默认 ``<repo>/ap-data``，已在 .gitignore）——后者即设计 5C 的
  降级路径：没有对象存储也能完成"上传 → 校验 → 下载 → 解包"闭环。
- 全无数据时回落小样本夹具 ``alphapocket/tests/fixtures/data_small/repo``
  （``AP_DATA_MODE=fixture`` 可强制），让 ``ap clone`` 与 core 在离线、不下载全量
  数据的情况下仍能跑通。

一致性
------
manifest 每个数据集的 ``sha256`` 是**归档字节**的哈希，``tree`` 是目录内容的规范化
摘要（``path\\0sha256\\0size`` 排序拼接）。打包规范化 mtime/uid/gid，因此同一内容
重复打包得到相同 ``sha256``（可幂等重算 manifest 而不改值）。
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import logging
import os
import shutil
import tarfile
import time
from pathlib import Path

from .ctx import Ctx

logger = logging.getLogger("ap.artifacts")

MANIFEST_NAME = "manifest.json"
MANIFEST_VERSION = 1
ARCHIVE_DIR = "datasets"
DATASETS = ("repo", "objects")           # remote/repo（数据面） + remote/objects（版本面对象库）
DEFAULT_BUCKET = "ap-data"

__all__ = [
    "MANIFEST_NAME", "DATASETS", "BackendError", "DirBackend", "MinioBackend",
    "get_backend", "manifest_path", "data_root", "tree_digest", "build_manifest",
    "read_manifest", "upload", "download", "verify", "status",
    "fixture_repo_dir", "restore_fixture", "ensure_local_data",
]


class BackendError(RuntimeError):
    """后端不可用/对象缺失/校验失败（调用方据此决定降级或报错）。"""


# ── 路径与摘要 ────────────────────────────────────────────────
def manifest_path(ctx: Ctx) -> Path:
    return ctx.remote_dir / MANIFEST_NAME


def data_root(ctx: Ctx) -> Path:
    """本地降级"对象存储"根目录（5C）。"""
    env = os.environ.get("AP_DATA_DIR")
    return Path(env) if env else Path(ctx.project_root) / "ap-data"


def _dataset_dir(ctx: Ctx, dataset: str) -> Path:
    if dataset == "repo":
        return ctx.remote_dir / "repo"
    if dataset == "objects":
        return ctx.remote_dir / "objects"
    raise BackendError(f"未知数据集：{dataset}")


def _iter_files(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    return sorted(p for p in root.rglob("*") if p.is_file())


def tree_digest(root: Path) -> str:
    """目录内容规范化摘要（与打包/解包顺序无关，只与相对路径+字节+大小有关）。"""
    h = hashlib.sha256()
    for p in _iter_files(root):
        rel = p.relative_to(root).as_posix()
        data = p.read_bytes()
        h.update(rel.encode("utf-8")); h.update(b"\0")
        h.update(hashlib.sha256(data).hexdigest().encode("ascii")); h.update(b"\0")
        h.update(str(len(data)).encode("ascii")); h.update(b"\n")
    return h.hexdigest()


def _tar_bytes(root: Path) -> bytes:
    """规范化打包（mtime/uid/gid 归零）→ 同内容必得同字节。"""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for p in _iter_files(root):
            rel = p.relative_to(root).as_posix()
            info = tar.gettarinfo(str(p), arcname=rel)
            info.mtime, info.uid, info.gid = 0, 0, 0
            info.uname, info.gname = "", ""
            with p.open("rb") as fh:
                tar.addfile(info, fh)
    return gzip.compress(raw.getvalue(), compresslevel=6, mtime=0)


# ── 后端 ──────────────────────────────────────────────────────
class DirBackend:
    """5C 降级后端：本地目录即"对象存储"（无 MinIO/无网络时同语义）。"""

    name = "dir"

    def __init__(self, root: Path):
        self.root = Path(root)

    def describe(self) -> dict:
        return {"backend": self.name, "root": str(self.root)}

    def put(self, uri: str, data: bytes) -> str:
        p = self.root / uri
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return str(p)

    def get(self, uri: str) -> bytes:
        p = self.root / uri
        if not p.is_file():
            raise BackendError(f"对象不存在：{p}（先 ap data --action push）")
        return p.read_bytes()

    def exists(self, uri: str) -> bool:
        return (self.root / uri).is_file()


class MinioBackend:
    """MinIO/S3 兼容后端（设计 5B 主路径；无对象存储时不会被选中）。"""

    name = "minio"

    def __init__(self, endpoint: str, access_key: str, secret_key: str,
                 bucket: str = DEFAULT_BUCKET, secure: bool = False):
        try:
            from minio import Minio                      # 延迟导入：无 minio 包也能用 dir 后端
        except ImportError as exc:                        # pragma: no cover - 需对象存储
            raise BackendError("未安装 minio 客户端（pip install minio）") from exc
        self.bucket = bucket
        self._client = Minio(endpoint, access_key=access_key, secret_key=secret_key, secure=secure)
        try:                                              # 幂等建桶
            if not self._client.bucket_exists(bucket):
                self._client.make_bucket(bucket)
        except Exception as exc:                          # noqa: BLE001 - 连不上即视为不可用
            raise BackendError(f"MinIO 不可用（{endpoint}/{bucket}）：{exc}") from exc

    def describe(self) -> dict:
        return {"backend": self.name, "bucket": self.bucket}

    def put(self, uri: str, data: bytes) -> str:      # pragma: no cover - 需对象存储
        self._client.put_object(self.bucket, uri, io.BytesIO(data), length=len(data))
        return f"s3://{self.bucket}/{uri}"

    def get(self, uri: str) -> bytes:                 # pragma: no cover - 需对象存储
        try:
            resp = self._client.get_object(self.bucket, uri)
            try:
                return resp.read()
            finally:
                resp.close()
                resp.release_conn()
        except BackendError:
            raise
        except Exception as exc:                      # noqa: BLE001
            raise BackendError(f"对象不存在或读取失败：s3://{self.bucket}/{uri}：{exc}") from exc

    def exists(self, uri: str) -> bool:               # pragma: no cover - 需对象存储
        try:
            self._client.stat_object(self.bucket, uri)
            return True
        except Exception:                             # noqa: BLE001
            return False


def get_backend(ctx: Ctx, name: str | None = None):
    """按 ``AP_DATA_BACKEND``（auto/dir/minio）选择后端；auto 时 MinIO 不可用即降级 dir。"""
    backend = (name or os.environ.get("AP_DATA_BACKEND") or "auto").lower()
    if backend in ("dir", "local", "file"):
        return DirBackend(data_root(ctx))
    if backend in ("minio", "s3", "oss"):
        endpoint = os.environ.get("AP_MINIO_ENDPOINT")
        if not endpoint:
            raise BackendError("AP_DATA_BACKEND=minio 但未设置 AP_MINIO_ENDPOINT")
        return MinioBackend(
            endpoint=endpoint,
            access_key=os.environ.get("AP_MINIO_ACCESS_KEY", "minioadmin"),
            secret_key=os.environ.get("AP_MINIO_SECRET_KEY", "minioadmin"),
            bucket=os.environ.get("AP_DATA_BUCKET", DEFAULT_BUCKET),
            secure=os.environ.get("AP_MINIO_SECURE", "").lower() in ("1", "true", "yes"),
        )
    if backend != "auto":
        raise BackendError(f"未知 AP_DATA_BACKEND：{backend}")
    if os.environ.get("AP_MINIO_ENDPOINT"):           # auto：配了对象存储才尝试
        try:
            return MinioBackend(
                endpoint=os.environ["AP_MINIO_ENDPOINT"],
                access_key=os.environ.get("AP_MINIO_ACCESS_KEY", "minioadmin"),
                secret_key=os.environ.get("AP_MINIO_SECRET_KEY", "minioadmin"),
                bucket=os.environ.get("AP_DATA_BUCKET", DEFAULT_BUCKET),
                secure=os.environ.get("AP_MINIO_SECURE", "").lower() in ("1", "true", "yes"),
            )
        except BackendError as exc:
            logger.warning("MinIO 不可用，降级为本地数据目录（5C）：%s", exc)
    return DirBackend(data_root(ctx))


# ── manifest ─────────────────────────────────────────────────
def build_manifest(ctx: Ctx, datasets: tuple[str, ...] = DATASETS) -> dict:
    """按盘上数据重算 manifest 并落 ``<remote>/manifest.json``（幂等）。"""
    entries: dict[str, dict] = {}
    for ds in datasets:
        root = _dataset_dir(ctx, ds)
        files = _iter_files(root)
        if not files:
            continue
        archive = _tar_bytes(root)
        entries[ds] = {
            "uri": f"{ARCHIVE_DIR}/{ds}.tar.gz",
            "sha256": hashlib.sha256(archive).hexdigest(),
            "bytes": len(archive),
            "files": len(files),
            "tree": tree_digest(root),
            "paths": [p.relative_to(root).as_posix() for p in files],
        }
    manifest = {
        "version": MANIFEST_VERSION,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "datasets": entries,
        "note": "D5/5B：数据本体不入 git；按 uri 从对象存储（无则 AP_DATA_DIR）取回，"
                "sha256/tree 校验；离线可回落 tests/fixtures/data_small。",
    }
    path = manifest_path(ctx)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def read_manifest(ctx: Ctx) -> dict | None:
    path = manifest_path(ctx)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        logger.warning("manifest 不可解析：%s", path)
        return None


# ── 上传 / 下载 / 校验 ────────────────────────────────────────
def upload(ctx: Ctx, datasets: tuple[str, ...] = DATASETS, backend=None) -> dict:
    """打包上传 + 落 manifest（先写本地 manifest，再上传归档与 manifest）。"""
    be = backend or get_backend(ctx)
    manifest = build_manifest(ctx, datasets)
    if not manifest["datasets"]:
        return {"backend": be.name, "uploaded": [], "reason": "无可上传数据集（目录为空）"}
    uploaded = []
    for ds, entry in manifest["datasets"].items():
        archive = _tar_bytes(_dataset_dir(ctx, ds))
        if hashlib.sha256(archive).hexdigest() != entry["sha256"]:   # 打包期间数据被改
            raise BackendError(f"{ds} 在校验窗口内被修改，请重试")
        uri = be.put(entry["uri"], archive)
        uploaded.append({"dataset": ds, "uri": entry["uri"], "sha256": entry["sha256"],
                         "bytes": entry["bytes"], "files": entry["files"], "stored": uri})
    be.put(MANIFEST_NAME, manifest_path(ctx).read_bytes())
    return {**be.describe(), "uploaded": uploaded,
            "manifest": str(manifest_path(ctx)), "datasets": list(manifest["datasets"])}


def _extract(archive: bytes, dest: Path) -> None:
    """解包到临时目录后整体替换（不留半套数据）。"""
    tmp = dest.with_name(dest.name + ".incoming")
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    try:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
            tar.extractall(tmp, filter="data")
        if dest.exists():
            shutil.rmtree(dest)
        shutil.move(str(tmp), str(dest))
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)


def download(ctx: Ctx, datasets: tuple[str, ...] = DATASETS, *, force: bool = False,
             backend=None) -> dict:
    """按 manifest 取回归档 → sha256 校验 → 解包到 ``<remote>/<dataset>``。"""
    be = backend or get_backend(ctx)
    manifest = read_manifest(ctx)
    if manifest is None:                      # 本地 manifest 缺失：从后端取（新克隆场景）
        manifest = json.loads(be.get(MANIFEST_NAME).decode("utf-8"))
        manifest_path(ctx).parent.mkdir(parents=True, exist_ok=True)
        manifest_path(ctx).write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                      encoding="utf-8")
    out: dict = {"backend": be.name, "restored": [], "skipped": []}
    for ds in datasets:
        entry = (manifest.get("datasets") or {}).get(ds)
        if not entry:
            out["skipped"].append({"dataset": ds, "reason": "manifest 无此数据集"})
            continue
        dest = _dataset_dir(ctx, ds)
        if dest.exists() and any(dest.iterdir()) and not force:
            if tree_digest(dest) == entry.get("tree"):
                out["skipped"].append({"dataset": ds, "reason": "本地已一致"})
            else:
                out["skipped"].append({"dataset": ds, "reason": "本地已存在且不一致（--force 覆盖）"})
            continue
        archive = be.get(entry["uri"])
        got = hashlib.sha256(archive).hexdigest()
        if got != entry["sha256"]:
            raise BackendError(f"{ds} 归档 sha256 不匹配：manifest={entry['sha256'][:12]} got={got[:12]}")
        _extract(archive, dest)
        if tree_digest(dest) != entry.get("tree"):
            raise BackendError(f"{ds} 解包后 tree 摘要与 manifest 不一致（数据损坏）")
        out["restored"].append({"dataset": ds, "files": entry.get("files"),
                                "bytes": entry.get("bytes"), "dir": str(dest)})
    return out


def verify(ctx: Ctx) -> dict:
    """盘上数据 vs manifest（缺 manifest / 缺文件 / 多文件 / 内容漂移）。"""
    manifest = read_manifest(ctx)
    if manifest is None:
        return {"ok": False, "reason": "manifest 不存在（先 ap data --action manifest）",
                "manifest": str(manifest_path(ctx))}
    results = {}
    for ds, entry in (manifest.get("datasets") or {}).items():
        root = _dataset_dir(ctx, ds)
        on_disk = {p.relative_to(root).as_posix() for p in _iter_files(root)}
        expected = set(entry.get("paths") or [])
        digest = tree_digest(root) if root.is_dir() else None
        results[ds] = {
            "ok": digest == entry.get("tree"),
            "disk_tree": (digest or "")[:12],
            "manifest_tree": str(entry.get("tree") or "")[:12],
            "missing": sorted(expected - on_disk)[:10],
            "extra": sorted(on_disk - expected)[:10],
            "missing_count": len(expected - on_disk),
            "extra_count": len(on_disk - expected),
        }
    return {"ok": all(r["ok"] for r in results.values()) and bool(results),
            "manifest": str(manifest_path(ctx)), "datasets": results}


def status(ctx: Ctx) -> dict:
    """数据面总览：manifest 覆盖、盘上体积、后端选择、夹具可用性、当前数据模式。"""
    manifest = read_manifest(ctx) or {}
    entries = manifest.get("datasets") or {}
    disk = {}
    for ds in DATASETS:
        root = _dataset_dir(ctx, ds)
        files = _iter_files(root)
        disk[ds] = {"exists": root.is_dir(), "files": len(files),
                    "bytes": sum(p.stat().st_size for p in files)}
    try:
        be = get_backend(ctx).describe()
    except BackendError as exc:               # 显式指定 minio 但不可用
        be = {"backend": "unavailable", "reason": str(exc)}
    fixture = fixture_repo_dir()
    marker = ctx.sandbox_dir / ".data_mode.json"
    mode = None
    if marker.is_file():
        try:
            mode = json.loads(marker.read_text(encoding="utf-8"))
        except ValueError:
            mode = {"mode": "unknown"}
    return {
        "manifest": {"path": str(manifest_path(ctx)), "exists": manifest_path(ctx).is_file(),
                     "datasets": {k: {"sha256": v.get("sha256"), "bytes": v.get("bytes"),
                                      "files": v.get("files")} for k, v in entries.items()}},
        "disk": disk,
        "backend": be,
        "data_dir": str(data_root(ctx)),
        "fixture": {"dir": str(fixture) if fixture else None,
                    "available": bool(fixture and fixture.is_dir())},
        "workspace_mode": mode,
        "tracked": "manifest.json only（数据本体已出 git，见 .gitignore）",
    }


# ── 小样本夹具 / 离线回落 ─────────────────────────────────────
def fixture_repo_dir() -> Path | None:
    """随仓库分发的小样本数据（``tests/fixtures/data_small/repo``）；未打包安装时为 None。"""
    root = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "data_small" / "repo"
    return root if root.is_dir() else None


def restore_fixture(ctx: Ctx, dest: Path | None = None) -> dict:
    """把夹具数据铺到工作树（无夹具时退回代码内 ``seed_remote`` 生成的等价小样本）。"""
    target = Path(dest) if dest else ctx.local_repo
    src = fixture_repo_dir()
    if src is not None:
        shutil.copytree(src, target, dirs_exist_ok=True)
        source = "fixture"
    else:                                      # wheel 安装（无 tests/）：代码生成同口径小样本
        from .seed import seed_remote
        seed_remote(target)
        source = "seed"
    files = len(_iter_files(target))
    marker = ctx.sandbox_dir / ".data_mode.json"
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({
            "mode": "fixture", "source": source, "files": files,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "note": "小样本夹具（30 交易日 / 7 标的）；非研究口径，仅保证离线可跑",
        }, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        logger.warning("数据模式登记写入失败：%s", marker)
    return {"source": source, "files": files, "dir": str(target)}


def ensure_local_data(ctx: Ctx, mode: str | None = None) -> dict:
    """保证工作树有可用数据：已有 → 保留；否则按 manifest 取回全量，再不行回落夹具。

    ``mode``（或 ``AP_DATA_MODE``）：``auto``（默认）/ ``fixture``（强制夹具）/ ``full``
    （只允许真实数据，取不到即报错——避免把夹具误当研究数据）。
    """
    ctx.ensure_sandbox()
    local = ctx.local_repo
    if local.is_dir() and any(local.iterdir()):
        return {"source": "existing", "files": len(_iter_files(local)), "dir": str(local)}
    mode = (mode or os.environ.get("AP_DATA_MODE") or "auto").lower()
    if mode in ("full", "dataset"):
        res = download(ctx, datasets=("repo",))
        if ctx.legacy_remote_repo.is_dir():
            ctx._adopt_legacy_layout()
        if not (local.is_dir() and any(local.iterdir())):
            raise BackendError("AP_DATA_MODE=full 但未能取回数据（manifest 或后端缺失）")
        return {**res, "source": "dataset", "files": len(_iter_files(local)), "dir": str(local)}
    if mode == "fixture":
        return restore_fixture(ctx)
    # auto：先试真实数据（不抛错），失败静默回落夹具并登记
    try:
        download(ctx, datasets=("repo",))
        if ctx.legacy_remote_repo.is_dir():
            ctx._adopt_legacy_layout()
    except (BackendError, OSError, ValueError) as exc:
        logger.info("真实数据不可用，回落小样本夹具：%s", exc)
    if local.is_dir() and any(local.iterdir()):
        return {"source": "dataset", "files": len(_iter_files(local)), "dir": str(local)}
    return restore_fixture(ctx)
