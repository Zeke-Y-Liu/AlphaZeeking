"""结构化研究笔记（P0）：模板 + 读取 + upsert。

买方投研方法论把一次研究沉淀为**可跟踪的结构化结论**：先写结论（评级/期限/一句话），
再列支撑论点与证据链，锚定估值与催化，并显式写出风险与跟踪项——之后每次复盘对照
「论点是否被证伪、催化是否兑现」，而不是重写一篇新报告。本模块只做结构校验与落库，
不做评分或推荐（与「引擎不直接动仓位」同款纪律）。

模板七段（``NoteContent``）：结论 / 论点 / 证据 / 估值 / 催化 / 风险 / 跟踪项。
一个分析档案一份笔记（``aid`` 唯一，``PUT`` 即 upsert）。
"""
from __future__ import annotations

from datetime import UTC, datetime
from datetime import date as _date
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AnalysisProfile, AuditLog, ResearchNote

AUDIT_ENTITY = "research_note"
Level = Literal["high", "medium", "low"]
Rating = Literal["overweight", "neutral", "underweight"]
RATINGS: tuple[str, ...] = ("overweight", "neutral", "underweight")


class Thesis(BaseModel):
    """投资论点：可被证伪的一句话陈述；``status`` 随复盘流转。"""

    id: str = Field(min_length=1, max_length=32)
    text: str = Field(min_length=1, max_length=2000)
    weight: Level = "medium"
    status: Literal["tracking", "confirmed", "broken"] = "tracking"


class Evidence(BaseModel):
    """证据：须能回溯出处（财报/公告/调研/行情/研报）；``thesis_id`` 挂到论点形成证据链。"""

    text: str = Field(min_length=1, max_length=2000)
    thesis_id: str | None = Field(None, max_length=32)
    source: str | None = Field(None, max_length=64)
    ref: str | None = Field(None, max_length=200)
    url: str | None = Field(None, max_length=500)


class Conclusion(BaseModel):
    rating: Rating
    horizon: str | None = Field(None, max_length=32)      # 如 "6-12m"
    summary: str = Field("", max_length=4000)              # 一句话结论
    as_of: _date | None = None


class Valuation(BaseModel):
    """估值锚：方法 + 关键假设 + 合理区间；``upside_pct`` 为相对现价上行空间（%）。"""

    method: str | None = Field(None, max_length=64)
    assumptions: str | None = Field(None, max_length=4000)
    fair_low: float | None = None
    fair_high: float | None = None
    upside_pct: float | None = None
    note: str | None = Field(None, max_length=2000)


class Catalyst(BaseModel):
    event: str = Field(min_length=1, max_length=500)
    date: _date | None = None
    impact: Level = "medium"


class Risk(BaseModel):
    text: str = Field(min_length=1, max_length=1000)
    severity: Level = "medium"
    monitor: str | None = Field(None, max_length=500)      # 用什么指标/事件跟踪


class Tracking(BaseModel):
    """跟踪项：指标 + 目标/阈值 + 当前值 + 下次复核日。"""

    metric: str = Field(min_length=1, max_length=200)
    target: str | None = Field(None, max_length=200)
    current: str | None = Field(None, max_length=200)
    next_date: _date | None = None


class NoteContent(BaseModel):
    """研究笔记模板（七段固定）：结论 / 论点 / 证据 / 估值 / 催化 / 风险 / 跟踪项。"""

    conclusion: Conclusion
    thesis: list[Thesis] = Field(default_factory=list, max_length=30)
    evidence: list[Evidence] = Field(default_factory=list, max_length=100)
    valuation: Valuation = Field(default_factory=Valuation)
    catalysts: list[Catalyst] = Field(default_factory=list, max_length=30)
    risks: list[Risk] = Field(default_factory=list, max_length=30)
    tracking: list[Tracking] = Field(default_factory=list, max_length=30)

    @field_validator("valuation")
    @classmethod
    def _fair_range(cls, v: Valuation) -> Valuation:
        if v.fair_low is not None and v.fair_high is not None and v.fair_low > v.fair_high:
            raise ValueError("合理区间下限不得高于上限")
        return v

    @field_validator("evidence")
    @classmethod
    def _evidence_refs(cls, v: list[Evidence], info) -> list[Evidence]:
        ids = {t.id for t in info.data.get("thesis", [])}
        bad = sorted({e.thesis_id for e in v if e.thesis_id and e.thesis_id not in ids})
        if bad:
            raise ValueError(f"证据引用了不存在的论点 id：{bad}")
        return v


def template() -> dict[str, Any]:
    """空白模板（可直接保存为草稿）。"""
    return NoteContent(conclusion=Conclusion(rating="neutral")).model_dump(mode="json")


def _counts(content: dict[str, Any]) -> dict[str, int]:
    return {k: len(content.get(k) or []) for k in ("thesis", "evidence", "catalysts", "risks", "tracking")}


def to_out(note: ResearchNote | None, profile: AnalysisProfile) -> dict[str, Any]:
    return {
        "aid": profile.aid,
        "secid": profile.secid,
        "exists": note is not None,
        "rating": note.rating if note else None,
        "content": note.content if note else template(),
        "created_at": note.created_at if note else None,
        "updated_at": note.updated_at if note else None,
    }


def get_note(db: Session, aid: str) -> ResearchNote | None:
    return db.execute(select(ResearchNote).where(ResearchNote.aid == aid)).scalar_one_or_none()


def read_note(db: Session, profile: AnalysisProfile) -> dict[str, Any]:
    return to_out(get_note(db, profile.aid), profile)


def upsert_note(db: Session, profile: AnalysisProfile, content: NoteContent) -> ResearchNote:
    note = get_note(db, profile.aid)
    payload = content.model_dump(mode="json")
    action = "update"
    if note is None:
        note = ResearchNote(aid=profile.aid, secid=profile.secid, content=payload)
        db.add(note)
        action = "create"
    note.secid, note.rating, note.content = profile.secid, content.conclusion.rating, payload
    note.updated_at = datetime.now(UTC)
    db.add(AuditLog(entity=AUDIT_ENTITY, entity_id=profile.aid, action=action, actor="system",
                    payload={"rating": note.rating, "horizon": content.conclusion.horizon,
                             **_counts(payload)}))
    db.commit()
    db.refresh(note)
    return note


def ratings_by_aid(db: Session, aids: list[str]) -> dict[str, str]:
    """档案 → 结论评级（列表徽章用，免逐条解 JSON）。"""
    rows = db.execute(
        select(ResearchNote.aid, ResearchNote.rating).where(ResearchNote.aid.in_(aids))
    ).all()
    return {aid: rating for aid, rating in rows if rating}
