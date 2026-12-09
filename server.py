#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.9"
# dependencies = []
# ///
"""Claude Session Browser - browse and delete local Claude Code sessions.

Scans every Claude config directory in your home folder (~/.claude, ~/.claude-*,
and $CLAUDE_CONFIG_DIR) plus Claude's temp folder (/tmp/claude-<uid>), lists each
session with its messages, and lets you delete a session and all its leftovers.

Usage:  python3 server.py [--port 8765] [--no-browser]
Stdlib only. Listens on 127.0.0.1 only.
"""
import argparse
import glob
import json
import re
import os
import secrets
import shutil
import sys
import tempfile
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

HOME = os.path.expanduser("~")
UID = os.getuid()
TOKEN = secrets.token_urlsafe(24)
MAX_TEXT = 6000  # truncate very long blocks in the viewer

_cache = {}  # transcript path -> (mtime, size, summary)
_lock = threading.Lock()


# ---------------------------------------------------------------- discovery

def config_dirs():
    cands = set(glob.glob(os.path.join(HOME, ".claude"))) | set(glob.glob(os.path.join(HOME, ".claude-*")))
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    if env:
        cands.add(os.path.expanduser(env))
    return sorted(d for d in cands if os.path.isdir(os.path.join(d, "projects")))


def temp_roots():
    roots = {os.path.join(tempfile.gettempdir(), f"claude-{UID}"), f"/tmp/claude-{UID}"}
    return sorted(r for r in roots if os.path.isdir(r))


def path_size(p):
    if os.path.islink(p) or os.path.isfile(p):
        try:
            return os.lstat(p).st_size
        except OSError:
            return 0
    total = 0
    for root, dirs, files in os.walk(p, followlinks=False):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def active_sessions():
    """sessionId -> pid for Claude processes that are still running."""
    out = {}
    for cfg in config_dirs():
        for f in glob.glob(os.path.join(cfg, "sessions", "*.json")):
            try:
                d = json.load(open(f))
                pid = int(d.get("pid", 0))
                if pid and os.path.exists(f"/proc/{pid}"):
                    out[d.get("sessionId")] = pid
            except Exception:
                pass
    return out


def open_paths():
    """Files currently held open by any running process (Linux /proc).
    Catches sessions that are still in use after /clear, when the process keeps
    writing into the previous session's temp folder."""
    roots = tuple(os.path.realpath(r) + os.sep for r in config_dirs() + temp_roots())
    found = set()
    for fd_dir in glob.glob("/proc/[0-9]*/fd"):
        try:
            for fd in os.listdir(fd_dir):
                try:
                    t = os.readlink(os.path.join(fd_dir, fd))
                except OSError:
                    continue
                if t.startswith(roots):
                    found.add(t)
        except OSError:
            continue
    return found


def in_use(paths, opened):
    for p in paths:
        rp = os.path.realpath(p)
        if any(o == rp or o.startswith(rp + os.sep) for o in opened):
            return True
    return False


def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return ""


def summarize(path):
    st = os.stat(path)
    with _lock:
        c = _cache.get(path)
        if c and c[0] == st.st_mtime and c[1] == st.st_size:
            return c[2]
    s = {"title": None, "ai_title": None, "first_prompt": None, "cwd": None, "branch": None,
         "user": 0, "assistant": 0, "first_ts": None, "last_ts": None}
    with open(path, "r", errors="replace") as fh:
        for line in fh:
            # cheap prefilter: skip huge irrelevant lines without parsing
            if '"type":"user"' not in line and '"type":"assistant"' not in line and "title" not in line:
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            t = d.get("type")
            if t == "custom-title":
                s["title"] = d.get("customTitle")
            elif t == "ai-title":
                s["ai_title"] = d.get("aiTitle")
            elif t in ("user", "assistant"):
                s[t] += 1
                ts = d.get("timestamp")
                if ts:
                    s["first_ts"] = s["first_ts"] or ts
                    s["last_ts"] = ts
                s["cwd"] = s["cwd"] or d.get("cwd")
                s["branch"] = s["branch"] or d.get("gitBranch")
                if t == "user" and not s["first_prompt"] and not d.get("isMeta"):
                    txt = text_of(d.get("message", {}).get("content")).strip()
                    if txt and not txt.startswith("<"):
                        s["first_prompt"] = txt[:200]
    with _lock:
        _cache[path] = (st.st_mtime, st.st_size, s)
    return s


