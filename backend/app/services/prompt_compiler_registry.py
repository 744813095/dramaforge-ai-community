"""Registries backing the single prompt_compiler facade (P0-C Batch 4).

Two independent concerns live here:

1. Call-site registry
   Every module that reaches an image/video provider (``generate_image`` /
   ``generate_video`` / ``send_image_request`` / ``send_video_request``) must
   have its call sites declared. ``verify_all_registered()`` AST-scans source
   files and returns any provider call that was not declared, so a newly added
   scattered path fails the compiler-enforcement test until it is registered.

2. Compiled-mark registry
   ``compile_shot_prompt`` records ``(prompt_hash -> compiler_version)``. Any
   later rewrite path must present a known hash (``assert_compiled``) or the
   runtime raises ``PROMPT_NOT_COMPILED``. Bumping the compiler version marks
   every previously recorded hash stale without mutating history.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Iterable

PROVIDER_CALL_METHODS = frozenset(
    {"generate_image", "generate_video", "send_image_request", "send_video_request"}
)

# Allowed call-site kinds. ``shot`` sites must route their prompts through the
# facade; ``portrait`` / ``playground`` / ``cover`` are non-shot exceptions that
# the compiler-enforcement policy explicitly permits (character sheet portraits,
# the prompt playground and the publish-pack cover image).
CALL_SITE_KINDS = frozenset({"shot", "portrait", "playground", "cover"})


def _backend_root() -> Path:
    # .../backend/app/services/prompt_compiler_registry.py -> .../backend
    return Path(__file__).resolve().parents[2]


def _relpath(file: str | Path) -> str:
    """Normalise an absolute path to a stable ``app/...`` relative key."""
    text = str(file).replace("\\", "/")
    marker = "/app/"
    idx = text.rfind(marker)
    if idx >= 0:
        return text[idx + 1 :]
    if text.startswith("app/"):
        return text
    return Path(text).name


# The canonical inventory of every provider call site in the shot/media
# pipeline. Line numbers are advisory; coarse verification matches on
# (relpath, method). Keeping the seed here makes verification deterministic and
# independent of module import order.
_SEED_CALL_SITES: tuple[tuple[str, int, str, str], ...] = (
    ("app/api/video.py", 361, "generate_video", "shot"),
    ("app/api/video.py", 371, "generate_video", "shot"),
    ("app/api/video.py", 396, "generate_image", "shot"),
    ("app/api/video.py", 1251, "generate_video", "shot"),
    ("app/api/video.py", 1321, "generate_video", "shot"),
    ("app/api/comic.py", 342, "generate_image", "shot"),
    ("app/api/autopilot.py", 1931, "generate_image", "cover"),
    ("app/services/comic/pipeline.py", 301, "generate_image", "shot"),
    ("app/services/shot_first_frame.py", 1, "generate_image", "shot"),
    ("app/services/comic/hybrid.py", 227, "generate_video", "shot"),
    ("app/services/comic/face_lock.py", 127, "generate_image", "shot"),
    ("app/services/comic/face_lock.py", 131, "generate_image", "shot"),
    ("app/api/characters.py", 866, "generate_image", "portrait"),
    ("app/api/characters.py", 871, "generate_image", "portrait"),
    ("app/api/playground.py", 218, "generate_image", "playground"),
    ("app/api/playground.py", 243, "generate_video", "playground"),
)

_CALL_SITES: dict[str, dict] = {}
_COMPILED_MARKS: dict[str, str] = {}
_seeded = False


def _site_key(relpath: str, method: str) -> str:
    return f"{relpath}::{method}"


def _ensure_seeded() -> None:
    global _seeded
    if _seeded:
        return
    _seeded = True
    for relpath, line, method, kind in _SEED_CALL_SITES:
        _CALL_SITES.setdefault(
            _site_key(relpath, method),
            {
                "name": f"{relpath}:{line}",
                "file": relpath,
                "line": line,
                "method": method,
                "kind": kind,
            },
        )


def register_call_site(
    name: str,
    file: str,
    line: int,
    *,
    method: str | None = None,
    kind: str = "shot",
) -> None:
    """Declare a provider call site.

    ``method`` may be omitted when ``name`` already ends with the provider
    method (e.g. ``"autopilot.cover.generate_image"``).
    """
    _ensure_seeded()
    if method is None:
        tail = name.rsplit(".", 1)[-1]
        method = tail if tail in PROVIDER_CALL_METHODS else ""
    if method and method not in PROVIDER_CALL_METHODS:
        raise ValueError(f"unknown provider method: {method}")
    if kind not in CALL_SITE_KINDS:
        raise ValueError(f"unknown call-site kind: {kind}")
    relpath = _relpath(file)
    _CALL_SITES[_site_key(relpath, method)] = {
        "name": name,
        "file": relpath,
        "line": int(line),
        "method": method,
        "kind": kind,
    }


def _ensure_seeded() -> None:
    if _CALL_SITES:
        return
    for relpath, line, method, kind in _SEED_CALL_SITES:
        _CALL_SITES[_site_key(relpath, method)] = {
            "name": f"{relpath}:{line}",
            "file": relpath,
            "line": line,
            "method": method,
            "kind": kind,
        }


def registered_call_sites() -> dict[str, dict]:
    _ensure_seeded()
    return dict(_CALL_SITES)


def is_registered(relpath: str, method: str) -> bool:
    _ensure_seeded()
    return _site_key(_relpath(relpath), method) in _CALL_SITES


def scan_provider_calls(file: str | Path) -> list[dict]:
    """AST-scan a source file for provider invocations."""
    path = Path(file)
    if not path.is_absolute():
        path = _backend_root() / path
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    found: list[dict] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            method = node.func.attr
            if method in PROVIDER_CALL_METHODS:
                found.append(
                    {
                        "file": _relpath(path),
                        "line": node.lineno,
                        "method": method,
                    }
                )
    return found


def verify_all_registered(files: Iterable[str | Path]) -> list[dict]:
    """Return provider calls found in ``files`` that are not registered.

    A non-empty result means a scattered prompt/provider path exists that has
    not been declared to the compiler facade; the enforcement test fails on it.
    """
    _ensure_seeded()
    unregistered: list[dict] = []
    for file in files:
        for call in scan_provider_calls(file):
            if not is_registered(call["file"], call["method"]):
                unregistered.append(call)
    return unregistered


# --------------------------------------------------------------------------- #
# Compiled-mark registry (runtime marker + hash defense)
# --------------------------------------------------------------------------- #
def mark_compiled(prompt_hash: str, version: str) -> None:
    _COMPILED_MARKS[prompt_hash] = version


def is_compiled(prompt_hash: str) -> bool:
    return prompt_hash in _COMPILED_MARKS


def mark_version_for(prompt_hash: str) -> str | None:
    return _COMPILED_MARKS.get(prompt_hash)


def is_stale(prompt_hash: str, current_version: str) -> bool:
    """A recorded hash is stale when it was compiled under an older version."""
    recorded = _COMPILED_MARKS.get(prompt_hash)
    return recorded is not None and recorded != current_version


def clear_marks() -> None:
    _COMPILED_MARKS.clear()
