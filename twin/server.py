"""Local server for the Heatwave control room: static files plus the copilot endpoint.

    python3 twin/server.py [port]        (default 8777, binds to 127.0.0.1 only)

POST /api/decision {"request_id": "...", "decision": "approved"|"rejected", "note": "..."}
Records the operator's decision on a derogation request with flow/record_decision.py (run with the repository's .venv),
which writes the Langfuse score hitl_decision and a line in flow/out/decisions.jsonl.

POST /api/copilot  {"messages": [{"role": "user"|"assistant", "content": "..."}], "context": {...}}
Copilotstral is a small Mistral model for questions and answers about what is on screen. It is separate from the
decision agents and takes no decisions. The API key is read from the repository's .env and never leaves this process.
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MODEL = os.environ.get("COPILOT_MODEL", "mistral-small-latest")
SYSTEM = (
    "You are Copilotstral, the question and answer assistant of a control-room dashboard used by duty officers and grid dispatchers during a heatwave in France. "
    "You answer questions about what the dashboard shows: nuclear plant availability, river temperature and flow, the plant's heating of the river against its limit, "
    "national electricity demand, forecasts, and the recommendations written by separate decision agents. "
    "Use only the JSON context provided below and general knowledge to explain terms. If the context does not contain the answer, say so plainly. "
    "Never invent numbers. Say whether a value is measured, forecast or simulated when it matters. You do not take or approve decisions: the human does. "
    "Answer in the language of the question, in at most 5 short sentences, plain words, no markdown headings, no bullet lists unless asked."
)


def api_key():
    if os.environ.get("MISTRAL_API_KEY"):
        return os.environ["MISTRAL_API_KEY"].strip()
    env = ROOT.parent / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if line.strip().startswith("MISTRAL_API_KEY"):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


# ---- live agent run: one real decision cycle, traced in Langfuse while it runs
LIVE = {"proc": None, "session": None, "date": None, "t0": 0.0, "out": None, "log": None}


def langfuse_project():
    try:
        m = re.search(r"cloud\.langfuse\.com/project/([a-z0-9]+)/", (ROOT / "data" / "advisories.json").read_text()[:200000])
        return m.group(1) if m else ""
    except Exception:
        return ""


def live_status():
    p = LIVE["proc"]
    if p is None:
        return {"state": "idle"}
    rc = p.poll()
    pid = langfuse_project()
    st = {"state": "running" if rc is None else ("done" if rc == 0 else "failed"), "date": LIVE["date"], "session": LIVE["session"],
          "elapsed_s": int(time.time() - LIVE["t0"]) if rc is None else LIVE.get("dur", 0),
          "session_url": "https://cloud.langfuse.com/project/%s/sessions/%s" % (pid, LIVE["session"]) if pid else ""}
    if rc is not None and not LIVE.get("dur"):
        LIVE["dur"] = st["elapsed_s"] = int(time.time() - LIVE["t0"])
    try:
        st["log"] = [l for l in Path(LIVE["log"]).read_text(errors="replace").splitlines() if l.strip()][-3:]
    except Exception:
        st["log"] = []
    if rc == 0:
        try:
            m = re.search(r'"(?:langfuse_)?trace_id"\s*:\s*"([0-9a-f]{16,})"', Path(LIVE["out"]).read_text())
            if m and pid:
                st["trace_url"] = "https://cloud.langfuse.com/project/%s/traces/%s" % (pid, m.group(1))
        except Exception:
            pass
    return st


def live_start(date):
    if not re.fullmatch(r"2026-0[67]-\d\d", date or ""):
        return {"error": "bad date"}
    if LIVE["proc"] is not None and LIVE["proc"].poll() is None:
        return live_status()
    repo = ROOT.parent
    py = repo / ".venv" / "bin" / "python"
    import tempfile
    d = tempfile.mkdtemp(prefix="heatwave-live-")
    LIVE.update(session="heatwave-live-" + time.strftime("%Y%m%d-%H%M%S"), date=date, t0=time.time(), out=d + "/advisories_raw.json", log=d + "/run.log", dur=0)
    cmd = [str(py if py.exists() else sys.executable), str(repo / "flow" / "run_flow.py"), "--pack", "--days", date, "--session", LIVE["session"], "--out", LIVE["out"], "--workers", "6"]
    LIVE["proc"] = subprocess.Popen(cmd, cwd=str(repo), stdout=open(LIVE["log"], "w"), stderr=subprocess.STDOUT)
    return live_status()


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=str(ROOT), **k)

    def log_message(self, fmt, *args):
        if "/api/" in (args[0] if args else ""):
            sys.stderr.write("%s %s\n" % (self.log_date_time_string(), fmt % args))

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(body)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def do_OPTIONS(self):
        self._json(204, {})

    def do_GET(self):
        if self.path == "/":
            self.send_response(302); self.send_header("Location", "/src/index.html"); self.end_headers(); return
        if self.path.startswith("/api/live"):
            return self._json(200, live_status())
        if self.path.startswith("/api/copilot/health"):
            return self._json(200, {"ok": bool(api_key()), "model": MODEL})
        return super().do_GET()

    def _decision(self):
        try:
            req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0")) or 0) or b"{}")
        except Exception:
            return self._json(400, {"error": "bad request body"})
        rid, dec = str(req.get("request_id", "")), str(req.get("decision", ""))
        note, op = str(req.get("note", ""))[:300], str(req.get("operator", "duty officer"))[:60]
        if not re.fullmatch(r"[A-Za-z0-9_\-]{3,80}", rid) or dec not in ("approved", "rejected"):
            return self._json(400, {"error": "request_id or decision not valid"})
        repo = ROOT.parent
        py = repo / ".venv" / "bin" / "python"
        cmd = [str(py if py.exists() else sys.executable), str(repo / "flow" / "record_decision.py"), "--request-id", rid, "--decision", dec, "--note", note, "--operator", op]
        try:
            out = subprocess.run(cmd, cwd=str(repo), capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            return self._json(504, {"error": "record_decision.py timed out"})
        if out.returncode != 0:
            msg = (out.stderr or out.stdout or "").strip().splitlines()
            return self._json(502, {"error": (msg[-1] if msg else "record_decision.py failed")[:300]})
        try:
            line = json.loads(out.stdout.strip().splitlines()[-1])
        except Exception:
            line = {"raw": out.stdout[-300:]}
        return self._json(200, {"ok": True, "recorded": line})

    def do_POST(self):
        if self.path.startswith("/api/decision"):
            return self._decision()
        if self.path.startswith("/api/live"):
            try:
                req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0")) or 0) or b"{}")
            except Exception:
                req = {}
            return self._json(200, live_start(req.get("date")))
        if not self.path.startswith("/api/copilot"):
            return self._json(404, {"error": "not found"})
        key = api_key()
        if not key:
            return self._json(503, {"error": "MISTRAL_API_KEY is not set in .env"})
        try:
            req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0")) or 0) or b"{}")
            msgs = [m for m in req.get("messages", []) if m.get("role") in ("user", "assistant") and isinstance(m.get("content"), str)][-12:]
            ctx = json.dumps(req.get("context", {}), ensure_ascii=False)[:14000]
            payload = {"model": MODEL, "temperature": 0.2, "max_tokens": 400,
                       "messages": [{"role": "system", "content": SYSTEM + "\n\nDashboard context (JSON):\n" + ctx}] + msgs}
            t0 = time.time()
            r = urllib.request.Request("https://api.mistral.ai/v1/chat/completions", data=json.dumps(payload).encode(),
                                       headers={"Authorization": "Bearer " + key, "Content-Type": "application/json", "Accept": "application/json"})
            with urllib.request.urlopen(r, timeout=45) as resp:
                out = json.loads(resp.read())
            content = out["choices"][0]["message"]["content"]
            if isinstance(content, list):
                content = "".join(c.get("text", "") for c in content if isinstance(c, dict))
            return self._json(200, {"reply": content.strip(), "model": out.get("model", MODEL), "latency_ms": int((time.time() - t0) * 1000), "usage": out.get("usage")})
        except urllib.error.HTTPError as e:
            return self._json(502, {"error": "Mistral API error %s: %s" % (e.code, e.read().decode(errors="replace")[:300])})
        except Exception as e:  # network down, bad request body
            return self._json(500, {"error": str(e)[:300]})


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8777
    print("Heatwave control room on http://127.0.0.1:%d  (copilot model: %s, key %s)" % (port, MODEL, "found" if api_key() else "MISSING"))
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
