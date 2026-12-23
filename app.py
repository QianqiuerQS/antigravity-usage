"""Local Antigravity, Codex, DeepSeek and Pi usage dashboard. Python standard library only."""
import json
import math
import re
import sqlite3
import shutil
import tempfile
import webbrowser
from contextlib import closing
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

from codex_usage import CodexIndex
from deepseek_usage import DeepSeekIndex
from pi_usage import PiIndex

ROOT = Path.home() / ".gemini/antigravity/conversations"
PORT = 18742
cache = {}
title_cache = {}
codex_index = None
deepseek_index = None
pi_index = None


def varint(data, offset):
    value = 0
    for shift in range(0, 70, 7):
        byte = data[offset]
        offset += 1
        value |= (byte & 127) << shift
        if byte < 128:
            return value, offset
    raise ValueError("invalid varint")


def fields(data, wanted):
    view = memoryview(data)
    result = {}
    pos = 0
    while pos < len(view):
        tag, pos = varint(view, pos)
        num, wire = divmod(tag, 8)
        if wire == 0:
            value, pos = varint(view, pos)
        elif wire in (1, 2, 5):
            size = 8 if wire == 1 else 4
            if wire == 2:
                size, pos = varint(view, pos)
            value = view[pos:pos + size]
            pos += size
            if pos > len(view):
                raise ValueError("truncated field")
        else:
            raise ValueError("unsupported wire type")
        if num in wanted:
            result[num] = value
    return result


