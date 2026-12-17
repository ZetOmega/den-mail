"""A canned OpenAI-compatible server for screenshots and smoke runs: every chat completion
answers with the same short summary, and /models lists the models. When the request carries
attachments (their text in the prompt, images as image parts), the answer says what it got
from them instead, so a screenshot shows that they arrived; `fake-vision` reads images.

    python -m tests.fake_llm 18082
"""

from __future__ import annotations

import json
import re
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

MODEL = "fake-summariser"
VISION_MODEL = "fake-vision"
ANSWER = ("The sender confirms the order and says the parcel is on its way with DHL, expected on 6 September "
          "around 18:00.\nNothing to do: the tracking number is in the message.")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_a):
        pass

    def _send(self, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._send({"object": "list", "data": [{"id": MODEL}, {"id": VISION_MODEL}]})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        request = json.loads(self.rfile.read(length) or b"{}")
        self._send({"choices": [{"message": {"role": "assistant", "content": answer(request)},
                                 "finish_reason": "stop"}], "model": request.get("model") or MODEL})


def answer(request: dict) -> str:
    """ANSWER, or a summary of what the attachments brought when there are any."""
    content = (request.get("messages") or [{}])[-1].get("content") or ""
    parts = content if isinstance(content, list) else [{"type": "text", "text": content}]
    text = "".join(p.get("text") or "" for p in parts if p.get("type") == "text")
    images = sum(p.get("type") == "image_url" for p in parts)
    docs = re.findall(r"Attachment \d+: (.+?) \([^)]*\), its text[^:]*:\n<<<\n(.*?)\n>>>", text, re.DOTALL)
    seen = re.findall(r"Attachment \d+: (.+?) \([^)]*\): image \d+ sent along", text)
    if not docs and not seen:
        return ANSWER
    subject = (re.search(r"^Subject: (.*)$", text, re.MULTILINE) or [None, "The conversation"])[1]
    lines = []
    for name, body in docs:
        facts = [ln.strip() for ln in body.splitlines() if ln.strip()][:4]
        lines.append(f"{subject}: the attached {name} says " + "; ".join(facts) + ".")
    if seen:
        lines.append(f"The photo{'s' * (len(seen) != 1)} {', '.join(seen)} came along as {images} "
                     f"picture{'s' * (images != 1)} the model looked at.")
    return "\n".join(lines)


def main(port: int) -> None:
    HTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 18082)
