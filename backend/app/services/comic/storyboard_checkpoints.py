"""已通过的长集分段，供同一分集在制片中断后续用。"""

import hashlib
import json
import logging
import os
import tempfile
from pathlib import Path


def _digest(*values) -> str:
    encoded = json.dumps(values, ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


class StoryboardCheckpoints:
    def __init__(self, root: Path, episode_id: int, script: str, model_identity: tuple):
        self.directory = root / str(episode_id) / _digest(script, model_identity)

    def _path(self, index: int, system: str, prompt: str, *, draft=False) -> Path:
        suffix = ".draft.json" if draft else ".json"
        return self.directory / f"{index:03d}-{_digest(system, prompt)}{suffix}"

    def read(self, index: int, system: str, prompt: str):
        return self._load(self._path(index, system, prompt))

    def read_draft(self, index: int, system: str, prompt: str):
        return self._load(self._path(index, system, prompt, draft=True))

    @staticmethod
    def _load(path: Path):
        try:
            group = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        if isinstance(group, list) and group and all(isinstance(shot, dict) for shot in group):
            return group
        return None

    def write(self, index: int, system: str, prompt: str, group: list):
        self._store(self._path(index, system, prompt), group)
        self._path(index, system, prompt, draft=True).unlink(missing_ok=True)

    def write_draft(self, index: int, system: str, prompt: str, group: list):
        self._store(self._path(index, system, prompt, draft=True), group)

    @staticmethod
    def _store(target: Path, group: list):
        target.parent.mkdir(parents=True, exist_ok=True)
        f = tempfile.NamedTemporaryFile(dir=target.parent, mode="w", encoding="utf-8", delete=False)
        pending = Path(f.name)
        try:
            with f:
                json.dump(group, f, ensure_ascii=False)
            os.replace(pending, target)
        finally:
            pending.unlink(missing_ok=True)

    def discard_after_commit(self):
        # 下次显式「重新拆分镜」应产生一份新方案。
        try:
            if self.directory.exists():
                for checkpoint in self.directory.glob("*.json"):
                    checkpoint.unlink(missing_ok=True)
                self.directory.rmdir()
        except OSError:
            logging.getLogger(__name__).warning("分镜已入库，未能清理分段缓存 %s", self.directory)