def session_paths(cfg, proj, sid):
    """Every file/folder that belongs to one session. Built server-side only."""
    cands = [
        os.path.join(cfg, "projects", proj, sid + ".jsonl"),
        os.path.join(cfg, "projects", proj, sid),            # subagents, tool-results
        os.path.join(cfg, "file-history", sid),
        os.path.join(cfg, "session-env", sid),
        os.path.join(cfg, "todos", sid + ".json"),
    ]
    cands += glob.glob(os.path.join(cfg, "todos", sid + "-*.json"))
    for tr in temp_roots():
        cands.append(os.path.join(tr, proj, sid))
    return [p for p in cands if os.path.lexists(p)]


def list_sessions():
    active = active_sessions()
    opened = open_paths()
    rows = []
    for cfg in config_dirs():
        pdir = os.path.join(cfg, "projects")
        for proj in sorted(os.listdir(pdir)):
            ppath = os.path.join(pdir, proj)
            if not os.path.isdir(ppath):
                continue
            ids = {f[:-6] for f in os.listdir(ppath) if f.endswith(".jsonl")}
            for sid in ids:
                tpath = os.path.join(ppath, sid + ".jsonl")
                try:
                    s = summarize(tpath)
                except Exception:
                    continue
                paths = session_paths(cfg, proj, sid)
                rows.append({
                    "config": cfg, "project": proj, "id": sid,
                    "title": s["title"] or s["ai_title"] or s["first_prompt"] or "(no prompt)",
                    "cwd": s["cwd"], "branch": s["branch"],
                    "user": s["user"], "assistant": s["assistant"],
                    "first_ts": s["first_ts"], "last_ts": s["last_ts"],
                    "mtime": os.path.getmtime(tpath),
                    "size": sum(path_size(p) for p in paths),
                    "paths": paths,
                    "active": sid in active or in_use(paths, opened),
                })
    rows.sort(key=lambda r: r["mtime"], reverse=True)
    return rows


def orphan_temp():
    """Temp items not tied to a known transcript (scratchpads, stray folders)."""
    known = set()
    for cfg in config_dirs():
        for f in glob.glob(os.path.join(cfg, "projects", "*", "*.jsonl")):
            known.add(os.path.basename(f)[:-6])
    out = []
    for tr in temp_roots():
        for name in sorted(os.listdir(tr)):
            p = os.path.join(tr, name)
            if name == "s" and os.path.isdir(p):
                for sp in sorted(os.listdir(p)):
                    q = os.path.join(p, sp)
                    out.append({"path": q, "kind": "scratchpad", "size": path_size(q), "mtime": os.path.getmtime(q)})
            elif os.path.isdir(p) and name.startswith("-"):
                for sid in sorted(os.listdir(p)):
                    if sid not in known:
                        q = os.path.join(p, sid)
                        out.append({"path": q, "kind": "orphan session temp", "size": path_size(q), "mtime": os.path.getmtime(q)})
            else:
                out.append({"path": p, "kind": "other", "size": path_size(p), "mtime": os.path.getmtime(p)})
    opened = open_paths()
    for o in out:
        o["in_use"] = in_use([o["path"]], opened)
    return out


# ---------------------------------------------------------------- messages

def clip(s):
    s = s if isinstance(s, str) else json.dumps(s, ensure_ascii=False, indent=1)
    return s if len(s) <= MAX_TEXT else s[:MAX_TEXT] + f"\n… [{len(s) - MAX_TEXT:,} more characters]"


def _short(x, n=90):
    x = " ".join(str(x or "").split())
    return x if len(x) <= n else x[:n - 1] + "…"


def step_label(name, inp):
    """Plain-English one-liner for a tool call."""
    inp = inp if isinstance(inp, dict) else {}
    base = lambda p: os.path.basename(str(p or "").rstrip("/")) or "a file"
    n = name or "tool"
    if n == "Bash":
        return "Ran a command" + (": " + _short(inp["description"]) if inp.get("description") else ": " + _short(inp.get("command"), 70))
    if n == "Read":
        return "Read " + base(inp.get("file_path"))
    if n == "Edit":
        return "Edited " + base(inp.get("file_path"))
    if n == "Write":
        return "Created " + base(inp.get("file_path"))
    if n == "NotebookEdit":
        return "Edited notebook " + base(inp.get("notebook_path"))
    if n in ("Grep", "Glob"):
        return "Searched files for “" + _short(inp.get("pattern"), 50) + "”"
    if n == "WebSearch":
        return "Searched the web for “" + _short(inp.get("query"), 60) + "”"
    if n == "WebFetch":
        return "Opened a web page: " + _short(inp.get("url"), 60)
    if n in ("Agent", "Task"):
        return "Asked a helper agent: " + _short(inp.get("description") or inp.get("prompt"), 60)
    if n == "TodoWrite":
        return "Updated its to-do list"
    if n == "Skill":
        return "Used the “" + _short(inp.get("skill"), 40) + "” skill"
    if n == "AskUserQuestion":
        qs = inp.get("questions") or [{}]
        return "Asked you: " + _short(qs[0].get("question") if isinstance(qs[0], dict) else "", 70)
    if n == "ToolSearch":
        return "Looked up available tools"
    if n in ("TaskStop", "TaskOutput", "KillShell", "BashOutput"):
        return "Managed a background task"
    if n == "ScheduleWakeup":
        return "Scheduled a check-in"
    if n.startswith("mcp__"):
        parts = n.split("__")
        svc = parts[1].replace("claude_ai_", "").replace("_", " ") if len(parts) > 1 else "a service"
        act = parts[-1].replace("_", " ")
        return f"Used {svc}: {act}"
    return "Used " + n


