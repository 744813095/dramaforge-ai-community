"""Strict FactPackage contract tests for knowledge video."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.services.ai_video.facts import (
    FactClaim,
    FactPackage,
    FactSource,
    validate_fact_package,
)


def test_important_claim_requires_reachable_source():
    package = FactPackage(
        topic="模型上下文",
        sources=[
            FactSource(
                source_id="s1",
                name="官方文档",
                url="https://example.test/docs",
                retrieved_at="2026-07-16T10:00:00Z",
                reachable=False,
            )
        ],
        claims=[
            FactClaim(
                claim_id="c1",
                statement="该模型支持一百万上下文",
                source_ids=["s1"],
                importance="important",
                allowed_wording="最高支持一百万上下文",
            )
        ],
    )
    findings = validate_fact_package(package)
    assert "knowledge.source.unreachable" in {item.code for item in findings}


def test_claim_cannot_reference_unknown_source():
    with pytest.raises(ValueError, match="unknown source"):
        FactPackage(
            topic="AI Agent",
            sources=[],
            claims=[
                FactClaim(
                    claim_id="c1",
                    statement="Agent 会调用工具",
                    source_ids=["missing"],
                    importance="important",
                    allowed_wording="Agent 可以调用已配置工具",
                )
            ],
        )


def test_empty_allowed_wording_is_blocking():
    package = FactPackage(
        topic="x",
        sources=[
            FactSource(
                source_id="s1",
                name="n",
                url="https://example.test/a",
                retrieved_at="2026-07-16T10:00:00Z",
                reachable=True,
            )
        ],
        claims=[
            FactClaim(
                claim_id="c1",
                statement="陈述",
                source_ids=["s1"],
                importance="supporting",
                allowed_wording="  ",
            )
        ],
    )
    codes = {item.code for item in validate_fact_package(package)}
    assert "knowledge.claim.wording_empty" in codes


def test_time_sensitive_claim_with_stale_source_is_blocking():
    package = FactPackage(
        topic="价格",
        sources=[
            FactSource(
                source_id="s1",
                name="blog",
                url="https://example.test/price",
                retrieved_at="2026-01-01T00:00:00Z",
                reachable=True,
            )
        ],
        claims=[
            FactClaim(
                claim_id="c1",
                statement="当前最新价格为 10 元",
                source_ids=["s1"],
                importance="important",
                allowed_wording="当前最新公开价格为 10 元",
            )
        ],
    )
    findings = validate_fact_package(
        package,
        now=datetime(2026, 7, 16, tzinfo=timezone.utc),
    )
    assert "knowledge.source.stale" in {item.code for item in findings}
