#!/usr/bin/env python3
"""Fake OpenAI-compatible upstream for tests.

Serves GET /v1/models and POST /v1/chat/completions (streaming and not),
answering every chat request with a fixed reply; and stands in for the Codex
backend at POST /backend-api/codex/responses, answering with a Codex-style
Responses stream (or, for a request offering the image tool, a 1x1 PNG as the
tool's result). Each request is recorded (path, Authorization header,
model, and for Codex the account header and the request's Codex-relevant
fields; for chat completions the messages and the tools' names) and can be
read back from GET /requests.

POST /script {"turns": [...]} queues what the model does next: each turn is
{"tool": NAME, "arguments": {...}} (one tool call) or {"text": "..."}. Chat
requests that offer tools take the next turn; others (dsh's session titles)
and requests after the queue runs out get the fixed reply.
"""

from __future__ import annotations

import argparse
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

RECORDS: list[dict] = []
RECORDS_LOCK = threading.Lock()
SCRIPT: list[dict] = []  # turns POST /script queued, taken in order
# A 1x1 PNG: what the fake Codex backend "draws" when a request offers the image tool.
FAKE_PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="


class Handler(BaseHTTPRequestHandler):
    server_version = "fake-llm/1"
    reply = "Hello from the fake LLM."
    models = ["test-model"]

    def log_message(self, fmt: str, *args) -> None:  # quieter default logging
        print(f"fake-llm: {self.command} {self.path} -> {fmt % args}", flush=True)

    def _record(self, body: dict | None, **extra) -> None:
        with RECORDS_LOCK:
            RECORDS.append(
                {
                    "method": self.command,
                    "path": self.path,
                    "authorization": self.headers.get("authorization"),
                    "model": (body or {}).get("model"),
                    "stream": bool((body or {}).get("stream")),
                    **extra,
                }
            )

    def _json(self, status: int, payload: object) -> None:
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        if self.path == "/requests":
            with RECORDS_LOCK:
                self._json(200, RECORDS)
            return
        if self.path == "/v1/models":
            self._record(None)
            self._json(200, {"object": "list", "data": [{"id": m, "object": "model", "owned_by": "fake"} for m in self.models]})
            return
        self._json(404, {"error": {"message": "not found"}})

    def do_DELETE(self) -> None:
        if self.path == "/requests":
            with RECORDS_LOCK:
                RECORDS.clear()
            self._json(200, {"ok": True})
            return
        self._json(404, {"error": {"message": "not found"}})

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            self._json(400, {"error": {"message": "invalid json"}})
            return
        if self.path == "/backend-api/codex/responses":
            self._codex(body)
            return
        if self.path in ("/ds/v1/tools/search", "/ds/v1/tools/fetch"):  # stands in for DeepSeek's Search/Fetch APIs
            self._record(body, query=body.get("query"))
            self._json(200, {"results": [{"title": "Fake", "url": "https://fake.test/", "snippet": "s", "date": None}]})
            return
        if self.path == "/script":
            with RECORDS_LOCK:
                SCRIPT[:] = body.get("turns", [])
            self._json(200, {"ok": True})
            return
        if self.path != "/v1/chat/completions":
            self._record(body)
            self._json(404, {"error": {"message": "not found"}})
            return
        tools = [t.get("function", {}).get("name") for t in body.get("tools") or []]
        self._record(body, messages=body.get("messages"), tools=tools)
        turn = None
        with RECORDS_LOCK:
            if tools and SCRIPT:
                turn = SCRIPT.pop(0)
        if turn is not None and "tool" in turn:
            self._tool_call(body, turn)
            return
        reply = turn["text"] if turn is not None else self.reply
        model = body.get("model") or self.models[0]
        created = int(time.time())
        cid = f"chatcmpl-fake-{created}"
        usage = {"prompt_tokens": 10, "completion_tokens": 6, "total_tokens": 16}
        if not body.get("stream"):
            self._json(
                200,
                {
                    "id": cid,
                    "object": "chat.completion",
                    "created": created,
                    "model": model,
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": reply}, "finish_reason": "stop"}],
                    "usage": usage,
                },
            )
            return

        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("cache-control", "no-cache")
        self.end_headers()

        def chunk(delta: dict, finish: str | None = None, with_usage: bool = False) -> None:
            payload = {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }
            if with_usage:
                payload["usage"] = usage
            self.wfile.write(b"data: " + json.dumps(payload).encode() + b"\n\n")
            self.wfile.flush()

        chunk({"role": "assistant", "content": ""})
        for word in reply.split(" "):
            chunk({"content": word if word == reply.split(" ")[0] else " " + word})
        chunk({}, finish="stop", with_usage=True)
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


    def _tool_call(self, body: dict, turn: dict) -> None:
        """One assistant turn calling one tool, streamed or not as asked."""
        model = body.get("model") or self.models[0]
        created = int(time.time())
        call = {"id": f"call-{created}-{len(RECORDS)}", "type": "function",
                "function": {"name": turn["tool"], "arguments": json.dumps(turn.get("arguments", {}))}}
        usage = {"prompt_tokens": 10, "completion_tokens": 6, "total_tokens": 16}
        if not body.get("stream"):
            message = {"role": "assistant", "content": None, "tool_calls": [call]}
            self._json(200, {"id": f"chatcmpl-fake-{created}", "object": "chat.completion", "created": created, "model": model,
                             "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls"}], "usage": usage})
            return
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.send_header("cache-control", "no-cache")
        self.end_headers()
        for delta, finish in (({"role": "assistant", "tool_calls": [{"index": 0, **call}]}, None), ({}, "tool_calls")):
            payload = {"id": f"chatcmpl-fake-{created}", "object": "chat.completion.chunk", "created": created, "model": model,
                       "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
            if finish:
                payload["usage"] = usage
            self.wfile.write(b"data: " + json.dumps(payload).encode() + b"\n\n")
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()

    def _codex(self, body: dict) -> None:
        self._record(
            body,
            account=self.headers.get("chatgpt-account-id"),
            beta=self.headers.get("openai-beta"),
            reasoning=body.get("reasoning"),
            store=body.get("store"),
            include=body.get("include"),
            tools=body.get("tools"),
            tool_choice=body.get("tool_choice"),
            input=body.get("input") if any(t.get("type") == "image_generation" for t in body.get("tools") or []) else None,
        )
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()

        def send(event: dict) -> None:
            self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
            self.wfile.flush()

        if any(t.get("type") == "image_generation" for t in body.get("tools") or []):
            # The image tool's call, as the real backend streams it.
            call = {"type": "image_generation_call", "id": "ig_fake", "status": "completed", "revised_prompt": "FAKE_REVISED_PROMPT",
                    "size": "1024x1024", "quality": "low", "background": "opaque", "output_format": "png", "result": FAKE_PNG}
            send({"type": "response.created", "response": {"id": "resp_img", "status": "in_progress"}})
            send({"type": "response.image_generation_call.completed", "output_index": 0, "item_id": "ig_fake"})
            send({"type": "response.output_item.done", "output_index": 0, "item": call})
            send({"type": "response.completed", "response": {"id": "resp_img", "status": "completed",
                                                             "tool_usage": {"image_gen": {"total_tokens": 611}}}})
            return

        item = {"type": "message", "id": "msg_fake", "role": "assistant", "status": "in_progress", "content": []}
        text = {"type": "output_text", "text": self.reply, "annotations": []}
        send({"type": "response.created", "response": {"id": "resp_fake", "status": "in_progress"}})
        send({"type": "response.output_item.added", "output_index": 0, "item": item})
        send({"type": "response.output_text.delta", "output_index": 0, "item_id": "msg_fake", "content_index": 0, "delta": self.reply})
        send({"type": "response.output_item.done", "output_index": 0, "item": {**item, "status": "completed", "content": [text]}})
        # Codex may end with response.done, which the relay turns into response.completed.
        usage = {"input_tokens": 10, "output_tokens": 6, "total_tokens": 16, "input_tokens_details": {"cached_tokens": 0}}
        send({"type": "response.done", "response": {"id": "resp_fake", "status": "completed", "usage": usage}})


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=9000)
    ap.add_argument("--reply", default=Handler.reply)
    ap.add_argument("--model", action="append", dest="models")
    args = ap.parse_args()
    Handler.reply = args.reply
    if args.models:
        Handler.models = args.models
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"fake-llm listening on {args.host}:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
