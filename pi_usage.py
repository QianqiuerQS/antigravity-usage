"""Read local Pi coding-agent session token usage.

Pi stores each assistant response as a JSONL message with an ``usage`` object
containing input/output/cache counters.  Session names come from
``session_info`` events; sessions without an explicit name use the first user
message as their title.
"""
from __future__ import annotations

import bisect
import json
import os
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

ZSTD_CANDIDATES = ("/opt/homebrew/bin/zstd", "/usr/local/bin/zstd", "/usr/bin/zstd")


def _find_zstd():
    found = shutil.which("zstd")
    if found:
        return found
    for candidate in ZSTD_CANDIDATES:
        if os.access(candidate, os.X_OK):
            return candidate
    return None


def _clean_title(value, limit=160):
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def _parse_timestamp(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def _content_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                for key in ("text", "content"):
                    value = item.get(key)
                    if isinstance(value, str):
                        parts.append(value)
                        break
        return "\n".join(parts)
    return ""


def _signature(stat):
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)


class PiIndex:
    """Read-only, in-memory index of local Pi coding-agent usage."""

    def __init__(self, root=None, zstd="default"):
        self.root = Path(root) if root else Path.home() / ".pi/agent"
        self.sessions_dir = self.root / "sessions"
        self.zstd = _find_zstd() if zstd == "default" else zstd
        self.entries = {}
        self.sessions = {}
        self.issues = []

    def _discover_files(self):
        if not self.sessions_dir.is_dir():
            return []
        files = []
        for path in self.sessions_dir.rglob("*"):
            if not path.is_file():
                continue
            if path.name.endswith(".jsonl") or path.name.endswith(".jsonl.zstd"):
                files.append(path)
        files.sort()
        return files

    def _iter_lines(self, path):
        if path.name.endswith(".zstd"):
            if not self.zstd:
                raise RuntimeError("未找到 zstd")
            process = subprocess.Popen(
                [self.zstd, "-dc", "--quiet", str(path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            try:
                for line in process.stdout:
                    yield line
                status = process.wait()
                if status != 0:
                    raise RuntimeError(f"zstd 退出码 {status}")
            finally:
                if process.stdout is not None:
                    process.stdout.close()
                if process.poll() is None:
                    process.terminate()
                    process.wait()
        else:
            with path.open("rb") as handle:
                for line in handle:
                    yield line

    def _parse_file(self, path):
        session_id = None
        created = None
        cwd = None
        title = None
        first_prompt = None
        model = None
        provider = None
        rows = []
        for raw in self._iter_lines(path):
            try:
                record = json.loads(raw)
            except (TypeError, ValueError, UnicodeDecodeError):
                continue
            kind = record.get("type")
            if kind == "session":
                session_id = record.get("id") or session_id
                created = record.get("timestamp") or created
                cwd = record.get("cwd") or cwd
                continue
            if kind == "session_info":
                name = record.get("name") or record.get("title")
                if isinstance(name, str) and name.strip():
                    title = name.strip()
                continue
            if kind == "model_change":
                candidate = record.get("modelId") or record.get("model")
                if isinstance(candidate, str) and candidate:
                    model = candidate
                candidate = record.get("provider")
                if isinstance(candidate, str) and candidate:
                    provider = candidate
                continue
            if kind != "message":
                continue
            message = record.get("message")
            if not isinstance(message, dict):
                continue
            role = message.get("role")
            if role == "user":
                if first_prompt is None:
                    first_prompt = _content_text(message.get("content")) or None
                continue
            if role != "assistant":
                continue
            candidate = message.get("model")
            if isinstance(candidate, str) and candidate:
                model = candidate
            usage = message.get("usage")
            if not isinstance(usage, dict):
                continue
            try:
                uncached = int(usage.get("input") or 0)
                output = int(usage.get("output") or 0)
                cache_read = int(usage.get("cacheRead") or 0)
                cache_write = int(usage.get("cacheWrite") or 0)
                reasoning = int(usage.get("reasoning") or 0)
                total = int(usage.get("totalTokens") or 0)
            except (TypeError, ValueError):
                continue
            if total <= 0:
                total = uncached + output + cache_read + cache_write
            if total > 0 and uncached + output + cache_read + cache_write != total:
                uncached = max(0, total - output - cache_read - cache_write)
            if uncached + output + cache_read + cache_write <= 0:
                continue
            timestamp = _parse_timestamp(record.get("timestamp"))
            if timestamp is None:
                continue
            rows.append([timestamp, model, uncached, output, cache_read, cache_write, reasoning])
        if not session_id:
            stem = path.name
            for suffix in (".jsonl.zstd", ".jsonl"):
                if stem.endswith(suffix):
                    stem = stem[: -len(suffix)]
                    break
            session_id = stem.split("_")[-1]
        rows.sort(key=lambda row: row[0])
        fallback = _clean_title(first_prompt) if first_prompt else None
        return {
            "session_id": str(session_id),
            "created": created,
            "cwd": cwd,
            "provider": provider,
            "title": _clean_title(title) if title else fallback,
            "rows": rows,
        }

    def sync(self):
        self.issues = []
        selected = {str(path): path for path in self._discover_files()}
        for path_key, path in selected.items():
            try:
                sig = _signature(path.stat())
            except OSError as error:
                self.issues.append(f"Pi 会话读取失败：{path.name}（{error}）")
                continue
            existing = self.entries.get(path_key)
            if existing and existing["sig"] == sig:
                continue
            try:
                entry = self._parse_file(path)
            except (OSError, RuntimeError, ValueError) as error:
                self.issues.append(f"Pi 会话读取失败：{path.name}（{error}）")
                continue
            entry["sig"] = sig
            entry["mtime_ns"] = sig[3]
            self.entries[path_key] = entry
        for path_key in list(self.entries):
            if path_key not in selected:
                del self.entries[path_key]
        sessions = {}
        for entry in self.entries.values():
            sid = entry["session_id"]
            old = sessions.get(sid)
            if old is None or entry.get("mtime_ns", 0) > old.get("mtime_ns", 0):
                sessions[sid] = entry
        self.sessions = sessions

    def snapshot(self, start=None, end=None):
        self.sync()
        session_ids = sorted(self.sessions)
        keys = {sid: f"p{index}" for index, sid in enumerate(session_ids)}
        titles = {}
        rows = []
        for sid in session_ids:
            entry = self.sessions[sid]
            key = keys[sid]
            titles[key] = entry.get("title") or f"线程 {sid[:8]}"
            all_rows = entry["rows"]
            if start is None:
                low = 0
            else:
                low = bisect.bisect_left(all_rows, start, key=lambda row: row[0])
            if end is None:
                high = len(all_rows)
            else:
                high = bisect.bisect_left(all_rows, end, key=lambda row: row[0])
            if high < low:
                high = low
            for row in all_rows[low:high]:
                rows.append([
                    row[0],
                    row[1] or "未识别模型",
                    row[2],
                    row[3],
                    row[4],
                    row[5],
                    row[6],
                    key,
                ])
        return {
            "rows": rows,
            "titles": titles,
            "threads": len(session_ids),
            "issues": list(self.issues),
        }
