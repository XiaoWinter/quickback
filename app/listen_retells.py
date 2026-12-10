"""Shadow-recording storage for listening-task packs."""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path

from app.storage import EXT_BY_MIME, NotFound, StorageError, normalize_mime, now_iso

_QUESTION = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_FILE = re.compile(r"^p\d{2}-\d{2}\.[A-Za-z0-9]{1,5}$")


class ListenRetellStore:
    def __init__(self, root: Path):
        self.root = root
        self._lock = threading.Lock()

    def list_for(self, question_id: str) -> dict[str, dict]:
        qid = str(question_id or "").strip()
        if not _QUESTION.match(qid):
            return {}
        with self._lock:
            data = self._read(qid)
            folder = self._folder(qid)
            found: dict[str, dict] = {}
            for key, item in (data.get("items") or {}).items():
                if not isinstance(item, dict):
                    continue
                name = str(item.get("file") or "")
                path = folder / name
                if not _FILE.match(name) or not path.is_file() or path.stat().st_size <= 0:
                    continue
                found[str(key)] = {
                    "has_retell": True,
                    "duration_ms": int(item.get("duration_ms") or 0) or None,
                    "mime": str(item.get("mime") or "application/octet-stream"),
                    "file": name,
                    "updated_at": str(item.get("updated_at") or ""),
                }
            return found

    def cuts_for(self, question_id: str) -> dict[str, dict]:
        qid = str(question_id or "").strip()
        if not _QUESTION.match(qid):
            return {}
        with self._lock:
            data = self._read(qid)
            found: dict[str, dict] = {}
            for key, item in (data.get("cuts") or {}).items():
                if not isinstance(item, dict):
                    continue
                start_ms = self._as_cut_ms(item.get("start_ms"))
                end_ms = self._as_cut_ms(item.get("end_ms"))
                if start_ms is None and end_ms is None:
                    continue
                entry: dict = {}
                if start_ms is not None:
                    entry["start_ms"] = start_ms
                if end_ms is not None:
                    entry["end_ms"] = end_ms
                found[str(key)] = entry
            return found

    def set_cut(
        self,
        question_id: str,
        passage_index: int,
        pack_index: int,
        *,
        start_ms: int | None = None,
        end_ms: int | None = None,
        clear: bool = False,
        has_start: bool = False,
        has_end: bool = False,
    ) -> dict:
        qid, pi, qi = self._ids(question_id, passage_index, pack_index)
        key = self._key(pi, qi)
        with self._lock:
            meta = self._read(qid)
            cuts = meta.setdefault("cuts", {})
            if not isinstance(cuts, dict):
                cuts = {}
                meta["cuts"] = cuts
            if clear:
                cuts.pop(key, None)
                self._write(qid, meta)
                return {
                    "question_id": qid,
                    "passage_index": pi,
                    "pack_index": qi,
                    "start_ms": None,
                    "end_ms": None,
                }
            old = cuts.get(key) if isinstance(cuts.get(key), dict) else {}
            next_start = self._as_cut_ms(old.get("start_ms"))
            next_end = self._as_cut_ms(old.get("end_ms"))
            if has_start:
                next_start = self._as_cut_ms(start_ms)
                if start_ms is not None and next_start is None:
                    raise StorageError("起始时间无效。")
            if has_end:
                next_end = self._as_cut_ms(end_ms)
                if end_ms is not None and next_end is None:
                    raise StorageError("结束时间无效。")
            if next_start is not None and next_end is not None and next_end < next_start:
                raise StorageError("结束时间不能早于起始时间。")
            if next_start is None and next_end is None:
                cuts.pop(key, None)
            else:
                entry: dict = {"updated_at": now_iso()}
                if next_start is not None:
                    entry["start_ms"] = next_start
                if next_end is not None:
                    entry["end_ms"] = next_end
                cuts[key] = entry
            self._write(qid, meta)
            return {
                "question_id": qid,
                "passage_index": pi,
                "pack_index": qi,
                "start_ms": next_start,
                "end_ms": next_end,
            }

    @staticmethod
    def _as_cut_ms(value) -> int | None:
        if value is None or isinstance(value, bool):
            return None
        try:
            ms = int(value)
        except (TypeError, ValueError):
            return None
        if ms < 0 or ms > 3_600_000:
            return None
        return ms

    def save(
        self,
        question_id: str,
        passage_index: int,
        pack_index: int,
        data: bytes,
        mime: str,
        duration_ms: int | None = None,
    ) -> dict:
        qid, pi, qi = self._ids(question_id, passage_index, pack_index)
        key = self._key(pi, qi)
        mime = normalize_mime(mime)
        ext = EXT_BY_MIME.get(mime)
        if not ext:
            raise StorageError("这种录音格式还不支持。")
        name = f"p{pi:02d}-{qi:02d}{ext}"
        with self._lock:
            folder = self._folder(qid)
            folder.mkdir(parents=True, exist_ok=True)
            meta = self._read(qid)
            items = meta.setdefault("items", {})
            old = items.get(key) if isinstance(items.get(key), dict) else {}
            old_name = str((old or {}).get("file") or "")
            path = folder / name
            path.write_bytes(data)
            if old_name and old_name != name and _FILE.match(old_name):
                stale = folder / old_name
                if stale.is_file():
                    stale.unlink()
            ms = int(duration_ms) if duration_ms and int(duration_ms) > 0 else None
            items[key] = {
                "file": name,
                "mime": mime,
                "duration_ms": ms,
                "updated_at": now_iso(),
            }
            self._write(qid, meta)
            return {
                "question_id": qid,
                "passage_index": pi,
                "pack_index": qi,
                "has_retell": True,
                "duration_ms": ms,
                "mime": mime,
                "file": name,
            }

    def drop(self, question_id: str, passage_index: int, pack_index: int) -> dict:
        qid, pi, qi = self._ids(question_id, passage_index, pack_index)
        key = self._key(pi, qi)
        with self._lock:
            meta = self._read(qid)
            items = meta.get("items") if isinstance(meta.get("items"), dict) else {}
            item = items.get(key) if isinstance(items.get(key), dict) else None
            if not item:
                raise NotFound("还没有这段跟读。")
            name = str(item.get("file") or "")
            folder = self._folder(qid)
            if name and _FILE.match(name):
                path = folder / name
                if path.is_file():
                    path.unlink()
            items.pop(key, None)
            meta["items"] = items
            self._write(qid, meta)
            return {
                "question_id": qid,
                "passage_index": pi,
                "pack_index": qi,
                "has_retell": False,
            }

    def path(self, question_id: str, passage_index: int, pack_index: int) -> tuple[Path, str]:
        qid, pi, qi = self._ids(question_id, passage_index, pack_index)
        key = self._key(pi, qi)
        with self._lock:
            meta = self._read(qid)
            items = meta.get("items") if isinstance(meta.get("items"), dict) else {}
            item = items.get(key) if isinstance(items.get(key), dict) else None
            if not item:
                raise NotFound("还没有这段跟读。")
            name = str(item.get("file") or "")
            path = self._folder(qid) / name
            if not _FILE.match(name) or not path.is_file() or path.stat().st_size <= 0:
                raise NotFound("还没有这段跟读。")
            return path, str(item.get("mime") or "application/octet-stream")

    def _ids(self, question_id: str, passage_index: int, pack_index: int) -> tuple[str, int, int]:
        qid = str(question_id or "").strip()
        if not _QUESTION.match(qid):
            raise StorageError("没有这道题。")
        if isinstance(passage_index, bool) or not isinstance(passage_index, int) or passage_index < 0 or passage_index > 99:
            raise StorageError("没有这段材料。")
        if isinstance(pack_index, bool) or not isinstance(pack_index, int) or pack_index < 0 or pack_index > 99:
            raise StorageError("没有这一段。")
        return qid, passage_index, pack_index

    @staticmethod
    def _key(passage_index: int, pack_index: int) -> str:
        return f"{passage_index}:{pack_index}"

    def _folder(self, question_id: str) -> Path:
        return self.root / question_id

    def _meta_path(self, question_id: str) -> Path:
        return self._folder(question_id) / "retells.json"

    def _read(self, question_id: str) -> dict:
        path = self._meta_path(question_id)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"items": {}, "cuts": {}}
        if not isinstance(raw, dict):
            return {"items": {}, "cuts": {}}
        items = raw.get("items")
        cuts = raw.get("cuts")
        return {
            "items": items if isinstance(items, dict) else {},
            "cuts": cuts if isinstance(cuts, dict) else {},
        }

    def _write(self, question_id: str, data: dict) -> None:
        folder = self._folder(question_id)
        folder.mkdir(parents=True, exist_ok=True)
        path = self._meta_path(question_id)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
