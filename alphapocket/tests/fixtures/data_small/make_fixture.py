"""生成小样本数据夹具（D5/5B：数据出 git 后的离线回落）。

与 ``applib/seed.py`` 同口径（确定性 30 交易日 / 7 标的），但**落盘为静态夹具**，
让测试、``ap clone`` 与 core 在无网络、未下载全量行情时仍可跑通。

用法（仓库根）：
    PYTHONPATH=alphapocket python3 alphapocket/tests/fixtures/data_small/make_fixture.py

产物：``alphapocket/tests/fixtures/data_small/repo/**``（约 40KB，随仓库分发）。
重构口径变化时重跑本脚本并提交 diff —— 禁止手工编辑夹具内容。
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent            # …/tests/fixtures/data_small
TARGET = ROOT / "repo"


def main() -> int:
    sys.path.insert(0, str(ROOT.parents[2]))       # → alphapocket/（applib 的父目录）
    from applib.seed import seed_remote

    if TARGET.exists():
        shutil.rmtree(TARGET)
    TARGET.mkdir(parents=True)
    written = seed_remote(TARGET)
    files = sorted(p for p in TARGET.rglob("*") if p.is_file())
    total = sum(p.stat().st_size for p in files)
    print(f"fixture: {len(files)} files / {total} bytes → {TARGET}（seed={written}）")
    for p in files:
        print("  -", p.relative_to(TARGET).as_posix())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
