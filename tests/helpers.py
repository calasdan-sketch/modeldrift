"""Fake OpenAI-compatible server for tests (stdlib http.server).

Real HTTP, real JSON parsing — the client path is genuinely
exercised. Outputs are scriptable per prompt so tests can simulate
provider drift (change an output between baseline and check),
endpoint errors, and malformed responses.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeOpenAIServer:
    """A local /v1/chat/completions endpoint with scriptable outputs."""

    def __init__(self):
        self.outputs = {}  # prompt -> output string
        self.error_prompts = set()  # prompts that get HTTP 500
        self.malformed = False  # if True, return non-JSON
        self.requests = []  # recorded request bodies + headers
        self._httpd = None
        self._thread = None

    def _make_handler(self):
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length)
                try:
                    body = json.loads(raw.decode("utf-8"))
                except json.JSONDecodeError:
                    body = {}
                server.requests.append(
                    {"body": body, "auth": self.headers.get("Authorization")}
                )
                if self.path != "/v1/chat/completions":
                    self._send(404, {"error": "not found"})
                    return
                if server.malformed:
                    self._send_raw(200, "this is not json")
                    return
                prompt = ""
                try:
                    prompt = body["messages"][0]["content"]
                except (KeyError, IndexError, TypeError):
                    pass
                if prompt in server.error_prompts:
                    self._send(500, {"error": "boom"})
                    return
                content = server.outputs.get(prompt, "default answer")
                self._send(200, {
                    "choices": [{"message": {"content": content}}],
                    "model": body.get("model", "fake"),
                })

            def _send(self, code, payload):
                data = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _send_raw(self, code, text):
                data = text.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        return Handler

    def __enter__(self):
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self._thread = threading.Thread(target=self._httpd.serve_forever,
                                        daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._httpd.shutdown()
        self._httpd.server_close()
        return False

    @property
    def endpoint(self):
        port = self._httpd.server_address[1]
        return f"http://127.0.0.1:{port}/v1"
