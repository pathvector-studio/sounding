"""A local mock of an OpenAI-compatible chat completions server for keyless eval rehearsals.

Development tool (docs/eval-run.md). ``run --fake`` replaces the provider; this keeps the real
``OpenAIProvider`` and its SDK, and stands in for the server instead, so the whole path a real run takes
(``scripts/eval-run.sh --env-file``, ``build_provider``, the HTTP request, usage and cost, the budget
guard, the record, ``compare``) runs without a key. It answers each request with the fixture output of
the next (case, step), like ``FixtureResponder``, and can leave ``usage`` out of its replies, as some
compatible servers do. It listens on 127.0.0.1 only and never calls anything itself.

    python -m sounding.evalmock --port 8765 [--no-usage] [--variant good|false-agreement] [--case ID ...]
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any

from sounding import evalset as ev


def _tokens(text: str) -> int:
    return max(1, math.ceil(len(text.encode()) / 4))


class MockLLMServer:
    """``POST /v1/chat/completions`` on 127.0.0.1, answered from the fixtures in case order.

    ``usage=False`` leaves ``usage`` out of every reply. ``requests`` keeps each request body (for tests).
    A request after the last (case, step), or one whose prompt does not match the step, gets a 500.
    ``fail=(status, body)`` answers every request after the first ``fail_after`` with that error instead
    (a billing refusal, for example), as a provider does.
    """

    def __init__(
        self, cases: list[ev.Case], *, variant: str = "good", usage: bool = True, port: int = 0,
        fail: tuple[int, Any] | None = None, fail_after: int = 0,
    ) -> None:
        self.responder = ev.FixtureResponder(cases, ev.fixture_outputs(variant))
        self.usage = usage
        self.fail = fail
        self.fail_after = fail_after
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), self._handler())
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"

    def reply(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        with self._lock:
            self.requests.append(body)
            if self.fail is not None and len(self.requests) > self.fail_after:
                return self.fail
            messages = {m["role"]: m["content"] for m in body["messages"]}
            try:
                output = self.responder(SimpleNamespace(user=messages["user"]))
            except (AssertionError, IndexError, KeyError) as exc:
                return 500, {"error": {"message": f"mock: {type(exc).__name__}", "type": "server_error"}}
        content = json.dumps(output, ensure_ascii=False)
        reply: dict[str, Any] = {
            "id": f"mock-{len(self.requests)}", "object": "chat.completion", "created": 0, "model": body["model"],
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": content, "refusal": None}}],
        }
        if self.usage:
            prompt = _tokens(messages.get("system", "") + messages.get("user", ""))
            completion = _tokens(content)
            reply["usage"] = {"prompt_tokens": prompt, "completion_tokens": completion,
                              "total_tokens": prompt + completion}
        return 200, reply

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        server = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 (http.server API)
                if self.path.rstrip("/") != "/v1/chat/completions":
                    self._send(404, {"error": {"message": "mock: not found", "type": "invalid_request_error"}})
                    return
                length = int(self.headers.get("content-length") or 0)
                try:
                    body = json.loads(self.rfile.read(length))
                except ValueError:
                    self._send(400, {"error": {"message": "mock: not json", "type": "invalid_request_error"}})
                    return
                self._send(*server.reply(body))

            def _send(self, status: int, payload: dict[str, Any]) -> None:
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass  # the prompts are synthetic, but keep the console for the run's own output

        return Handler

    def __enter__(self) -> MockLLMServer:
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m sounding.evalmock", description=__doc__.splitlines()[0])
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-usage", action="store_true", help="leave usage out of the replies")
    p.add_argument("--variant", choices=ev.FAKE_VARIANTS, default="good")
    p.add_argument("--case", action="append", help="only this case (repeatable; pass the same to run)")
    args = p.parse_args(argv)
    server = MockLLMServer(ev._selected(args.case), variant=args.variant, usage=not args.no_usage, port=args.port)
    print(f"mock LLM server on {server.base_url} (usage {'off' if args.no_usage else 'on'}, "
          f"variant {args.variant}); Ctrl-C to stop", file=sys.stderr)
    try:
        server.httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.httpd.server_close()
    print(f"served {len(server.requests)} request(s)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
