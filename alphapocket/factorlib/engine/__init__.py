"""因子计算引擎（架构文档 §16）：单引擎执行器路由——仅 SQL（DuckDB）。

P2 收敛：三套后端 → 留一套。原 python_udf（单标的纯函数 + AST 守卫）与 qlib_expr
（Qlib 表达式 → SQL 翻译子集）零生产定义依赖，已连同 5 份示例定义一并改写为等价 SQL
（口径不变、定义升 PATCH 版 1.0.1），注册中心对二者按「engine 非法」拒绝。
需要表达式口径时直接写 SQL 窗口函数：Ref($c,n) → lag(c,n) OVER (PARTITION BY secid
ORDER BY dt)；Rank(x) → percent_rank() OVER (PARTITION BY dt ORDER BY x)。

约定：
- 定义 SQL 必须产出列 dt / secid / value，可选 used_period / used_announce（PIT 元数据）；
- $start / $end 为 DuckDB 命名参数；窗口须基于全量历史计算，dt 区间过滤放在最外层；
- 统一签名 run(db_path, start, end)，由 materialize 无差别调度。
"""
from factorlib.engine.base import EngineError, Row, normalize_rows
from factorlib.engine.sql_engine import SqlEngine

_ENGINES = {"sql": SqlEngine}


def get_engine(meta):
    """按 FactorMeta.engine 路由执行器（仅 sql；其余按未知引擎拒绝）。"""
    cls = _ENGINES.get(meta.engine)
    if cls is None:
        raise EngineError(f"未知引擎：{meta.engine!r}（仅支持 sql）")
    return cls(meta)


__all__ = [
    "EngineError",
    "Row",
    "SqlEngine",
    "get_engine",
    "normalize_rows",
]