IMG_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}


def image_ref(b, ref):
    src = b.get("source") or {}
    if src.get("type") == "base64" and src.get("media_type") in IMG_TYPES:
        return {"kind": "image", "ref": ref}
    return {"kind": "other", "text": "[image not stored in transcript]"}


def blocks(content, line_no=0):
    if isinstance(content, str):
        return [{"kind": "text", "text": clip(content)}]
    out = []
    for j, b in enumerate(content or []):
        if not isinstance(b, dict):
            continue
        t = b.get("type")
        if t == "text":
            out.append({"kind": "text", "text": clip(b.get("text", ""))})
        elif t == "thinking":
            if b.get("thinking"):
                out.append({"kind": "thinking", "text": clip(b["thinking"])})
        elif t == "tool_use":
            out.append({"kind": "tool_use", "name": b.get("name"), "id": b.get("id"),
                        "label": step_label(b.get("name"), b.get("input")), "text": clip(b.get("input"))})
        elif t == "tool_result":
            c = b.get("content")
            imgs = []
            if isinstance(c, list):
                parts = []
                for k, x in enumerate(c):
                    if not isinstance(x, dict):
                        continue
                    if x.get("type") == "image":
                        imgs.append(image_ref(x, f"{line_no}.{j}.{k}"))
                    else:
                        parts.append(x.get("text", "[" + x.get("type", "?") + "]"))
                c = "\n".join(parts)
            out.append({"kind": "tool_result", "error": bool(b.get("is_error")), "text": clip(c or ""), "images": imgs,
                        "tool_use_id": b.get("tool_use_id")})
        elif t == "image":
            out.append(image_ref(b, f"{line_no}.{j}"))
        else:
            out.append({"kind": "other", "text": f"[{t}]"})
    return out


def read_messages(tpath):
    msgs = []
    with open(tpath, "r", errors="replace") as fh:
        for line_no, line in enumerate(fh):
            if '"type":"user"' not in line and '"type":"assistant"' not in line:
                continue
            try:
                d = json.loads(line)
            except Exception:
                continue
            if d.get("type") not in ("user", "assistant"):
                continue
            bl = blocks(d.get("message", {}).get("content"), line_no)
            if not bl:
                continue
            msgs.append({"role": d["type"], "ts": d.get("timestamp"), "meta": bool(d.get("isMeta")),
                         "sidechain": bool(d.get("isSidechain")), "blocks": bl})
    return msgs


def transcript_path(cfg, proj, sid):
    """Validate the triple without a full scan; return the transcript path or None."""
    if cfg not in config_dirs() or not proj or not sid:
        return None
    if any(c in x for x in (proj, sid) for c in ("/", "\\", "..")):
        return None
    tp = os.path.join(cfg, "projects", proj, sid + ".jsonl")
    return tp if os.path.isfile(tp) else None


def read_image(tp, ref):
    """ref = line.block or line.block.inner -> (media_type, bytes)."""
    import base64
    idx = [int(x) for x in ref.split(".")]
    with open(tp, "r", errors="replace") as fh:
        for n, line in enumerate(fh):
            if n == idx[0]:
                b = json.loads(line)["message"]["content"][idx[1]]
                if len(idx) == 3:
                    b = b["content"][idx[2]]
                src = b["source"]
                if src.get("type") != "base64" or src.get("media_type") not in IMG_TYPES:
                    raise ValueError("unsupported image")
                return src["media_type"], base64.b64decode(src["data"])
    raise ValueError("image not found")


# ---------------------------------------------------------------- deletion safety

