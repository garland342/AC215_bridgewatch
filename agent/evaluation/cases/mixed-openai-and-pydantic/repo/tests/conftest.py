"""A local stand-in for the OpenAI API, so the tests run offline."""

import base64
import json
import os
import struct
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def vector(text):
    return [float(len(text) % 7), float(text.count("a")), 1.0]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _json(self, status, payload, headers=None):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
        if body.get("model") == "limited":
            error = {"message": "Rate limit reached", "type": "requests", "param": None, "code": "rate_limit_exceeded"}
            return self._json(429, {"error": error}, {"retry-after": "0.01"})
        if self.path.endswith("/chat/completions"):
            if body.get("stream"):
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.end_headers()
                for part, finish in (("Hello", None), (" world", None), (None, "stop")):
                    delta = {"content": part} if part else {}
                    chunk = {"id": "c1", "object": "chat.completion.chunk", "created": 0, "model": body["model"],
                             "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                    self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")
                return None
            last = body["messages"][-1]["content"]
            return self._json(200, {
                "id": "c1", "object": "chat.completion", "created": 0, "model": body["model"],
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": f"summary of: {last[:20]}"}}],
                "usage": {"prompt_tokens": 7, "completion_tokens": 5, "total_tokens": 12},
            })
        if self.path.endswith("/completions"):
            prompt = body["prompt"] if isinstance(body["prompt"], str) else body["prompt"][0]
            label = "billing" if "invoice" in prompt.lower() or "charge" in prompt.lower() else "general"
            return self._json(200, {
                "id": "t1", "object": "text_completion", "created": 0, "model": body["model"],
                "choices": [{"index": 0, "text": f" {label}", "finish_reason": "stop", "logprobs": None}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
            })
        if self.path.endswith("/embeddings"):
            inputs = body["input"] if isinstance(body["input"], list) else [body["input"]]
            vectors = [vector(text) for text in inputs]
            if body.get("encoding_format") == "base64":
                vectors = [base64.b64encode(struct.pack(f"<{len(v)}f", *v)).decode() for v in vectors]
            return self._json(200, {
                "object": "list", "model": body.get("model", "m"),
                "data": [{"object": "embedding", "index": i, "embedding": v} for i, v in enumerate(vectors)],
                "usage": {"prompt_tokens": 1, "total_tokens": 1},
            })
        return self._json(404, {"error": {"message": "unknown path", "type": "invalid_request_error"}})


SERVER = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=SERVER.serve_forever, daemon=True).start()
BASE_URL = f"http://127.0.0.1:{SERVER.server_port}/v1"
# Read by openai 1.x (OPENAI_BASE_URL) and 0.x (OPENAI_API_BASE) when it is imported.
os.environ.update(OPENAI_API_KEY="test-key", OPENAI_BASE_URL=BASE_URL, OPENAI_API_BASE=BASE_URL)
