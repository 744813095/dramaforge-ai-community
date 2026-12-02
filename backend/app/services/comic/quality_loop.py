"""Three-attempt automatic quality loop for comic shot generation."""

from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional, Sequence
from uuid import uuid4

from ..production.contracts import Domain, FindingSeverity, QualityFinding
from ..production.retry_policy import RetryAction, decide_retry

GenerateFn = Callable[[Any, "LoopState"], Awaitable[Any]]
EvaluateFn = Callable[[Any, Any], Awaitable[Any]]
AdoptFn = Callable[[Any], Awaitable[Any]]
EnqueueFn = Callable[..., Awaitable[Any]]


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


async def persist_quality_findings(
    db: Any,
    *,
    job_id: str,
    artifact_id: str,
    shot_id: Optional[str],
    findings: Sequence[Any],
) -> list[str]:
    """Persist QualityFinding objects as QualityFindingRecord rows; return IDs."""
    from ...models.quality_production import QualityFindingRecord

    ids: list[str] = []
    items = list(findings or [])
    if not items:
        items = [
            QualityFinding(
                code="comic.quality.max_content_attempts",
                severity=FindingSeverity.BLOCKING,
                domain=Domain.COMIC,
                shot_id=shot_id,
                detector="comic.quality_loop",
                message="达到最大内容尝试次数，需人工复核",
                blocks_publish=True,
            )
        ]
    for item in items:
        if isinstance(item, dict):
            code = str(item.get("code") or "comic.quality.unknown")
            severity = str(item.get("severity") or "blocking")
            detector = str(item.get("detector") or "comic.quality_loop")
            message = str(item.get("message") or code)
            blocks = bool(item.get("blocks_publish") or severity == "blocking")
            payload = dict(item)
        else:
            code = str(getattr(item, "code", "comic.quality.unknown"))
            severity_obj = getattr(item, "severity", FindingSeverity.BLOCKING)
            severity = getattr(severity_obj, "value", severity_obj)
            detector = str(getattr(item, "detector", "comic.quality_loop") or "comic.quality_loop")
            message = str(getattr(item, "message", code) or code)
            blocks = bool(getattr(item, "blocks_publish", severity == "blocking"))
            payload = item.model_dump(mode="json") if hasattr(item, "model_dump") else {"code": code, "message": message}
        record = QualityFindingRecord(
            id=str(uuid4()),
            job_id=str(job_id),
            artifact_version_id=str(artifact_id),
            shot_id=shot_id,
            code=code,
            severity=str(severity),
            detector=detector,
            payload=payload,
            blocks_publish=blocks,
        )
        db.add(record)
        await db.flush()
        ids.append(record.id)
    return ids

_REPAIR_CONSTRAINTS = {
    "comic.identity.drift": "strict character identity lock, same face and hairstyle as reference, no face drift",
    "comic.identity.below_threshold": "strengthen identity lock against canonical reference views",
    "comic.identity.face_similarity": "match principal face embedding to reference front view",
    "comic.anatomy": "correct anatomy, natural hands and limbs, no fused fingers",
    "comic.people.extra": "exact cast only, no extra people",
    "comic.people.missing": "include all required characters clearly",
    "comic.prop.broken": "intact key props, no broken or deformed objects",
    "comic.motion.morph": "stable face and garment across motion, no morphing",
    "comic.garment.morph": "consistent costume, no outfit change mid-shot",
}


@dataclass
class LoopState:
    content_attempt: int = 1
    transport_attempt: int = 1
    seed: int = 0
    preferred_config_id: Optional[int] = None
    excluded_config_ids: list[int] = field(default_factory=list)
    accumulated_cost: float = 0.0


@dataclass
class LoopAttempt:
    action: str
    reason: str
    score: float
    content_attempt: int
    transport_attempt: int
    artifact_id: str
    finding_codes: list[str] = field(default_factory=list)


@dataclass
class ComicLoopResult:
    accepted: bool
    attempts: list[LoopAttempt]
    artifact_version_ids: list[str]
    accepted_artifact: Any = None
    review_item: Any = None
    total_cost: float = 0.0
    package: Any = None


