"""Native Anthropic Messages API support (fake local server)."""

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from modeldrift.client import (
    EndpointError, OpenAIClient, detect_style, default_key_env)


class _Fake:
    def __init__(self, reply):
        self.reply = reply
        self.seen = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                outer.seen.append({
                    "path": self.path,
                    "key": self.headers.get("x-api-key"),
                    "auth": self.headers.get("Authorization"),
                    "ver": self.headers.get("anthropic-version"),
                    "body": json.loads(self.rfile.read(n)),
                })
                data = json.dumps(outer.reply).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.endpoint = f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class TestAnthropic(unittest.TestCase):
    def test_detect_style(self):
        self.assertEqual(detect_style("https://api.anthropic.com/v1", "auto"),
                         "anthropic")
        self.assertEqual(detect_style("https://api.openai.com/v1", "auto"),
                         "openai")
        self.assertEqual(detect_style("http://x/v1", "anthropic"), "anthropic")

    def test_default_key_env(self):
        self.assertEqual(default_key_env("anthropic"), "ANTHROPIC_API_KEY")
        self.assertEqual(default_key_env("openai"), "OPENAI_API_KEY")

    def test_request_and_response_shape(self):
        s = _Fake({"content": [{"type": "text", "text": "4"}],
                   "usage": {"input_tokens": 3, "output_tokens": 1}})
        try:
            c = OpenAIClient(s.endpoint, "sk-test", style="anthropic")
            out, meta = c.complete_with_meta("claude-x", "2+2?", 0, 50)
        finally:
            s.close()
        self.assertEqual(out, "4")
        r = s.seen[0]
        self.assertEqual(r["path"], "/v1/messages")
        self.assertEqual(r["key"], "sk-test")
        self.assertIsNone(r["auth"])
        self.assertEqual(r["ver"], "2023-06-01")
        self.assertEqual(r["body"]["max_tokens"], 50)
        self.assertEqual(r["body"]["messages"][0]["content"], "2+2?")
        self.assertEqual(meta["usage"]["output_tokens"], 1)

    def test_joins_text_blocks_skips_thinking(self):
        s = _Fake({"content": [{"type": "thinking", "thinking": "hm"},
                               {"type": "text", "text": "a"},
                               {"type": "text", "text": "b"}]})
        try:
            c = OpenAIClient(s.endpoint, "k", style="anthropic")
            self.assertEqual(c.complete("m", "p", 0, 10), "ab")
        finally:
            s.close()

    def test_no_text_is_endpoint_error(self):
        s = _Fake({"content": []})
        try:
            c = OpenAIClient(s.endpoint, "k", style="anthropic")
            with self.assertRaises(EndpointError):
                c.complete("m", "p", 0, 10)
        finally:
            s.close()


if __name__ == "__main__":
    unittest.main()