def read_db(path, *, immutable=False):
    calls = []
    seen = {}
    skipped = 0
    uri = path.as_uri() + ("?mode=ro&immutable=1" if immutable else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("BEGIN")
        models = {}
        for idx, blob in db.execute("SELECT idx,data FROM gen_metadata WHERE data IS NOT NULL"):
            try:
                inner = fields(fields(blob, {1}).get(1, b""), {19, 21, 22})
                for key in (19, 21, 22):
                    name = bytes(inner.get(key, b"")).decode().strip()
                    if re.fullmatch(r"[A-Za-z0-9_.:/ -]{1,200}", name):
                        models[idx] = name
                        break
            except (UnicodeError, ValueError, TypeError, IndexError):
                continue
        for (blob,) in db.execute("SELECT metadata FROM steps WHERE metadata IS NOT NULL ORDER BY idx"):
            try:
                step = fields(blob, {1, 9, 20})
                if 9 not in step:
                    continue
                usage = fields(step[9], {2, 3, 4, 5, 9, 11})
                tokens = [usage.get(k, 0) for k in (2, 3, 5, 4, 9)]
                if not any(tokens):
                    continue
                stamp = fields(step[1], {1, 2})
                ts = stamp[1] + stamp.get(2, 0) / 1e9
                gen = fields(step.get(20, b""), {3}).get(3, 0)
                row = [ts, models.get(gen, "未识别模型"), *tokens]
                response = bytes(usage.get(11, b""))
                if response and response in seen:
                    calls[seen[response]] = row
                else:
                    if response:
                        seen[response] = len(calls)
                    calls.append(row)
            except (KeyError, TypeError, ValueError, IndexError):
                skipped += 1
    return calls, skipped


def signature(path):
    stat = path.stat()
    wal = Path(str(path) + "-wal")
    try:
        log = wal.stat()
        log_state = (log.st_ino, log.st_size, log.st_mtime_ns)
    except FileNotFoundError:
        log_state = None
    return stat.st_ino, stat.st_size, stat.st_mtime_ns, log_state


def read_titles(path, *, immutable=False):
    uri = path.as_uri() + ("?mode=ro&immutable=1" if immutable else "?mode=ro")
    with closing(sqlite3.connect(uri, uri=True)) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(conversation_summaries)")}
        parent = "parent_conversation_id" if "parent_conversation_id" in columns else "NULL"
        records = list(db.execute(f"SELECT conversation_id, title, {parent} FROM conversation_summaries"))
        titles = {key: title for key, title, _ in records}
        parents = {key: ancestor for key, _, ancestor in records}
        original_titles = titles.copy()
        for key, title, ancestor in records:
            visited = {key}
            while not title and ancestor and ancestor not in visited:
                visited.add(ancestor)
                title = original_titles.get(ancestor)
                ancestor = parents.get(ancestor)
            if not titles[key] and title:
                titles[key] = f"{title} · 子线程 {key[:8]}"
        return titles


def refresh_db(path, before, reader=read_db):
    try:
        return reader(path)
    except sqlite3.OperationalError:
        # A closed WAL-mode DB can lack its sidecars. Read a private, stable
        # copy so SQLite can initialize sidecars without touching the source.
        journal = Path(str(path) + "-journal")
        if before[-1] is not None or journal.exists():
            raise
        with tempfile.TemporaryDirectory() as folder:
            copy = Path(folder) / "snapshot.db"
            shutil.copyfile(path, copy)
            if signature(path) != before or journal.exists():
                raise sqlite3.OperationalError("会话库正在更新")
            return reader(copy, immutable=True)


def _query_time(query, name):
    values = query.get(name)
    if not values:
        return None
    try:
        value = float(values[0])
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _codex_snapshot(start, end):
    global codex_index
    try:
        if codex_index is None:
            codex_index = CodexIndex()
        return codex_index.snapshot(start, end)
    except Exception as error:
        return {"rows": [], "titles": {}, "threads": 0, "issues": [f"Codex 用量读取失败：{error}"]}


def _deepseek_snapshot(start, end):
    global deepseek_index
    try:
        if deepseek_index is None:
            deepseek_index = DeepSeekIndex()
        return deepseek_index.snapshot(start, end)
    except Exception as error:
        return {"rows": [], "titles": {}, "threads": 0, "issues": [f"DeepSeek 用量读取失败：{error}"]}


def _pi_snapshot(start, end):
    global pi_index
    try:
        if pi_index is None:
            pi_index = PiIndex()
        return pi_index.snapshot(start, end)
    except Exception as error:
        return {"rows": [], "titles": {}, "threads": 0, "issues": [f"Pi 用量读取失败：{error}"]}


def snapshot(start=None, end=None):
    rows, issues = [], []
    paths = set(ROOT.glob("*.db"))
    for old in cache.keys() - paths:
        del cache[old]
    for path in paths:
        try:
            current = signature(path)
            if path not in cache or cache[path][0] != current:
                calls, skipped = refresh_db(path, current)
                cache[path] = current, calls, skipped
        except (OSError, sqlite3.Error) as error:
            issues.append(f"{path.stem} 读取失败：{error}")
        if path in cache:
            for row in cache[path][1]:
                timestamp = row[0]
                if start is not None and timestamp < start:
                    continue
                if end is not None and timestamp >= end:
                    continue
                rows.append(row + [path.stem])
            if cache[path][2]:
                issues.append(f"{cache[path][2]} 条记录解析失败")
        else:
            issues.append("用量数据不完整")
    summary = ROOT.parent / "conversation_summaries.db"
    try:
        current = signature(summary)
        if summary not in title_cache or title_cache[summary][0] != current:
            title_cache[summary] = current, refresh_db(summary, current, read_titles)
    except (sqlite3.Error, OSError):
        if paths:
            issues.append("线程标题暂时无法更新")
    titles = dict(title_cache.get(summary, (None, {}))[1])
    sources = {key: "antigravity" for key in titles}
    sources.update({path.stem: "antigravity" for path in paths})
    codex = _codex_snapshot(start, end)
    rows.extend(codex["rows"])
    titles.update(codex["titles"])
    sources.update({key: "codex" for key in codex["titles"]})
    issues.extend(codex["issues"])
    deepseek = _deepseek_snapshot(start, end)
    rows.extend(deepseek["rows"])
    titles.update(deepseek["titles"])
    sources.update({key: "deepseek" for key in deepseek["titles"]})
    issues.extend(deepseek["issues"])
    pi = _pi_snapshot(start, end)
    rows.extend(pi["rows"])
    titles.update(pi["titles"])
    sources.update({key: "pi" for key in pi["titles"]})
    issues.extend(pi["issues"])
    return dict(
        rows=rows,
        titles=titles,
        databases=len(paths),
        issues=issues,
        codexThreads=codex["threads"],
        deepseekThreads=deepseek["threads"],
        piThreads=pi["threads"],
        sources=sources,
    )


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.headers.get("Host") not in (f"127.0.0.1:{PORT}", f"localhost:{PORT}"):
            return self.send_error(403)
        parsed = urlparse(self.path)
        if parsed.path == "/":
            data = Path(__file__).with_name("index.html").read_bytes()
            mime = "text/html"
        elif parsed.path == "/usage.json":
            query = parse_qs(parsed.query)
            data = json.dumps(snapshot(_query_time(query, "start"), _query_time(query, "end"))).encode()
            mime = "application/json"
        else:
            return self.send_error(404)
        self.send_response(200)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    with HTTPServer(("127.0.0.1", PORT), Handler) as server:
        if "--quiet" not in __import__("sys").argv:
            webbrowser.open(f"http://127.0.0.1:{PORT}/")
        server.serve_forever()