def _finding_codes(findings: Sequence[Any]) -> list[str]:
    codes: list[str] = []
    for item in findings or []:
        code = getattr(item, "code", None)
        if code is None and isinstance(item, dict):
            code = item.get("code")
        if code:
            codes.append(str(code))
    return codes


def _repair_constraints(findings: Sequence[Any]) -> list[str]:
    constraints: list[str] = []
    for code in _finding_codes(findings):
        lowered = code.lower()
        for marker, text in _REPAIR_CONSTRAINTS.items():
            if marker in lowered or lowered.startswith(marker):
                constraints.append(text)
                break
        else:
            if "identity" in lowered or "face" in lowered:
                constraints.append(_REPAIR_CONSTRAINTS["comic.identity.drift"])
            elif "anatomy" in lowered or "finger" in lowered:
                constraints.append(_REPAIR_CONSTRAINTS["comic.anatomy"])
            elif "people" in lowered:
                constraints.append(_REPAIR_CONSTRAINTS["comic.people.extra"])
            elif "prop" in lowered:
                constraints.append(_REPAIR_CONSTRAINTS["comic.prop.broken"])
            elif "morph" in lowered or "motion" in lowered:
                constraints.append(_REPAIR_CONSTRAINTS["comic.motion.morph"])
    # Stable unique order.
    return list(dict.fromkeys(constraints))


def _apply_prompt_repair(package: Any, findings: Sequence[Any], seed: int) -> Any:
    constraints = _repair_constraints(findings)
    if not constraints:
        constraints = [
            "improve identity lock, anatomy, composition, and shot intent fidelity",
            f"seed-variant:{seed}",
        ]
    negative = str(getattr(package, "negative_prompt", "") or "")
    visual = str(getattr(package, "visual_prompt", "") or "")
    addition = "; ".join(constraints)
    if addition not in negative:
        negative = (negative + ", " + addition).strip(", ").strip()
    if addition not in visual:
        visual = (visual + "。约束：" + addition).strip()
    updates = {
        "negative_prompt": negative,
        "visual_prompt": visual,
    }
    if hasattr(package, "model_copy"):
        return package.model_copy(update=updates)
    # Duck-typed mutable package.
    for key, value in updates.items():
        try:
            setattr(package, key, value)
        except Exception:
            pass
    return package


def _score_of(evaluation: Any) -> float:
    score = getattr(evaluation, "score", None)
    if score is None and isinstance(evaluation, dict):
        score = evaluation.get("score")
    try:
        return float(score)
    except (TypeError, ValueError):
        return 0.0


def _findings_of(evaluation: Any) -> list[Any]:
    findings = getattr(evaluation, "findings", None)
    if findings is None and isinstance(evaluation, dict):
        findings = evaluation.get("findings")
    return list(findings or [])


def _cost_of(evaluation: Any) -> float:
    evidence = getattr(evaluation, "evidence", None) or {}
    if isinstance(evidence, dict) and evidence.get("estimated_cost") is not None:
        try:
            return float(evidence["estimated_cost"])
        except (TypeError, ValueError):
            pass
    report = getattr(evaluation, "quality_report", None) or {}
    if isinstance(report, dict) and report.get("estimated_cost") is not None:
        try:
            return float(report["estimated_cost"])
        except (TypeError, ValueError):
            pass
    return 0.0


def _config_id_of(evaluation: Any, artifact: Any) -> Optional[int]:
    evidence = getattr(evaluation, "evidence", None) or {}
    if isinstance(evidence, dict) and evidence.get("provider_config_id") is not None:
        try:
            return int(evidence["provider_config_id"])
        except (TypeError, ValueError):
            pass
    params = getattr(artifact, "parameters", None) or {}
    if isinstance(params, dict) and params.get("config_id") is not None:
        try:
            return int(params["config_id"])
        except (TypeError, ValueError):
            pass
    return None