def allowed_roots():
    return [os.path.realpath(c) for c in config_dirs()] + [os.path.realpath(t) for t in temp_roots()]


def safe_to_delete(p):
    rp = os.path.realpath(p)
    for root in allowed_roots():
        if rp != root and rp.startswith(root + os.sep):
            return True
    return False


def remove(p):
    if not safe_to_delete(p):
        raise ValueError(f"refusing to delete outside Claude folders: {p}")
    if os.path.isdir(p) and not os.path.islink(p):
        shutil.rmtree(p)
    else:
        os.remove(p)


def find_session(cfg, proj, sid):
    for r in list_sessions():
        if r["config"] == cfg and r["project"] == proj and r["id"] == sid:
            return r
    return None


# ---------------------------------------------------------------- http

class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _guard(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        if host not in ("127.0.0.1", "localhost"):
            self._send(403, {"error": "bad host"})
            return False
        return True

    def _authed(self):
        return self.headers.get("X-Token") == TOKEN

    def do_GET(self):
        if not self._guard():
            return
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/":
            if q.get("t") != TOKEN:
                return self._send(403, b"Open the URL printed in the terminal.", "text/plain")
            return self._send(200, PAGE.replace("__TOKEN__", TOKEN).encode(), "text/html; charset=utf-8")
        if u.path == "/api/image":
            # <img> tags can't send headers, so the token comes in the query string
            if q.get("t") != TOKEN:
                return self._send(403, {"error": "token"})
            tp = transcript_path(q.get("config"), q.get("project"), q.get("id"))
            if not tp or not re.fullmatch(r"\d+\.\d+(\.\d+)?", q.get("ref", "")):
                return self._send(404, {"error": "not found"})
            try:
                mt, data = read_image(tp, q["ref"])
            except Exception as e:
                return self._send(404, {"error": str(e)})
            return self._send(200, data, mt)
        if not self._authed():
            return self._send(403, {"error": "token"})
        try:
            if u.path == "/api/sessions":
                return self._send(200, {"sessions": list_sessions(), "orphans": orphan_temp(),
                                        "configs": config_dirs(), "temps": temp_roots()})
            if u.path == "/api/messages":
                r = find_session(q.get("config"), q.get("project"), q.get("id"))
                if not r:
                    return self._send(404, {"error": "not found"})
                tp = os.path.join(r["config"], "projects", r["project"], r["id"] + ".jsonl")
                return self._send(200, {"session": r, "messages": read_messages(tp)})
        except Exception as e:
            return self._send(500, {"error": str(e)})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._guard() or not self._authed():
            return self._send(403, {"error": "forbidden"})
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self._send(400, {"error": "bad json"})
        if self.path == "/api/delete":
            results = []
            for item in body.get("sessions", []):
                r = find_session(item.get("config"), item.get("project"), item.get("id"))
                if not r:
                    results.append({"id": item.get("id"), "ok": False, "error": "not found"})
                    continue
                if r["active"]:
                    results.append({"id": r["id"], "ok": False, "error": "session is running; close it first"})
                    continue
                errs = []
                for p in r["paths"]:
                    try:
                        remove(p)
                    except Exception as e:
                        errs.append(str(e))
                with _lock:
                    _cache.pop(os.path.join(r["config"], "projects", r["project"], r["id"] + ".jsonl"), None)
                results.append({"id": r["id"], "ok": not errs, "error": "; ".join(errs) or None,
                                "freed": r["size"]})
            return self._send(200, {"results": results})
        if self.path == "/api/delete-temp":
            items = {o["path"]: o for o in orphan_temp()}
            results = []
            for p in body.get("paths", []):
                if p not in items:
                    results.append({"path": p, "ok": False, "error": "not a listed temp item"})
                    continue
                if items[p]["in_use"]:
                    results.append({"path": p, "ok": False, "error": "in use by a running process"})
                    continue
                try:
                    remove(p)
                    results.append({"path": p, "ok": True})
                except Exception as e:
                    results.append({"path": p, "ok": False, "error": str(e)})
            return self._send(200, {"results": results})
        self._send(404, {"error": "not found"})


PAGE = open(os.path.join(os.path.dirname(os.path.realpath(__file__)), "index.html"), encoding="utf-8").read()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), H)
    url = f"http://127.0.0.1:{a.port}/?t={TOKEN}"
    print(f"Claude Session Browser running at:\n  {url}\nConfig dirs: {', '.join(config_dirs()) or 'none'}\n"
          f"Temp dirs:   {', '.join(temp_roots()) or 'none'}\nCtrl+C to stop.", flush=True)
    if not a.no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
