"""Persistent, bounded orchestration for episode editorial review and repair."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from typing import Any, Optional

from sqlalchemy import event, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.sql.dml import Delete as DmlDelete
from sqlalchemy.sql.dml import Insert as DmlInsert
from sqlalchemy.sql.dml import Update as DmlUpdate
from sqlalchemy.sql.elements import TextClause

from ...models.character import Character
from ...models.project import Episode, Project
from .episode_quality import (
    analyze_episode_script,
    script_fingerprint,
    summary_matches_script,
)
from .review import _failed_editorial_report, normalize_editorial_review


MAX_REWRITES = 2
_UNTRUSTED_REVIEW_CODES = {
    "editorial_review_invalid",
    "editorial_review_unavailable",
}
_SESSION_WRITE_INFO_KEY = "editorial_gate_uncommitted_write"
_SESSION_LISTENER_MARKER = "_editorial_gate_write_listeners_installed"
_TEXT_WRITE_TOKENS = {
    "alter",
    "attach",
    "create",
    "delete",
    "detach",
    "drop",
    "insert",
    "merge",
    "reindex",
    "replace",
    "truncate",
    "update",
    "vacuum",
}


@dataclass
class EditorialGateResult:
    report: dict
    script: str
    passed: bool
    attempts: int


def _first_sql_token(sql: str) -> str:
    remaining = sql.lstrip()
    while remaining:
        if remaining.startswith("--"):
            newline = remaining.find("\n")
            if newline == -1:
                return ""
            remaining = remaining[newline + 1 :].lstrip()
            continue
        if remaining.startswith("/*"):
            end = remaining.find("*/")
            if end == -1:
                return ""
            remaining = remaining[end + 2 :].lstrip()
            continue
        break
    return remaining.split(None, 1)[0].lower() if remaining else ""


def _cte_terminal_sql_token(sql: str) -> str:
    """Return the top-level command following a WITH clause.

    CTE bodies are parenthesized, so the command that consumes them is the
    next unquoted, non-comment word at parenthesis depth zero.
    """

    depth = 0
    index = 0
    words: list[str] = []
    length = len(sql)
    while index < length:
        char = sql[index]
        if char.isspace():
            index += 1
            continue
        if sql.startswith("--", index):
            newline = sql.find("\n", index + 2)
            index = length if newline == -1 else newline + 1
            continue
        if sql.startswith("/*", index):
            end = sql.find("*/", index + 2)
            index = length if end == -1 else end + 2
            continue
        if char in "'\"`":
            quote = char
            index += 1
            while index < length:
                if sql[index] == quote:
                    if index + 1 < length and sql[index + 1] == quote:
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            continue
        if char == "(":
            depth += 1
            index += 1
            continue
        if char == ")":
            depth = max(0, depth - 1)
            index += 1
            continue
        if char.isalpha() or char == "_":
            end = index + 1
            while end < length and (sql[end].isalnum() or sql[end] in "$_"):
                end += 1
            if depth == 0:
                words.append(sql[index:end].lower())
            index = end
            continue
        index += 1

    for word in words[1:]:
        if word in _TEXT_WRITE_TOKENS or word in {"select", "values"}:
            return word
    return ""


def _statement_may_write(statement: Any, execute_state: Any = None) -> bool:
    if execute_state is not None and (
        execute_state.is_insert
        or execute_state.is_update
        or execute_state.is_delete
    ):
        return True
    if isinstance(statement, (DmlInsert, DmlUpdate, DmlDelete)):
        return True
    if bool(getattr(statement, "is_dml", False)):
        return True
    if isinstance(statement, TextClause):
        command = _first_sql_token(statement.text)
        if command == "with":
            command = _cte_terminal_sql_token(statement.text)
        return command in _TEXT_WRITE_TOKENS
    return False


def _mark_session_write(session: Session) -> None:
    session.info[_SESSION_WRITE_INFO_KEY] = True


def _track_session_execute_write(execute_state) -> None:
    if _statement_may_write(execute_state.statement, execute_state):
        _mark_session_write(execute_state.session)


def _track_session_flush_write(session, flush_context) -> None:
    if session.new or session.dirty or session.deleted:
        _mark_session_write(session)


def _clear_session_write_marker(session, transaction) -> None:
    if transaction.parent is None and not session.in_transaction():
        session.info.pop(_SESSION_WRITE_INFO_KEY, None)


def _install_session_write_listeners() -> None:
    """Install process-wide Session listeners exactly once across reloads."""

    if getattr(Session, _SESSION_LISTENER_MARKER, False):
        return
    event.listen(Session, "do_orm_execute", _track_session_execute_write)
    event.listen(Session, "after_flush", _track_session_flush_write)
    event.listen(Session, "after_transaction_end", _clear_session_write_marker)
    setattr(Session, _SESSION_LISTENER_MARKER, True)


_install_session_write_listeners()


def _caller_session_has_writes(db) -> bool:
    return bool(
        db.new
        or db.dirty
        or db.deleted
        or db.info.get(_SESSION_WRITE_INFO_KEY)
    )


def _summary_payload(value: Any) -> Optional[dict]:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {"one_line_summary": value[:500]}
    return parsed if isinstance(parsed, dict) else {"one_line_summary": value[:500]}


async def _previous_summary(db, episode: Episode) -> Optional[dict]:
    previous = (
        await db.execute(
            select(Episode)
            .where(
                Episode.project_id == episode.project_id,
                Episode.episode_number < episode.episode_number,
            )
            .order_by(Episode.episode_number.desc())
            .limit(1)
        )
    ).scalars().first()
    if previous is None:
        return None
    if not summary_matches_script(previous.summary, previous.script_content or ""):
        return None
    return _summary_payload(previous.summary)


async def _characters_payload(db, project_id: int) -> list[dict[str, Any]]:
    characters = list(
        (
            await db.execute(
                select(Character)
                .where(Character.project_id == project_id)
                .order_by(Character.sort_order, Character.id)
            )
        )
        .scalars()
        .all()
    )
    fields = (
        "name",
        "role_type",
        "role_description",
        "age",
        "appearance",
        "personality",
        "motivation",
        "conflict",
        "satisfaction_role",
        "catchphrase",
        "costume",
        "hairstyle",
        "accessories",
    )
    return [
        {field: getattr(character, field, None) for field in fields}
        for character in characters
    ]


def _attempt_record(attempt: int, script: str, report: dict) -> dict[str, Any]:
    return {
        "attempt": attempt,
        "fingerprint": script_fingerprint(script),
        "score": report.get("score", 0.0),
        "passed": bool(report.get("passed")),
    }


def _has_untrusted_review_failure(report: dict) -> bool:
    return any(
        item.get("code") in _UNTRUSTED_REVIEW_CODES
        for item in report.get("blockers", [])
        if isinstance(item, dict)
    )


def _targeted_findings(report: dict) -> list[dict[str, Any]]:
    blockers = [
        item for item in report.get("blockers", []) if isinstance(item, dict)
    ]
    repairs = [
        item for item in report.get("repair_targets", []) if isinstance(item, dict)
    ]
    repairs.sort(
        key=lambda item: (
            float(item.get("impact", 0.0))
            if isinstance(item.get("impact"), (int, float))
            and not isinstance(item.get("impact"), bool)
            else 0.0
        ),
        reverse=True,
    )
    return blockers + repairs[:3]


def _replace_last_attempt(
    attempts: list[dict[str, Any]], attempt: int, script: str, report: dict
) -> None:
    record = _attempt_record(attempt, script, report)
    if attempts:
        attempts[-1] = record
    else:
        attempts.append(record)


def _merge_quality(existing: Any, report: dict) -> dict[str, Any]:
    merged = dict(existing) if isinstance(existing, dict) else {}
    # `stale` is editorial state, not a named downstream subreport. A freshly
    # persisted formal review supersedes it, while storyboard/compose evidence
    # remains untouched by this top-level merge.
    merged.pop("stale", None)
    merged.pop("stale_reason", None)
    merged.update(report)
    return merged


def _review_notes(report: dict) -> str:
    return json.dumps(
        {
            "passed": report["passed"],
            "score": report["score"],
            "blockers": report["blockers"],
            "warnings": report["warnings"],
            "repair_targets": report["repair_targets"],
        },
        ensure_ascii=False,
    )


def _script_condition(script: Optional[str]):
    return Episode.script_content.is_(None) if script is None else Episode.script_content == script


def _isolated_session_factory(db) -> async_sessionmaker[AsyncSession]:
    """Create short-lived gate sessions without borrowing caller transactions."""

    if db.bind is None:
        raise RuntimeError("editorial gate requires a bound async session")
    # A caller can bind its session to one AsyncConnection. Reusing that
    # connection would join its transaction, so promote it back to its engine
    # before creating the independent gate sessions.
    bind = db.bind.engine if isinstance(db.bind, AsyncConnection) else db.bind
    return async_sessionmaker(bind=bind, class_=AsyncSession, expire_on_commit=False)


def _sync_caller_episode(
    episode: Episode,
    *,
    script: str,
    report: dict,
    status: str,
    summary: Optional[dict] = None,
    title: Optional[str] = None,
) -> None:
    """Keep a clean caller identity map coherent without opening its transaction."""

    set_committed_value(episode, "script_content", script)
    set_committed_value(episode, "quality_score", report)
    set_committed_value(episode, "status", status)
    set_committed_value(episode, "review_notes", _review_notes(report))
    if summary is not None:
        set_committed_value(episode, "summary", json.dumps(summary, ensure_ascii=False))
    if title is not None:
        set_committed_value(episode, "title", title)


async def _generate_summary(writer, episode_number: int, script: str) -> Optional[dict]:
    """Perform the optional provider call before the short write transaction."""

    generate_summary = getattr(writer, "generate_episode_summary", None)
    if not callable(generate_summary):
        return None
    try:
        summary = await generate_summary(
            episode_number=episode_number,
            script_content=script,
        )
    except Exception:
        return None
    if not isinstance(summary, dict) or "raw_text" in summary:
        return None
    persisted = dict(summary)
    persisted["script_fingerprint"] = script_fingerprint(script)
    return persisted


async def run_episode_editorial_gate(
    db,
    writer,
    project,
    episode,
    *,
    allow_rewrite: bool,
    max_rewrites: int = MAX_REWRITES,
) -> EditorialGateResult:
    """Review immutable input, then atomically persist only an unchanged draft."""

    # This service is given a caller-owned session. Never commit or roll back
    # it. A SQLAlchemy read can autobegin a transaction, so we only refuse
    # caller write state we can identify without mutating the session.
    if _caller_session_has_writes(db):
        pending_script = str(episode.script_content or "")
        pending_report = _failed_editorial_report(
            "editorial_session_pending",
            deterministic=analyze_episode_script(pending_script),
            script=pending_script,
            attempt=0,
            message="调用方存在未提交的 ORM 修改，请先完成事务后重新审核",
        )
        return EditorialGateResult(
            report=pending_report,
            script=pending_script,
            passed=False,
            attempts=0,
        )

    try:
        rewrite_limit = max(0, min(MAX_REWRITES, int(max_rewrites)))
    except (TypeError, ValueError):
        rewrite_limit = MAX_REWRITES

    episode_id = episode.id
    project_id = project.id
    factory = _isolated_session_factory(db)
    async with factory() as snapshot_db:
        persisted_episode = await snapshot_db.get(Episode, episode_id)
        persisted_project = await snapshot_db.get(Project, project_id)
        if persisted_episode is None or persisted_project is None:
            raise RuntimeError("episode or project disappeared before editorial review")
        episode_number = persisted_episode.episode_number
        initial_script = str(persisted_episode.script_content or "")
        initial_fingerprint = script_fingerprint(initial_script)
        episode_outline = str(persisted_episode.outline or "")
        previous_summary = await _previous_summary(snapshot_db, persisted_episode)
        has_current_summary = summary_matches_script(
            persisted_episode.summary, initial_script
        )
        characters = await _characters_payload(snapshot_db, project_id)
        story_plan = copy.deepcopy(persisted_project.story_structure or {})

    script = initial_script
    attempt_records: list[dict[str, Any]] = []
    report: dict[str, Any]

    for attempt in range(rewrite_limit + 1):
        deterministic = analyze_episode_script(
            script, previous_summary=previous_summary
        )
        try:
            raw = await writer.review_episode_editorially(
                episode_number=episode_number,
                script_content=script,
                deterministic_report=deterministic,
                previous_summary=previous_summary,
                story_plan=story_plan,
                episode_outline=episode_outline,
                characters=characters,
            )
        except Exception:
            report = _failed_editorial_report(
                "editorial_review_unavailable",
                deterministic=deterministic,
                script=script,
                attempt=attempt,
                message="正式 AI 编辑审核服务暂不可用",
            )
            attempt_records.append(_attempt_record(attempt, script, report))
            break

        report = normalize_editorial_review(
            raw,
            deterministic=deterministic,
            script=script,
            attempt=attempt,
        )
        attempt_records.append(_attempt_record(attempt, script, report))
        if (
            report["passed"]
            or not allow_rewrite
            or attempt == rewrite_limit
            or _has_untrusted_review_failure(report)
        ):
            break

        try:
            rewritten = await writer.rewrite_episode_from_findings(
                episode_number=episode_number,
                script_content=script,
                findings=_targeted_findings(report),
                story_plan=story_plan,
                episode_outline=episode_outline,
                characters=characters,
                previous_summary=previous_summary,
            )
        except Exception:
            report = _failed_editorial_report(
                "editorial_review_unavailable",
                deterministic=deterministic,
                script=script,
                attempt=attempt,
                message="定向改写服务暂不可用",
            )
            _replace_last_attempt(attempt_records, attempt, script, report)
            break
        if not isinstance(rewritten, str) or not rewritten.strip():
            report = _failed_editorial_report(
                "editorial_review_invalid",
                deterministic=deterministic,
                script=script,
                attempt=attempt,
                message="定向改写未返回有效剧本",
            )
            _replace_last_attempt(attempt_records, attempt, script, report)
            break
        rewritten = rewritten.strip()
        if script_fingerprint(rewritten) == script_fingerprint(script):
            report = _failed_editorial_report(
                "editorial_rewrite_unchanged",
                deterministic=deterministic,
                script=script,
                attempt=attempt,
                message="定向改写未产生新的剧本版本",
            )
            _replace_last_attempt(attempt_records, attempt, script, report)
            break
        script = rewritten

    report["attempts"] = attempt_records
    # AutoPilot already creates a summary for an unchanged draft. Do not pay for
    # a duplicate provider call unless a rewrite produced a new script or no
    # usable summary exists yet.
    summary = None
    if script_fingerprint(script) != initial_fingerprint or not has_current_summary:
        summary = await _generate_summary(writer, episode_number, script)

    # Compare-and-swap makes the read/commit gap safe even on SQLite, where a
    # SELECT FOR UPDATE would not give a reliable row lock. Each retry gets a
    # new transaction owned by the gate, never by its caller.
    for _ in range(3):
        async with factory() as write_db:
            current = await write_db.get(Episode, episode_id)
            if current is None:
                raise RuntimeError("episode disappeared during editorial review")
            observed_script = current.script_content
            current_script = str(observed_script or "")
            if script_fingerprint(current_script) != initial_fingerprint:
                conflict_deterministic = analyze_episode_script(
                    current_script, previous_summary=previous_summary
                )
                conflict_report = _failed_editorial_report(
                    "editorial_review_conflict",
                    deterministic=conflict_deterministic,
                    script=current_script,
                    attempt=len(attempt_records),
                    message="审核期间剧本已被较新的修改替换，请基于当前版本重新审核",
                )
                conflict_report["attempts"] = attempt_records
                persisted = _merge_quality(current.quality_score, conflict_report)
                result = await write_db.execute(
                    update(Episode)
                    .where(Episode.id == episode_id, _script_condition(observed_script))
                    .values(
                        quality_score=persisted,
                        status="reviewed",
                        review_notes=_review_notes(conflict_report),
                    )
                    .execution_options(synchronize_session="fetch")
                )
                if result.rowcount != 1:
                    continue
                try:
                    await write_db.commit()
                except Exception:
                    await write_db.rollback()
                    raise
                _sync_caller_episode(
                    episode,
                    script=current_script,
                    report=persisted,
                    status="reviewed",
                )
                return EditorialGateResult(
                    report=persisted,
                    script=current_script,
                    passed=False,
                    attempts=len(attempt_records),
                )

            persisted = _merge_quality(current.quality_score, report)
            values: dict[str, Any] = {
                "script_content": script,
                "quality_score": persisted,
                "status": "approved" if report["passed"] else "reviewed",
                "review_notes": _review_notes(report),
            }
            if summary is not None:
                values["summary"] = json.dumps(summary, ensure_ascii=False)
                values["title"] = summary.get("title") or current.title
            result = await write_db.execute(
                update(Episode)
                .where(Episode.id == episode_id, _script_condition(observed_script))
                .values(**values)
                .execution_options(synchronize_session="fetch")
            )
            if result.rowcount != 1:
                continue
            try:
                await write_db.commit()
            except Exception:
                await write_db.rollback()
                raise
            _sync_caller_episode(
                episode,
                script=script,
                report=persisted,
                status=values["status"],
                summary=summary,
                title=values.get("title"),
            )
            return EditorialGateResult(
                report=persisted,
                script=script,
                passed=bool(report["passed"]),
                attempts=len(attempt_records),
            )
    raise RuntimeError("episode changed repeatedly during editorial review")


__all__ = ["EditorialGateResult", "run_episode_editorial_gate"]
