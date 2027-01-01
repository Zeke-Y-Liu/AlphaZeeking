"""运行时上下文与路径约定（V4-α：目录级 sandbox 模拟，生产为 Docker quant-std 镜像）

工作区目录约定（T0.3 applib 服务化）
------------------------------------
每个工作区（workspace）是一个自包含根目录，Web core 为多 workspace 隔离使用：

    var/ws/<name>/remote      # 版本面（objects/、refs.json、crs.json）；旧 repo/ 只读遗留
    var/ws/<name>/sandbox     # 本地运行时工作区（repo/、data/ap.duckdb、artifacts/、
                              #   logs/、.ap/、checkpoints.json）

阶段 2 · D3（2A）单一可写根
---------------------------
``sandbox/repo`` 是**唯一可写根**（工具读位 = 数据写入位 = 组合物化位）；``remote/``
降级为纯版本面（内容寻址对象 + commit 链 + CR 队列），不再持有工作树副本。
``repo_dir`` 保留为 :attr:`local_repo` 的历史别名，旧调用点无需改动即为单根语义；
``legacy_remote_repo`` 仅供一次性迁移与只读快照读取（回滚窗口内保留，不删）。

`Ctx(root=...)` 注入工作区根时按此结构映射：

    Ctx(root="var/ws/alpha")  →  remote_dir  = var/ws/alpha/remote
                                 sandbox_dir = var/ws/alpha/sandbox

`Ctx()`（root=None，默认）沿用 applib 同级的 `alphapocket/remote`、`alphapocket/sandbox`，
与历史行为逐字节一致（CLI 与 ap-mcp 不受影响）。

生产（Docker）下由环境变量 `AP_WORKSPACE_ROOT`（见 alphapocket-web/.env.example，
默认 `var/ws/default`）提供根路径，core 读取后传入 `Ctx(root=...)`。
"""
from __future__ import annotations
import json, logging, os, hashlib, shutil, time
from pathlib import Path
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# 项目根 = applib/..（本进程内置的默认工作区；root 注入时为显式指定的工作区根）
PROJECT_ROOT = Path(__file__).resolve().parent.parent
REMOTE_DIR = PROJECT_ROOT / "remote"          # 云端替身：远端仓库 + 对象库（生产为云端 OSS/版本服务）
SANDBOX_DIR = PROJECT_ROOT / "sandbox"        # 本地运行时工作区（quant-std 模拟）
CODE_VERSION = "v4-alpha-real+r2a4e91c"   # 模拟 git sha（生产取 git rev-parse HEAD）


