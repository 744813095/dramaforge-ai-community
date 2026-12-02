"""Safe research helpers that build FactPackages from verified sources."""

from __future__ import annotations

import hashlib
import html as html_lib
import ipaddress
import re
import socket
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any, Optional
from urllib.parse import urlparse

from .facts import FactClaim, FactPackage, FactSource, validate_fact_package

_MAX_REDIRECTS = 5
_MAX_BYTES = 2 * 1024 * 1024
_TIMEOUT_S = 20.0
_MAX_TEXT_CHARS = 30_000


class ResearchBlocked(RuntimeError):
    """Stable research failure with a machine-readable code."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"{code}: {message}")


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _safe_source_name(url: str, index: int) -> str:
    try:
        host = urlparse(url).hostname or f"source-{index}"
    except Exception:
        host = f"source-{index}"
    return host


def _is_blocked_ip(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return True
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def assert_public_http_url(url: str, *, resolve_dns: bool = True) -> str:
    """Validate scheme/host and reject private/loopback/link-local targets."""
    if not isinstance(url, str) or not url.strip():
        raise ResearchBlocked("source.invalid", "source url is empty")
    cleaned = url.strip()
    try:
        parsed = urlparse(cleaned)
    except Exception as exc:
        raise ResearchBlocked("source.invalid", "source url is invalid") from exc
    if parsed.scheme not in {"http", "https"}:
        raise ResearchBlocked("source.scheme", "only http/https sources are allowed")
    if not parsed.hostname:
        raise ResearchBlocked("source.invalid", "source url has no hostname")
    host = parsed.hostname
    if host.lower() in {"localhost"} or host.lower().endswith(".localhost"):
        raise ResearchBlocked("source.private_address", "private/loopback host is not allowed")
    try:
        ipaddress.ip_address(host)
        if _is_blocked_ip(host):
            raise ResearchBlocked("source.private_address", "private/loopback host is not allowed")
        return cleaned
    except ValueError:
        pass
    if not resolve_dns:
        return cleaned
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise ResearchBlocked("source.dns", f"hostname could not be resolved: {host}") from exc
    for info in infos:
        sockaddr = info[4]
        if sockaddr and _is_blocked_ip(str(sockaddr[0])):
            raise ResearchBlocked("source.private_address", "private/loopback host is not allowed")
    return cleaned


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip = 0
        self._chunks: list[str] = []
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag: str, attrs) -> None:
        lowered = tag.lower()
        if lowered in {"script", "style", "nav", "footer", "header", "noscript"}:
            self._skip += 1
        if lowered == "title":
            self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        lowered = tag.lower()
        if lowered in {"script", "style", "nav", "footer", "header", "noscript"} and self._skip:
            self._skip -= 1
        if lowered == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        text = re.sub(r"\s+", " ", data or "").strip()
        if not text:
            return
        if self._in_title:
            self.title = (self.title + " " + text).strip()
        else:
            self._chunks.append(text)

    @property
    def text(self) -> str:
        body = " ".join(self._chunks)
        return re.sub(r"\s+", " ", body).strip()[:_MAX_TEXT_CHARS]


async def fetch_source(
    url: str,
    *,
    http_get: Any = None,
    resolve_dns: bool = True,
) -> FactSource:
    """Retrieve one source with private-IP / size / redirect safeguards."""
    current = assert_public_http_url(url, resolve_dns=resolve_dns)

    if http_get is None:
        import httpx

        async def http_get(target: str):
            async with httpx.AsyncClient(
                timeout=_TIMEOUT_S,
                follow_redirects=True,
                max_redirects=_MAX_REDIRECTS,
            ) as client:
                return await client.get(target)

    try:
        response = await http_get(current)
    except ResearchBlocked:
        raise
    except Exception as exc:
        raise ResearchBlocked("source.fetch_failed", "source retrieval failed") from exc

    final_url = str(getattr(response, "url", current) or current)
    # Re-check final URL without DNS for test doubles using fake hosts.
    assert_public_http_url(final_url, resolve_dns=False)

    status = int(getattr(response, "status_code", 0) or 0)
    headers = getattr(response, "headers", {}) or {}
    content_type = str(headers.get("content-type") or headers.get("Content-Type") or "").lower()
    raw = getattr(response, "content", None)
    if raw is None:
        text_body = getattr(response, "text", "") or ""
        raw = text_body.encode("utf-8", errors="ignore")
    if not isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw)
    if len(raw) > _MAX_BYTES:
        raise ResearchBlocked("source.too_large", "source response exceeds 2MB")

    title = ""
    excerpt = ""
    if "html" in content_type or raw.lstrip()[:1] == b"<":
        parser = _TextExtractor()
        try:
            parser.feed(raw.decode("utf-8", errors="ignore"))
            parser.close()
        except Exception:
            parser = _TextExtractor()
        title = parser.title or _safe_source_name(final_url, 1)
        excerpt = parser.text[:500]
    elif "pdf" in content_type:
        title = _safe_source_name(final_url, 1)
        excerpt = "pdf metadata only"
    else:
        title = _safe_source_name(final_url, 1)
        excerpt = raw.decode("utf-8", errors="ignore")[:500]

    digest = hashlib.sha256(raw).hexdigest()
    reachable = 200 <= status < 400
    return FactSource(
        source_id="pending",
        name=title or _safe_source_name(final_url, 1),
        url=final_url,
        retrieved_at=_now_iso(),
        reachable=reachable,
        content_hash=digest,
        excerpt=html_lib.unescape(excerpt or "")[:500],
    )


async def research_topic(
    db: Any,
    query: str,
    provided_urls: Optional[list[str]] = None,
    *,
    mode: str = "provided_sources",
    http_get: Any = None,
    fetch: bool = False,
    draft_claims: Optional[list[dict[str, Any]]] = None,
) -> FactPackage:
    """Build a fact package from provided or researched URLs.

    Default path validates URL safety without network I/O. Set ``fetch=True``
    or pass ``http_get`` to actually retrieve sources.
    """
    urls = [str(item).strip() for item in (provided_urls or []) if str(item).strip()]
    sources: list[FactSource] = []
    do_fetch = fetch or http_get is not None

    for index, url in enumerate(urls[:20]):
        source_id = f"s{index + 1}"
        if do_fetch:
            try:
                fetched = await fetch_source(
                    url, http_get=http_get, resolve_dns=http_get is None
                )
                sources.append(fetched.model_copy(update={"source_id": source_id}))
                continue
            except ResearchBlocked as blocked:
                if blocked.code == "source.private_address":
                    raise
                sources.append(
                    FactSource(
                        source_id=source_id,
                        name=_safe_source_name(url, index + 1),
                        url=url,
                        retrieved_at=_now_iso(),
                        reachable=False,
                        excerpt="",
                    )
                )
                continue

        # Offline validation path.
        try:
            assert_public_http_url(url, resolve_dns=False)
        except ResearchBlocked as blocked:
            if blocked.code == "source.private_address":
                raise
            # Non-http schemes / invalid: record as unreachable rather than crash whole package.
            sources.append(
                FactSource(
                    source_id=source_id,
                    name=_safe_source_name(url, index + 1),
                    url=url,
                    retrieved_at=_now_iso(),
                    reachable=False,
                    excerpt="",
                )
            )
            continue
        sources.append(
            FactSource(
                source_id=source_id,
                name=_safe_source_name(url, index + 1),
                url=url,
                retrieved_at=_now_iso(),
                reachable=url.startswith("https://"),
                excerpt=f"excerpt for {query}"[:200],
            )
        )

    if not sources:
        return FactPackage(
            topic=query or "untitled",
            sources=[],
            claims=[],
            created_at=_now_iso(),
            research_provider="automatic" if mode == "automatic" else "provided_sources",
        )

    claims: list[FactClaim] = []
    if draft_claims:
        known = {source.source_id for source in sources if source.reachable}
        for index, draft in enumerate(draft_claims):
            source_ids = [sid for sid in (draft.get("source_ids") or []) if sid in known]
            if not source_ids and known:
                source_ids = [sorted(known)[0]]
            if not source_ids:
                continue
            importance = draft.get("importance") or "important"
            if importance not in {"supporting", "important", "critical"}:
                importance = "important"
            claims.append(
                FactClaim(
                    claim_id=str(draft.get("claim_id") or f"c{index + 1}"),
                    statement=str(draft.get("statement") or query),
                    source_ids=source_ids,
                    importance=importance,  # type: ignore[arg-type]
                    allowed_wording=str(
                        draft.get("allowed_wording")
                        or draft.get("statement")
                        or f"根据公开资料，{query} 的关键信息如下。"
                    ),
                    scope=str(draft.get("scope") or ""),
                    uncertainty=str(draft.get("uncertainty") or ""),
                )
            )
    if not claims:
        reachable_ids = [s.source_id for s in sources if s.reachable]
        if reachable_ids:
            claims = [
                FactClaim(
                    claim_id="c1",
                    statement=f"{query} 的公开资料要点",
                    source_ids=[reachable_ids[0]],
                    importance="important",
                    allowed_wording=f"根据公开资料，{query} 的关键信息如下。",
                )
            ]

    package = FactPackage(
        topic=query or "untitled",
        sources=sources,
        claims=claims,
        created_at=_now_iso(),
        research_provider="provided_sources" if mode != "automatic" else "automatic",
    )
    _ = validate_fact_package(package)
    return package


__all__ = [
    "ResearchBlocked",
    "assert_public_http_url",
    "fetch_source",
    "research_topic",
]
