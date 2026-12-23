"""Read local DeepSeek Harness session token usage.

The Harness stores per-step usage on ``assistant/message`` events inside the
compressed rollout files.  Titles and a compact summary live in its session
projection cache.  Missing rollouts fall back to that summary (placed at the
session's last prompt time), so the totals stay aligned with the Harness.
"""
from __future__ import annotations

import bisect
import json
import os
import re
import shutil
import subprocess
from collections import defaultdict
from pathlib import Path

ZSTD_CANDIDATES = ("/opt/homebrew/bin/zstd", "/usr/local/bin/zstd", "/usr/bin/zstd")
LOG_NAME = re.compile(r"^session(?:\.v(\d+))?\.jsonl(?:\.zstd)?$")


def _find_zstd():
    found = shutil.which("zstd")
    if found:
        return found
    for candidate in ZSTD_CANDIDATES:
        if os.access(candidate, os.X_OK):
            return candidate
    return None


def _normalize_id(value):
    text = str(value or "")
    return text[8:] if text.startswith("session-") else text


def _clean_title(value, limit=160):
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def _signature(stat):
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)


class DeepSeekIndex:
    """Read-only, in-memory index of local DeepSeek Harness usage."""

    def __init__(self, root=None, zstd="default"):
        self.root = Path(root) if root else Path.home() / ".dsh"
        self.sessions_dir = self.root / "sessions"
        self.cache_dir = self.root / "storages/session_projcache/sessions"
        self.zstd = _find_zstd() if zstd == "default" else zstd
        self.log_entries = {}
        self.failed_logs = {}
        self.sessions = {}
        self.meta_cache = {}
        self.meta = {}
        self.issues = []

    def _selected_log_files(self):
        groups = defaultdict(list)
        if not self.sessions_dir.is_dir():
            return []
        for path in self.sessions_dir.rglob("*"):
            if not path.is_file():
                continue
            match = LOG_NAME.fullmatch(path.name)
            if not match:
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            version = int(match.group(1) or 0)
            # Prefer the newest log version in a session directory.  Older
            # versions are migration leftovers and must not be read twice.
            groups[path.parent].append((version, path.name.endswith(".zstd"), stat.st_mtime_ns, path))
        selected = []
        for entries in groups.values():
            selected.append(max(entries, key=lambda item: (item[0], item[1], item[2]))[3])
        selected.sort()
        return selected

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

    def _parse_log(self, path):
        lines = self._iter_lines(path)
        first = next(lines, None)
        session_id = None
        version = 0
        created = None
        if first:
            try:
                header = json.loads(first)
            except (TypeError, ValueError, UnicodeDecodeError):
                header = None
            if isinstance(header, dict) and header.get("type") == "session":
                session_id = header.get("id")
                version = int(header.get("version") or 0)
                created = header.get("createdAt")

        rows = []
        title = None
        model = None
        provider = None
        for raw in lines:
            if (
                b"assistant/message" not in raw
                and b"model/selection" not in raw
                and b"request/header" not in raw
                and b"request/context" not in raw
                and b"session/title" not in raw
            ):
                continue
            try:
                record = json.loads(raw)
            except (TypeError, ValueError, UnicodeDecodeError):
                continue
            kind = record.get("type")
            payload = record.get("data")
            if not isinstance(payload, dict):
                continue
            if kind == "request/header":
                header = payload.get("header")
                config = header.get("config") if isinstance(header, dict) else None
                if isinstance(config, dict):
                    if isinstance(config.get("provider"), str):
                        provider = config["provider"]
                    if isinstance(config.get("model"), str) and config["model"]:
                        model = config["model"]
            elif kind in ("request/context", "model/selection"):
                if isinstance(payload.get("provider"), str):
                    provider = payload["provider"]
                if isinstance(payload.get("model"), str) and payload["model"]:
                    model = payload["model"]
            elif kind == "session/title":
                value = payload.get("title")
                if isinstance(value, str) and value.strip():
                    title = value.strip()
            elif kind == "assistant/message":
                usage = payload.get("usage")
                if not isinstance(usage, dict):
                    continue
                try:
                    uncached = int(usage.get("inputTokens") or 0)
                    output = int(usage.get("outputTokens") or 0)
                    cache_read = int(usage.get("cacheReadTokens") or 0)
                    cache_write = int(usage.get("cacheWriteTokens") or 0)
                    reasoning = int(usage.get("reasoningTokens") or 0)
                    total = int(usage.get("totalTokens") or 0)
                except (TypeError, ValueError):
                    continue
                if total <= 0:
                    total = uncached + output + cache_read + cache_write
                if total > 0 and uncached + output + cache_read + cache_write != total:
                    uncached = max(0, total - output - cache_read - cache_write)
                if uncached + output + cache_read + cache_write <= 0:
                    continue
                timestamp = record.get("time")
                if not isinstance(timestamp, (int, float)):
                    continue
                rows.append([
                    float(timestamp) / 1000.0,
                    model,
                    uncached,
                    output,
                    cache_read,
                    cache_write,
                    reasoning,
                ])
        if not session_id:
            session_id = path.parent.name
        rows.sort(key=lambda row: row[0])
        return {
            "session_id": _normalize_id(session_id),
            "version": version,
            "created": created,
            "title": _clean_title(title) if title else None,
            "provider": provider,
            "rows": rows,
        }

    def _parse_meta(self, path, payload):
        record = payload.get("record") if isinstance(payload, dict) else None
        if not isinstance(record, dict):
            raise ValueError("缺少 record")
        rows = record.get("rows")
        if not isinstance(rows, dict):
            raise ValueError("缺少 rows")

        def value(name):
            item = rows.get(name)
            return item.get("val") if isinstance(item, dict) else None

        title = value("title")
        token_usage = value("tokenUsage")
        totals = token_usage.get("totals") if isinstance(token_usage, dict) else None
        model_selection = value("modelSelection")
        last_used = model_selection.get("lastUsed") if isinstance(model_selection, dict) else None
        metadata = value("sessionListMetadata")
        identity = record.get("identity")
        return {
            "session_id": _normalize_id(path.stem),
            "title": title if isinstance(title, str) and title.strip() else None,
            "model": last_used.get("model") if isinstance(last_used, dict) else None,
            "provider": last_used.get("provider") if isinstance(last_used, dict) else None,
            "tokens": totals if isinstance(totals, dict) else {},
            "created_at": identity.get("createdAt") if isinstance(identity, dict) else None,
            "last_prompt_at": metadata.get("lastPromptAt") if isinstance(metadata, dict) else None,
        }

    def _load_meta(self):
        current = {}
        new_cache = {}
        files = list(self.cache_dir.glob("*.json")) if self.cache_dir.is_dir() else []
        for path in files:
            try:
                stat = path.stat()
                sig = _signature(stat)
            except OSError:
                continue
            cache_key = str(path)
            cached = self.meta_cache.get(cache_key)
            if cached and cached[0] == sig:
                meta = cached[1]
            else:
                try:
                    meta = self._parse_meta(path, json.loads(path.read_text()))
                    meta["file_mtime_ns"] = stat.st_mtime_ns
                except (OSError, ValueError) as error:
                    self.issues.append(f"DeepSeek 会话摘要读取失败：{path.name}（{error}）")
                    if not cached:
                        continue
                    meta = cached[1]
            new_cache[cache_key] = (sig, meta)
            current[meta["session_id"]] = meta
        self.meta_cache = new_cache
        self.meta = current

    def sync(self):
        """Refresh changed rollout files and session summaries."""
        self.issues = []
        selected = self._selected_log_files()
        selected_set = {str(path) for path in selected}
        if not self.zstd and any(path.name.endswith(".zstd") for path in selected):
            self.issues.append("未找到 zstd，DeepSeek 会话按摘要缓存统计")
        for path in selected:
            try:
                sig = _signature(path.stat())
            except OSError as error:
                self.issues.append(f"DeepSeek 会话读取失败：{path.name}（{error}）")
                continue
            existing = self.log_entries.get(str(path))
            if existing and existing["sig"] == sig:
                continue
            if path.name.endswith(".zstd") and not self.zstd:
                continue
            if self.failed_logs.get(str(path)) == sig:
                continue
            try:
                entry = self._parse_log(path)
            except (OSError, RuntimeError, ValueError) as error:
                self.failed_logs[str(path)] = sig
                self.issues.append(f"DeepSeek 会话读取失败：{path.name}（{error}）")
                continue
            entry["sig"] = sig
            self.log_entries[str(path)] = entry
            self.failed_logs.pop(str(path), None)

        for path_key in list(self.log_entries):
            if path_key not in selected_set:
                del self.log_entries[path_key]
                self.failed_logs.pop(path_key, None)

        sessions = {}
        for entry in self.log_entries.values():
            sid = entry["session_id"]
            old = sessions.get(sid)
            if old is None or entry.get("version", 0) > old.get("version", 0):
                sessions[sid] = entry
        self.sessions = sessions
        self._load_meta()

    def snapshot(self, start=None, end=None):
        """Return usage rows, plain thread titles and diagnostics."""
        self.sync()
        session_ids = {sid for sid in set(self.sessions) | set(self.meta) if sid}
        keys = {sid: f"d{index}" for index, sid in enumerate(sorted(session_ids))}
        titles = {}
        rows = []
        used = set()
        for sid in sorted(session_ids):
            key = keys[sid]
            meta = self.meta.get(sid) or {}
            entry = self.sessions.get(sid)
            title = meta.get("title") or (entry.get("title") if entry else None)
            label = _clean_title(title) or f"线程 {sid[:8]}"
            titles[key] = label

            log_rows = entry.get("rows") if entry else None
            if log_rows:
                used.add(sid)
                if start is None:
                    low = 0
                else:
                    low = bisect.bisect_left(log_rows, start, key=lambda row: row[0])
                if end is None:
                    high = len(log_rows)
                else:
                    high = bisect.bisect_left(log_rows, end, key=lambda row: row[0])
                if high < low:
                    high = low
                fallback_model = meta.get("model") or "未识别模型"
                for row in log_rows[low:high]:
                    model = row[1] or fallback_model
                    rows.append([row[0], model, row[2], row[3], row[4], row[5], row[6], key])
                continue

            totals = meta.get("tokens") or {}
            try:
                uncached = int(totals.get("uncachedInputTokens") or 0)
                output = int(totals.get("outputTokens") or 0)
                cache_read = int(totals.get("cacheReadTokens") or 0)
                cache_write = int(totals.get("cacheWriteTokens") or 0)
            except (TypeError, ValueError):
                continue
            if uncached + output + cache_read + cache_write <= 0:
                continue
            used.add(sid)
            stamp = meta.get("last_prompt_at") or meta.get("created_at") or meta.get("file_mtime_ns")
            if not stamp:
                continue
            timestamp = float(stamp) / 1000.0
            if start is not None and timestamp < start:
                continue
            if end is not None and timestamp >= end:
                continue
            rows.append([
                timestamp,
                meta.get("model") or "未识别模型",
                uncached,
                output,
                cache_read,
                cache_write,
                0,
                key,
            ])
        return {
            "rows": rows,
            "titles": titles,
            "threads": len(used),
            "issues": list(self.issues),
        }
