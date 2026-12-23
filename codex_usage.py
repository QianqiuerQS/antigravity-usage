"""Read local Codex rollout metadata and expose token-usage rows.

Only token counts, timestamps and model names are read from the rollout JSONL
files.  Per-response usage comes from ``last_token_usage``; the cumulative
``total_token_usage`` is only used to skip repeated token_count events.  Forked
Codex threads can start with the parent's cumulative counter already populated,
so differencing cumulative counters would count inherited history as new usage.
"""
from __future__ import annotations

import base64
import bisect
import json
import os
import shutil
import sqlite3
import subprocess
import time
from collections import defaultdict
from contextlib import closing
from datetime import datetime
from pathlib import Path

CACHE_VERSION = 2
CACHE_DIR = Path.home() / "Library/Caches/antigravity-usage/codex-v2"
ZSTD_CANDIDATES = ("/opt/homebrew/bin/zstd", "/usr/local/bin/zstd", "/usr/bin/zstd")
TOKEN_KEYS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
)


def _find_zstd():
    found = shutil.which("zstd")
    if found:
        return found
    for candidate in ZSTD_CANDIDATES:
        if os.access(candidate, os.X_OK):
            return candidate
    return None


def _signature(path):
    stat = path.stat()
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)


def _parse_timestamp(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def _usage_vector(usage):
    if not isinstance(usage, dict):
        return None
    try:
        vector = tuple(int(usage.get(key) or 0) for key in TOKEN_KEYS)
    except (TypeError, ValueError):
        return None
    if vector[5] <= 0:
        vector = vector[:5] + (vector[0] + vector[3],)
    if vector[5] <= 0:
        return None
    return vector


def _parse_lines(lines, model):
    """Return token_count events and the last turn model."""
    events = []
    for raw in lines:
        if b"token_count" not in raw and b"turn_context" not in raw:
            continue
        try:
            record = json.loads(raw)
        except (TypeError, ValueError, UnicodeDecodeError):
            continue
        kind = record.get("type")
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        if kind == "turn_context":
            candidate = payload.get("model")
            if isinstance(candidate, str) and candidate.strip():
                model = candidate.strip()
            continue
        if kind != "event_msg" or payload.get("type") != "token_count":
            continue
        info = payload.get("info")
        if not isinstance(info, dict):
            continue
        total_usage = info.get("total_token_usage")
        last_usage = info.get("last_token_usage")
        total_vector = _usage_vector(total_usage)
        last_vector = _usage_vector(last_usage)
        if total_vector is None:
            total_vector = last_vector
        if total_vector is None:
            continue
        timestamp = _parse_timestamp(record.get("timestamp"))
        if timestamp is None:
            continue
        events.append((timestamp, total_vector, last_vector, model))
    return events, model


def _rows_from_events(events, previous=None):
    """Turn token_count events into per-response rows and update the cursor."""
    rows = []
    for timestamp, total_vector, last_vector, model in events:
        if previous is not None:
            if total_vector[5] == previous[5]:
                previous = total_vector
                continue
            if total_vector[5] > previous[5]:
                delta = last_vector
                if delta is None:
                    delta = tuple(
                        max(0, now - before)
                        for now, before in zip(total_vector, previous)
                    )
            else:
                delta = last_vector if last_vector is not None else total_vector
        else:
            delta = last_vector if last_vector is not None else total_vector
        total = delta[5]
        if total > 0:
            output = delta[3]
            cache_read = delta[1]
            cache_write = delta[2]
            reasoning = delta[4]
            # Keep the app's row invariant: input + output + cache read + cache
            # write == reported total.  Codex's input_tokens includes cached
            # input, so the remainder is uncached input.
            uncached = max(0, total - output - cache_read - cache_write)
            if uncached + output + cache_read + cache_write > 0:
                rows.append([timestamp, model, uncached, output, cache_read, cache_write, reasoning])
        previous = total_vector
    return rows, previous


def _read_plain_events(path, start_offset, pending, initial_model):
    """Read complete lines appended after *start_offset*.

    The trailing incomplete line is returned as bytes, so the next refresh can
    finish parsing it without losing a half-written JSON line.
    """
    model = initial_model
    events = []
    consumed = 0
    with path.open("rb") as handle:
        handle.seek(start_offset)
        while True:
            chunk = handle.read(1 << 20)
            if not chunk:
                break
            consumed += len(chunk)
            data = pending + chunk
            lines = data.split(b"\n")
            pending = lines.pop()
            if lines:
                parsed, model = _parse_lines(lines, model)
                events.extend(parsed)
    return events, pending, model, consumed


def _read_compressed_events(path, zstd):
    if not zstd:
        raise RuntimeError("未找到 zstd")
    process = subprocess.Popen(
        [zstd, "-dc", "--quiet", str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    pending = b""
    model = None
    events = []
    try:
        while True:
            chunk = process.stdout.read(1 << 20)
            if not chunk:
                break
            data = pending + chunk
            lines = data.split(b"\n")
            pending = lines.pop()
            if lines:
                parsed, model = _parse_lines(lines, model)
                events.extend(parsed)
        if pending:
            parsed, model = _parse_lines([pending], model)
            events.extend(parsed)
        status = process.wait()
        if status != 0:
            raise RuntimeError(f"zstd 退出码 {status}")
    finally:
        if process.stdout is not None:
            process.stdout.close()
        if process.poll() is None:
            process.terminate()
            process.wait()
    return events, model


def _clean_title(value, limit=160):
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def _is_guardian(record):
    """Guardian review threads are Codex safety-check traffic, not user usage."""
    if not record:
        return False
    markers = " ".join(
        str(record.get(key) or "")
        for key in ("source", "thread_source", "originator", "agent_role", "agent_nickname")
    ).lower()
    if "guardian" in markers:
        return True
    name = " ".join(str(record.get("name") or "").split()).lower()
    title = " ".join(str(record.get("title") or "").split()).lower()
    if name == "guardian review" or title == "guardian review":
        return True
    return record.get("model") == "codex-auto-review"


class CodexIndex:
    """Incremental, read-only index of local Codex rollout usage."""

    def __init__(self, root=None, cache_dir=None, zstd="default"):
        self.root = Path(root) if root else Path.home() / ".codex"
        self.sessions = self.root / "sessions"
        self.archived = self.root / "archived_sessions"
        self.state_db = self._find_state_db()
        self.cache_dir = Path(cache_dir) if cache_dir else CACHE_DIR
        self.zstd = _find_zstd() if zstd == "default" else zstd
        self.threads = {}
        self.path_to_tid = {}
        self.issues = []
        self._dirty = set()
        self._removed = set()
        self._last_flush = time.monotonic()
        self._last_meta = {}
        self._cache_error = None
        self._load_cache()
        if not self.threads:
            self._last_flush = 0.0

    def _find_state_db(self):
        candidates = []
        for path in self.root.glob("state_*.sqlite"):
            digits = path.stem.split("_", 1)
            if len(digits) == 2 and digits[1].isdigit() and path.is_file():
                candidates.append((int(digits[1]), path))
        return max(candidates, default=(0, None))[1]

    def _discover_files(self):
        files = []
        for folder in (self.sessions, self.archived):
            if not folder.is_dir():
                continue
            for path in folder.rglob("*"):
                if path.is_file() and (path.name.endswith(".jsonl") or path.name.endswith(".jsonl.zst")):
                    files.append(path)
        files.sort()
        return files

    def _session_id(self, path):
        def inspect(stream):
            for _ in range(3):
                raw = stream.readline()
                if not raw:
                    break
                try:
                    record = json.loads(raw)
                except (TypeError, ValueError, UnicodeDecodeError):
                    continue
                if record.get("type") != "session_meta":
                    continue
                payload = record.get("payload")
                if isinstance(payload, dict) and isinstance(payload.get("id"), str):
                    return payload["id"]
            return None

        if path.name.endswith(".zst"):
            if not self.zstd:
                raise RuntimeError("未找到 zstd")
            process = subprocess.Popen(
                [self.zstd, "-dc", "--quiet", str(path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            try:
                return inspect(process.stdout)
            finally:
                if process.stdout is not None:
                    process.stdout.close()
                if process.poll() is None:
                    process.terminate()
                process.wait()
        with path.open("rb") as handle:
            return inspect(handle)

    def _load_cache(self):
        if not self.cache_dir.is_dir():
            return
        for cache_path in self.cache_dir.glob("*.json"):
            try:
                payload = json.loads(cache_path.read_text())
            except (OSError, ValueError):
                continue
            if payload.get("version") != CACHE_VERSION:
                continue
            tid = payload.get("thread_id")
            rows = payload.get("rows")
            files = payload.get("files")
            mode = payload.get("mode")
            if not isinstance(tid, str) or not isinstance(rows, list) or not isinstance(files, dict):
                continue
            if mode not in ("incremental", "full"):
                continue
            if mode == "incremental" and (len(files) != 1 or not next(iter(files)).endswith(".jsonl")):
                continue
            clean_files = {}
            valid = True
            for file_path, state in files.items():
                if not isinstance(state, dict) or not isinstance(state.get("sig"), list):
                    valid = False
                    break
                item = dict(state)
                item["sig"] = list(item["sig"])
                if "pending" in item:
                    try:
                        item["pending"] = base64.b64decode(item.get("pending") or "")
                    except (ValueError, TypeError):
                        valid = False
                        break
                if item.get("last_total") is not None:
                    if not isinstance(item["last_total"], list):
                        valid = False
                        break
                    item["last_total"] = list(item["last_total"])
                if mode == "incremental" and not isinstance(item.get("offset"), int):
                    valid = False
                    break
                clean_files[file_path] = item
            if not valid or any(len(row) < 7 for row in rows):
                continue
            self.threads[tid] = {"rows": rows, "files": clean_files, "mode": mode}
        for tid, entry in self.threads.items():
            for file_path in entry["files"]:
                self.path_to_tid[file_path] = tid

    def _encode_file_state(self, state):
        item = dict(state)
        pending = item.get("pending")
        if isinstance(pending, (bytes, bytearray)):
            item["pending"] = base64.b64encode(bytes(pending)).decode("ascii")
        if item.get("last_total") is not None:
            item["last_total"] = list(item["last_total"])
        return item

    def _save_thread(self, tid):
        entry = self.threads[tid]
        payload = {
            "version": CACHE_VERSION,
            "thread_id": tid,
            "mode": entry["mode"],
            "files": {path: self._encode_file_state(state) for path, state in entry["files"].items()},
            "rows": entry["rows"],
        }
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        target = self.cache_dir / f"{tid}.json"
        temporary = target.with_name(target.name + f".tmp-{os.getpid()}")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        os.replace(temporary, target)

    def _delete_cache(self, tid):
        try:
            (self.cache_dir / f"{tid}.json").unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass

    def flush(self, force=False):
        if not self._dirty and not self._removed:
            return
        now = time.monotonic()
        if not force and self._last_flush and now - self._last_flush < 15:
            return
        for tid in list(self._removed):
            if tid not in self.threads:
                self._delete_cache(tid)
                self._removed.discard(tid)
        for tid in list(self._dirty):
            if tid not in self.threads:
                self._dirty.discard(tid)
                continue
            try:
                self._save_thread(tid)
            except OSError as error:
                self._cache_error = f"Codex 缓存写入失败：{error}"
                return
            self._dirty.discard(tid)
            self._cache_error = None
        self._last_flush = now

    def _can_append(self, entry, file_path, state, current_sig):
        if entry["mode"] != "incremental" or len(entry["files"]) != 1:
            return False
        if not file_path.endswith(".jsonl"):
            return False
        old_sig = tuple(state["sig"])
        if old_sig[:2] != current_sig[:2]:
            return False
        offset = state.get("offset", 0)
        return current_sig[2] >= offset and current_sig[2] >= old_sig[2]

    def _append_plain(self, tid, path):
        entry = self.threads[tid]
        file_path = str(path)
        state = entry["files"][file_path]
        try:
            events, pending, model, consumed = _read_plain_events(
                path, state["offset"], state.get("pending", b""), state.get("current_model")
            )
            stat = path.stat()
        except (OSError, RuntimeError, ValueError) as error:
            self.issues.append(f"Codex 会话读取失败：{path.name}（{error}）")
            return
        rows, last_total = _rows_from_events(events, state.get("last_total"))
        if rows:
            previous_last = entry["rows"][-1][0] if entry["rows"] else None
            entry["rows"].extend(rows)
            if previous_last is not None and rows[0][0] < previous_last:
                entry["rows"].sort(key=lambda row: row[0])
        offset = state["offset"] + consumed
        state.update(
            sig=[stat.st_dev, stat.st_ino, offset, stat.st_mtime_ns],
            offset=offset,
            pending=pending,
            last_total=list(last_total) if last_total is not None else None,
            current_model=model,
        )
        self._dirty.add(tid)

    def _rebuild(self, tid, paths):
        events = []
        file_states = {}
        if len(paths) == 1 and paths[0].name.endswith(".jsonl"):
            path = paths[0]
            try:
                parsed, pending, model, consumed = _read_plain_events(path, 0, b"", None)
                stat = path.stat()
            except (OSError, RuntimeError, ValueError) as error:
                self.issues.append(f"Codex 会话读取失败：{path.name}（{error}）")
                return
            rows, last_total = _rows_from_events(parsed, None)
            self.threads[tid] = {
                "rows": rows,
                "mode": "incremental",
                "files": {
                    str(path): {
                        "sig": [stat.st_dev, stat.st_ino, consumed, stat.st_mtime_ns],
                        "offset": consumed,
                        "pending": pending,
                        "last_total": list(last_total) if last_total is not None else None,
                        "current_model": model,
                    }
                },
            }
            self._dirty.add(tid)
            return

        for path in paths:
            try:
                if path.name.endswith(".zst"):
                    parsed, _model = _read_compressed_events(path, self.zstd)
                    stat = path.stat()
                    signature = [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]
                else:
                    parsed, _pending, _model, consumed = _read_plain_events(path, 0, b"", None)
                    stat = path.stat()
                    signature = [stat.st_dev, stat.st_ino, consumed, stat.st_mtime_ns]
            except (OSError, RuntimeError, ValueError) as error:
                self.issues.append(f"Codex 会话读取失败：{path.name}（{error}）")
                continue
            events.extend(parsed)
            file_states[str(path)] = {"sig": signature}
        events.sort(key=lambda event: event[0])
        rows, _last = _rows_from_events(events, None)
        self.threads[tid] = {"rows": rows, "mode": "full", "files": file_states}
        self._dirty.add(tid)

    def sync(self):
        """Discover new/changed rollouts and update the in-memory index."""
        self.issues = [self._cache_error] if self._cache_error else []
        files = self._discover_files()
        mapping = {}
        rebuild = set()
        incremental = []
        for path in files:
            file_path = str(path)
            try:
                stat = path.stat()
            except OSError as error:
                self.issues.append(f"Codex 会话读取失败：{path.name}（{error}）")
                continue
            current_sig = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
            old_tid = self.path_to_tid.get(file_path)
            entry = self.threads.get(old_tid) if old_tid else None
            state = entry["files"].get(file_path) if entry else None
            if state is None:
                try:
                    tid = self._session_id(path)
                except (OSError, RuntimeError, ValueError) as error:
                    self.issues.append(f"Codex 会话识别失败：{path.name}（{error}）")
                    continue
                if not tid:
                    self.issues.append(f"Codex 会话缺少 session_meta：{path.name}")
                    continue
                mapping[file_path] = tid
                rebuild.add(tid)
                continue
            if tuple(state["sig"]) == current_sig:
                mapping[file_path] = old_tid
                continue
            if self._can_append(entry, file_path, state, current_sig):
                mapping[file_path] = old_tid
                incremental.append((file_path, old_tid))
                continue
            try:
                tid = self._session_id(path)
            except (OSError, RuntimeError, ValueError) as error:
                self.issues.append(f"Codex 会话识别失败：{path.name}（{error}）")
                continue
            if not tid:
                self.issues.append(f"Codex 会话缺少 session_meta：{path.name}")
                continue
            mapping[file_path] = tid
            rebuild.add(tid)
            if old_tid and old_tid != tid:
                rebuild.add(old_tid)

        files_by_tid = defaultdict(list)
        for file_path, tid in mapping.items():
            files_by_tid[tid].append(file_path)
        for tid in list(self.threads):
            if tid not in files_by_tid:
                del self.threads[tid]
                self._removed.add(tid)
                self._dirty.discard(tid)
            elif set(self.threads[tid]["files"]) != set(files_by_tid[tid]):
                rebuild.add(tid)
        for tid in files_by_tid:
            if tid not in self.threads:
                rebuild.add(tid)

        for tid in sorted(rebuild):
            if tid not in files_by_tid:
                continue
            paths = [Path(file_path) for file_path in sorted(files_by_tid[tid])]
            self._rebuild(tid, paths)
        for file_path, tid in incremental:
            if tid in rebuild or tid not in self.threads:
                continue
            self._append_plain(tid, Path(file_path))

        self.path_to_tid = mapping
        self.flush()

    def _read_meta(self):
        if self.state_db is None or not self.state_db.exists():
            return {}
        try:
            with closing(sqlite3.connect(self.state_db.as_uri() + "?mode=ro", uri=True)) as db:
                columns = {row[1] for row in db.execute("PRAGMA table_info(threads)")}
                if "id" not in columns:
                    return {}
                wanted = [
                    column
                    for column in (
                        "id",
                        "name",
                        "title",
                        "model",
                        "tokens_used",
                        "source",
                        "thread_source",
                        "originator",
                        "agent_role",
                        "agent_nickname",
                    )
                    if column in columns
                ]
                query = "SELECT " + ", ".join(wanted) + " FROM threads"
                meta = {}
                for values in db.execute(query):
                    record = dict(zip(wanted, values))
                    if record.get("id"):
                        meta[record["id"]] = record
            self._last_meta = meta
            return meta
        except (sqlite3.Error, OSError) as error:
            if not self._last_meta:
                self.issues.append(f"Codex 线程信息读取失败：{error}")
            return self._last_meta

    def snapshot(self, start=None, end=None):
        """Return usage rows, thread titles and diagnostics for a time range."""
        self.sync()
        meta = self._read_meta()
        visible = [tid for tid in sorted(self.threads) if not _is_guardian(meta.get(tid, {}))]
        keys = {tid: f"c{index}" for index, tid in enumerate(visible)}
        titles = {}
        rows = []
        for tid in visible:
            entry = self.threads[tid]
            key = keys[tid]
            record = meta.get(tid) or {}
            label = _clean_title(record.get("name") or record.get("title"))
            if not label:
                label = f"线程 {tid[:8]}"
            titles[key] = label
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
            fallback_model = record.get("model") or "未识别模型"
            for row in all_rows[low:high]:
                model = row[1] or fallback_model
                rows.append([row[0], model, row[2], row[3], row[4], row[5], row[6], key])
        return {
            "rows": rows,
            "titles": titles,
            "threads": len(visible),
            "issues": list(self.issues),
        }