async def run_comic_quality_loop(context: Any) -> ComicLoopResult:
    """Generate → register/evaluate → decide → accept | retry | review.

    ``context`` is a duck-typed object/namespace with:
    - package: ShotPackage
    - generate(package, state) -> artifact
    - evaluate(package, artifact) -> evaluation (score/findings/evidence)
    - adopt(artifact) optional
    - enqueue_review(**kwargs) optional (required when review is chosen)
    - resume_from: images|clips|compose
    - initial_seed, initial_config_id optional
    """
    package = getattr(context, "package")
    generate: GenerateFn = getattr(context, "generate")
    evaluate: EvaluateFn = getattr(context, "evaluate")
    adopt: Optional[AdoptFn] = getattr(context, "adopt", None)
    enqueue_review: Optional[EnqueueFn] = getattr(context, "enqueue_review", None)
    resume_from = str(getattr(context, "resume_from", "images") or "images")

    state = LoopState(
        content_attempt=1,
        transport_attempt=1,
        seed=int(getattr(context, "initial_seed", 0) or 0),
        preferred_config_id=getattr(context, "initial_config_id", None),
        excluded_config_ids=[],
        accumulated_cost=0.0,
    )

    attempts: list[LoopAttempt] = []
    artifact_ids: list[str] = []
    artifacts: list[Any] = []
    working_package = package

    # Hard stop: content attempts never exceed policy max (default 3).
    max_rounds = 8
    for _ in range(max_rounds):
        artifact = await generate(working_package, state)
        artifact_id = str(getattr(artifact, "id"))
        artifact_ids.append(artifact_id)
        artifacts.append(artifact)

        evaluation = await evaluate(working_package, artifact)
        score = _score_of(evaluation)
        findings = _findings_of(evaluation)
        state.accumulated_cost += _cost_of(evaluation)
        config_id = _config_id_of(evaluation, artifact)

        # Honor shared decide_retry exactly (content_attempt >= 3 forces review).
        decision = decide_retry(
            score,
            findings,
            content_attempt=state.content_attempt,
            transport_attempt=state.transport_attempt,
            failed_config_ids=list(state.excluded_config_ids),
            accumulated_cost=state.accumulated_cost,
            budget_limit=getattr(context, "budget_limit", None),
        )
        attempts.append(
            LoopAttempt(
                action=decision.action.value,
                reason=decision.reason,
                score=score,
                content_attempt=state.content_attempt,
                transport_attempt=state.transport_attempt,
                artifact_id=artifact_id,
                finding_codes=_finding_codes(findings),
            )
        )

        if decision.action is RetryAction.ACCEPT:
            if adopt is not None:
                artifact = await adopt(artifact)
            else:
                try:
                    artifact.status = "accepted"
                    artifact.is_current = True
                except Exception:
                    pass
            return ComicLoopResult(
                accepted=True,
                attempts=attempts,
                artifact_version_ids=list(artifact_ids),
                accepted_artifact=artifact,
                review_item=None,
                total_cost=state.accumulated_cost,
                package=working_package,
            )

        if decision.action is RetryAction.REVIEW:
            review_item = None
            if enqueue_review is not None:
                job_id = str(getattr(working_package, "job_id", "") or "")
                shot_id = str(getattr(working_package, "shot_id", "") or "") or None
                finding_ids: list[str] = []
                persist = getattr(context, "persist_findings", None)
                db = getattr(context, "db", None)
                if callable(persist):
                    finding_ids = list(
                        await _maybe_await(
                            persist(
                                job_id=job_id,
                                artifact_id=artifact_id,
                                shot_id=shot_id,
                                findings=findings,
                            )
                        )
                        or []
                    )
                elif db is not None:
                    finding_ids = await persist_quality_findings(
                        db,
                        job_id=job_id,
                        artifact_id=artifact_id,
                        shot_id=shot_id,
                        findings=findings,
                    )
                if not finding_ids:
                    if db is not None:
                        finding_ids = await persist_quality_findings(
                            db,
                            job_id=job_id,
                            artifact_id=artifact_id,
                            shot_id=shot_id,
                            findings=[],
                        )
                    else:
                        finding_ids = ["synthetic-max-content"]
                candidates = [item for item in artifact_ids if item != artifact_id]
                review_item = await enqueue_review(
                    job_id=job_id,
                    current_artifact_id=artifact_id,
                    candidate_artifact_ids=candidates,
                    finding_ids=finding_ids,
                    resume_from=resume_from,
                    shot_id=shot_id,
                    retry_count=state.content_attempt,
                    accumulated_cost=state.accumulated_cost,
                    last_failure_reason=decision.reason,
                )
            mark_review = getattr(context, "mark_review_required", None)
            if callable(mark_review):
                await _maybe_await(mark_review(decision.reason))
            return ComicLoopResult(
                accepted=False,
                attempts=attempts,
                artifact_version_ids=list(artifact_ids),
                accepted_artifact=None,
                review_item=review_item,
                total_cost=state.accumulated_cost,
                package=working_package,
            )

        if decision.action is RetryAction.REPAIR_PROMPT:
            state.seed = int(state.seed) + 17
            working_package = _apply_prompt_repair(working_package, findings, state.seed)
            state.content_attempt = decision.next_content_attempt
            state.transport_attempt = decision.next_transport_attempt
            continue

        if decision.action is RetryAction.SWITCH_PREMIUM:
            if config_id is not None and config_id not in state.excluded_config_ids:
                state.excluded_config_ids.append(int(config_id))
            for item in decision.excluded_config_ids:
                if item not in state.excluded_config_ids:
                    state.excluded_config_ids.append(int(item))
            state.seed = int(state.seed) + 31
            state.preferred_config_id = None  # let router pick next premium
            # Require premium + identity_lock on subsequent generations via package policy.
            policy = getattr(working_package, "quality_policy", None)
            if policy is not None:
                caps = list(getattr(policy, "required_capabilities", None) or [])
                for cap in ("identity_lock", "premium_review"):
                    if cap not in caps:
                        caps.append(cap)
                if hasattr(policy, "model_copy"):
                    policy = policy.model_copy(update={"required_capabilities": caps})
                    if hasattr(working_package, "model_copy"):
                        working_package = working_package.model_copy(
                            update={"quality_policy": policy}
                        )
                else:
                    try:
                        policy.required_capabilities = caps
                    except Exception:
                        pass
            state.content_attempt = decision.next_content_attempt
            state.transport_attempt = decision.next_transport_attempt
            continue

        if decision.action is RetryAction.RETRY_TRANSPORT:
            state.content_attempt = decision.next_content_attempt
            state.transport_attempt = decision.next_transport_attempt
            continue

        # Unknown action — fail closed into review.
        break

    review_item = None
    if enqueue_review is not None and artifact_ids:
        job_id = str(getattr(working_package, "job_id", "") or "")
        shot_id = str(getattr(working_package, "shot_id", "") or "") or None
        current_id = artifact_ids[-1]
        db = getattr(context, "db", None)
        finding_ids: list[str] = []
        if db is not None:
            finding_ids = await persist_quality_findings(
                db,
                job_id=job_id,
                artifact_id=current_id,
                shot_id=shot_id,
                findings=[],
            )
        else:
            finding_ids = ["synthetic-loop-exhausted"]
        review_item = await enqueue_review(
            job_id=job_id,
            current_artifact_id=current_id,
            candidate_artifact_ids=[item for item in artifact_ids if item != current_id],
            finding_ids=finding_ids,
            resume_from=resume_from,
            shot_id=shot_id,
            retry_count=state.content_attempt,
            accumulated_cost=state.accumulated_cost,
            last_failure_reason="loop_exhausted",
        )
    return ComicLoopResult(
        accepted=False,
        attempts=attempts,
        artifact_version_ids=list(artifact_ids),
        accepted_artifact=None,
        review_item=review_item,
        total_cost=state.accumulated_cost,
        package=working_package,
    )


__all__ = [
    "ComicLoopResult",
    "LoopAttempt",
    "LoopState",
    "run_comic_quality_loop",
]
