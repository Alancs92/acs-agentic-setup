"""A scriptable fake Messages API on 127.0.0.1, for tests that start the real claude with no model call.

`script(body, n)` returns the content blocks of the answer to the n-th /v1/messages request
(None: a plain "ok" text). Every request is kept in `requests` as (model, tool names, body).
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeAPI:
    def __init__(self, script=None):
        self.script = script or (lambda body, n: None)
        self.requests: list[tuple[str, list[str], dict]] = []
        self.paths: list[tuple[str, str]] = []  # (method, path) of every request, any endpoint
        self.lock = threading.Lock()
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, body, ctype="application/json"):
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(code)
                self.send_header("content-type", ctype)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                api.paths.append(("GET", self.path.split("?")[0]))
                self._send(404, {"type": "error", "error": {"type": "not_found_error", "message": "fake"}})

            def do_POST(self):
                length = int(self.headers.get("content-length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                api.paths.append(("POST", self.path.split("?")[0]))
                if not self.path.split("?")[0].endswith("/v1/messages"):
                    return self._send(200, {"input_tokens": 1} if "count_tokens" in self.path else {})
                with api.lock:
                    n = len(api.requests)
                    api.requests.append((body.get("model"), [t.get("name") for t in body.get("tools") or []], body))
                try:
                    blocks = api.script(body, n)
                except Exception as exc:  # a broken script answers text, so the test sees it
                    blocks = [{"type": "text", "text": f"script error {exc!r}"}]
                blocks = blocks or [{"type": "text", "text": "ok"}]
                stop = "tool_use" if any(b["type"] == "tool_use" for b in blocks) else "end_turn"
                msg = {"id": f"msg_fake{n}", "type": "message", "role": "assistant", "model": body.get("model", "x"),
                       "content": blocks, "stop_reason": stop, "stop_sequence": None,
                       "usage": {"input_tokens": 1, "output_tokens": 1}}
                if not body.get("stream"):
                    return self._send(200, msg)
                events = [("message_start", {"type": "message_start", "message": {**msg, "content": [], "stop_reason": None}})]
                for i, block in enumerate(blocks):
                    if block["type"] == "tool_use":
                        start = {**block, "input": {}}
                        delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
                    else:
                        start = {"type": "text", "text": ""}
                        delta = {"type": "text_delta", "text": block["text"]}
                    events += [("content_block_start", {"type": "content_block_start", "index": i, "content_block": start}),
                               ("content_block_delta", {"type": "content_block_delta", "index": i, "delta": delta}),
                               ("content_block_stop", {"type": "content_block_stop", "index": i})]
                events += [("message_delta", {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
                                              "usage": {"output_tokens": 1}}),
                           ("message_stop", {"type": "message_stop"})]
                self._send(200, "".join(f"event: {k}\ndata: {json.dumps(v)}\n\n" for k, v in events).encode(), "text/event-stream")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()

    def seen(self, word: str) -> bool:
        """True if any request so far holds `word` (in its system prompt, tools or messages)."""
        return any(word in json.dumps(body) for _, _, body in self.requests)


def last_tool_results(body: dict) -> list[dict]:
    last = (body.get("messages") or [{}])[-1].get("content")
    return [c for c in last if isinstance(c, dict) and c.get("type") == "tool_result"] if isinstance(last, list) else []