@dataclass
class Ctx:
    """工具执行上下文：所有 tool 只经由 Ctx 访问文件系统，禁止逃逸 sandbox"""
    project_root: Path = PROJECT_ROOT
    remote_dir: Path = REMOTE_DIR
    sandbox_dir: Path = SANDBOX_DIR
    code_version: str = CODE_VERSION
    root: Path | None = None    # T0.3：外部（Web core）注入的工作区根；None=沿用 applib 同级（行为不变）

    def __post_init__(self):
        # 仅在显式注入 root 时重算工作区路径；root=None 时不触碰默认，保证向后兼容
        if self.root is not None:
            r = Path(self.root)
            self.remote_dir = r / "remote"
            self.sandbox_dir = r / "sandbox"

    @property
    def repo_dir(self) -> Path:      # 历史别名 → 单一可写根（D3/2A：与 local_repo 同址）
        """数据仓库根。

        阶段 2 · D3（2A）起与 :attr:`local_repo` 指向同一路径（``sandbox/repo``）：
        本 property 保留是为了让历史调用点（``fetch_all`` 写入位等）自动获得单根
        语义。需要读旧双根的遗留副本请用 :attr:`legacy_remote_repo`。
        """
        return self.local_repo

    @property
    def legacy_remote_repo(self) -> Path:   # 旧双根遗留（只读：迁移源 / git 快照对照）
        return self.remote_dir / "repo"

    @property
    def objects_dir(self) -> Path:   # 内容寻址对象库
        return self.remote_dir / "objects"

    @property
    def refs_file(self) -> Path:
        return self.remote_dir / "refs.json"

    @property
    def crs_file(self) -> Path:      # Change Request 队列
        return self.remote_dir / "crs.json"

    @property
    def local_repo(self) -> Path:    # 唯一可写根（工具读位 = 同步写入位）
        return self.sandbox_dir / "repo"

    @property
    def portfolio_dir(self) -> Path:  # 组合物化位（CRUD 与 PG 物化共用同一处，D3）
        return self.local_repo / "portfolio"

    def portfolio_file(self, pid: str) -> Path:
        """组合文件路径（``sandbox/repo/portfolio/{pid}.json``）。"""
        return self.portfolio_dir / f"{pid}.json"

    @property
    def db_path(self) -> Path:
        return self.sandbox_dir / "data" / "ap.duckdb"

    @property
    def artifacts_dir(self) -> Path:
        return self.sandbox_dir / "artifacts"

    @property
    def checkpoints_file(self) -> Path:
        return self.sandbox_dir / "checkpoints.json"

    @property
    def credentials(self) -> Path:
        return self.sandbox_dir / ".ap" / "credentials.json"

    @property
    def profile_file(self) -> Path:
        return self.sandbox_dir / ".ap" / "profile.json"

    def ensure_sandbox(self):
        """quant-std profile：一份运行时定义（生产挂 Docker 镜像，α 用目录隔离模拟）。"""
        self._adopt_legacy_layout()
        for p in (self.local_repo, self.db_path.parent, self.artifacts_dir,
                  self.sandbox_dir / ".ap", self.sandbox_dir / "logs"):
            p.mkdir(parents=True, exist_ok=True)
        if not self.profile_file.exists():
            profile = {
                "profile": "quant-std",
                "image": "quant-std:0.1 (dir-sandbox 模拟; 生产=Docker)",
                "network": "offline (α: 数据经 remote/ 本地替身同步)",
                "limits": {"cpu": 4, "mem_gb": 8},
                "isolation": "cwd 限定 sandbox/；工具仅经 Ctx 访问路径",
            }
            self.profile_file.write_text(json.dumps(profile, ensure_ascii=False, indent=2), encoding="utf-8")

    # ── 一次性布局迁移（D3/2A：双根 → 单根）─────────────────────────────
    def _adopt_legacy_layout(self) -> dict:
        """把旧双根布局的数据并入 ``sandbox/repo``（幂等；不删任何旧文件）。

        旧布局两处历史写入位（阶段 2 前）：

        - ``<ws>/remote/repo``：``fetch_all`` 的写入位，经 ``_clone_to_sandbox``
          （rmtree+copytree）镜像到 sandbox；
        - ``<ws>/repo/portfolio/*.json``：W4 组合 CRUD 的物化位（工具实读不到）。

        收敛动作：

        1. ``sandbox/repo`` 缺失或为空时，从 ``remote/repo`` 整体拷贝（首次迁移）；
           已有内容则跳过——sandbox 是当前工作副本，绝不反向覆盖。
        2. ``<ws>/repo/portfolio/*.json`` 逐文件补缺拷入 ``sandbox/repo/portfolio``
           （同名不覆盖：sandbox 侧更新）。
        3. ``remote/repo`` 原样保留（回滚窗口内可回退），只写迁移登记文件。

        返回 ``{"adopted_remote": bool, "portfolios": [pid…]}``（供日志/审计）。
        """
        out: dict = {"adopted_remote": False, "portfolios": []}
        local = self.local_repo
        legacy = self.legacy_remote_repo
        if (not local.exists() or not any(local.iterdir())) and legacy.is_dir():
            shutil.copytree(legacy, local, dirs_exist_ok=True)
            out["adopted_remote"] = True
            logger.info("布局迁移：remote/repo → sandbox/repo（%s）", local)

        # 旧 W4 物化位（仅 root 注入时存在：<ws>/repo/portfolio）
        if self.root is not None:
            old_dir = Path(self.root) / "repo" / "portfolio"
            if old_dir.is_dir():
                target = self.portfolio_dir
                target.mkdir(parents=True, exist_ok=True)
                for src in sorted(old_dir.glob("*.json")):
                    dst = target / src.name
                    if dst.exists():
                        continue
                    shutil.copy2(src, dst)
                    out["portfolios"].append(src.stem)

        if out["adopted_remote"] or out["portfolios"]:
            marker = self.sandbox_dir / ".layout_migration.json"
            try:
                marker.write_text(json.dumps(
                    {**out, "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                     "from": "remote/repo + <ws>/repo/portfolio", "to": str(local)},
                    ensure_ascii=False, indent=2), encoding="utf-8")
            except OSError:                     # 迁移已生效，登记失败不阻断
                logger.warning("布局迁移登记写入失败：%s", marker)
        return out


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha256_file(p: Path) -> str:
    return sha256_bytes(p.read_bytes())


def sha256_obj(obj) -> str:
    return sha256_bytes(json.dumps(obj, ensure_ascii=False, sort_keys=True).encode("utf-8"))


def new_run_id(prefix="run") -> str:
    return f"{prefix}_{time.strftime('%Y%m%d_%H%M%S')}_{sha256_bytes(str(time.time_ns()).encode())[:6]}"
