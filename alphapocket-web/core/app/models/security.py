"""securities 表模型（§5.1；V4-β 多市场扩展）。"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

# 分层股票池（P3，买方研究流程 研究→观察→核心）：tier → 单标的权重上限（%，占组合）
# research：已入覆盖、尚未完成研究，仅允许试仓；watch：研究通过、等待买点，中等上限；
# core：高确信核心持仓，不设层内上限（集中度由组合层面决定：cn4 四标的 25%、单公司
# 影子组合 100% 均合法）。未分层（历史行/缺省）按 research 对待。
TIERS = ("research", "watch", "core")
TIER_CAPS: dict[str, float] = {"research": 5.0, "watch": 10.0, "core": 100.0}
DEFAULT_TIER = "research"


class Security(Base):
    """标的元数据；``secid`` 形态 ``510300.SH`` / ``002014.SZ`` / ``00700.HK`` / ``AAPL.US``。

    V4-β 多市场字段：
    - ``market``：``A``（A股/基金）/ ``HK``（港股）/ ``US``（美股）；
    - ``currency``：交易计价币种 ``CNY`` / ``HKD`` / ``USD``（A股缺省 CNY，历史行回填）；
    - ``hk_connect``：港股通标记——仅港股有意义（``True`` 港股通标的 / ``False`` 非港股通 /
      ``NULL`` 非港股或未知；来源：雪球港股通名单，降级静态快照）。

    P3 分层：``tier`` ∈ ``research`` / ``watch`` / ``core``（见 ``TIERS`` / ``TIER_CAPS``），
    组合校验按层限制单标的权重上限。
    """

    __tablename__ = "securities"

    secid: Mapped[str] = mapped_column(Text, primary_key=True)
    code: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    market: Mapped[str] = mapped_column(Text, nullable=False)
    asset_type: Mapped[str] = mapped_column(Text, nullable=False)
    industry: Mapped[str | None] = mapped_column(Text)
    tier: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'research'"))
    sina_symbol: Mapped[str] = mapped_column(Text, nullable=False)
    ftype: Mapped[str | None] = mapped_column(Text)
    settle: Mapped[str | None] = mapped_column(Text)
    cost: Mapped[str | None] = mapped_column(Text)
    currency: Mapped[str | None] = mapped_column(Text)
    hk_connect: Mapped[bool | None] = mapped_column(Boolean)
    source: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'user'"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )

    @property
    def tier_cap(self) -> float:
        """所在层权重上限（%）；未知/空 tier 按 research 对待。"""
        return TIER_CAPS.get(self.tier or DEFAULT_TIER, TIER_CAPS[DEFAULT_TIER])
