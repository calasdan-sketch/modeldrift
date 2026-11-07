"""Scriptable fake endpoint for the v0.4.0 tests.

Unlike helpers.FakeOpenAIServer (static prompt -> output), the
responder here is a function (prompt, call_number_for_prompt) so
tests can script noise, drift, 429s, redirects and oversize bodies.
Real HTTP, real JSON — the client path is genuinely exercised.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class ScriptServer:
    def __init__(self, responder):
        """responder(prompt, n) -> str | dict.
        str  -> 200 with that content.
        dict -> {"status": int, "headers": {...}, "body": bytes|str|dict,
                 "content": str, "model": str, "finish": str,
                 "usage": dict}"""
        self.responder = responder
        self.counts = {}
        self.requests = []
        self._lock = threading.Lock()

    def _handler(self):
        srv = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(n).decode("utf-8"))
                prompt = body["messages"][0]["content"]
                with srv._lock:
                    srv.counts[prompt] = srv.counts.get(prompt, 0) + 1
                    k = srv.counts[prompt]
                    srv.requests.append(
                        {"auth": self.headers.get("Authorization"),
                         "prompt": prompt})
                r = srv.responder(prompt, k)
                if isinstance(r, str):
                    r = {"content": r}
                status = r.get("status", 200)
                if "body" in r:
                    raw = r["body"]
                    if isinstance(raw, dict):
                        raw = json.dumps(raw)
                    if isinstance(raw, str):
                        raw = raw.encode("utf-8")
                else:
                    payload = {
                        "model": r.get("model", body.get("model", "m")),
                        "choices": [{
                            "message": {"content": r.get("content", "")},
                            "finish_reason": r.get("finish", "stop"),
                        }],
                    }
                    if "usage" in r:
                        payload["usage"] = r["usage"]
                    raw = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                for hk, hv in (r.get("headers") or {}).items():
                    self.send_header(hk, hv)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        return H

    def __enter__(self):
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self._httpd.shutdown()
        self._httpd.server_close()
        return False

    @property
    def endpoint(self):
        return f"http://127.0.0.1:{self._httpd.server_address[1]}/v1"

    @property
    def total(self):
        return sum(self.counts.values())
