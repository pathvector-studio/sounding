"""Inside part of scripts/smoke-fresh-install.sh. Not meant to be run by hand.

Runs in a one-off sounding-worker container (`docker compose run`), fed on stdin, so the synthetic feed and the
webhook receiver below listen on that container's own 127.0.0.1 and nothing leaves it. Then it drives the real CLI:
fetch -> digest (webhook lands once) -> digest again and deliver (nothing more lands).

Arguments: <port> <token>. Prints `SMOKE-RESULT {json}` and exits 0, or `SMOKE-FAIL <reason>` and exits 1.
Standard library only (it runs in the app image).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(sys.argv[1])
TOKEN = sys.argv[2]
TITLE = f"Sounding smoketest {TOKEN}"

feed_hits: list[str] = []
posts: list[dict] = []
lock = threading.Lock()


def rss() -> bytes:
    now = format_datetime(datetime.now(timezone.utc))
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
<title>Sounding smoke feed</title><link>http://127.0.0.1:{PORT}/</link><description>Synthetic feed</description>
<item>
<title>{TITLE}</title><link>http://127.0.0.1:{PORT}/posts/{TOKEN}</link><guid isPermaLink="false">smoke-{TOKEN}</guid>
<pubDate>{now}</pubDate><description>A synthetic article for the fresh-install smoketest.</description>
</item>
</channel></rss>
""".encode()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        if self.path != "/feed.xml":
            self.send_error(404)
            return
        body = rss()
        with lock:
            feed_hits.append(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "application/rss+xml; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        if not self.path.startswith("/hook/"):
            self.send_error(404)
            return
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {"_raw": raw.decode(errors="replace")}
        with lock:
            posts.append(payload)
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args) -> None:  # quiet
        pass


def fail(reason: str) -> None:
    print(f"SMOKE-FAIL {reason}", flush=True)
    sys.exit(1)


def cli(*args: str) -> tuple[int, str]:
    env = dict(os.environ, NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost")
    r = subprocess.run([sys.executable, "-m", "sounding", *args], capture_output=True, text=True,
                       stdin=subprocess.DEVNULL, env=env, timeout=300)
    out = r.stdout + r.stderr
    print(f"$ sounding {' '.join(args)}  (exit {r.returncode})", flush=True)
    for line in out.splitlines()[:12]:
        print(f"    {line}", flush=True)
    return r.returncode, out


def n_posts() -> int:
    with lock:
        return len(posts)


def main() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    # 1. Fetch the synthetic feed.
    rc, out = cli("fetch", "--once")
    if rc != 0:
        fail("fetch --once exited non-zero")
    if not feed_hits:
        fail("the synthetic feed was never requested")

    # 2. The digest period ends at the latest schedule time (`* * * * *`): wait for the next minute so the item
    #    fetched above falls inside the period the digest builds.
    time.sleep(60 - time.time() % 60 + 3)

    rc, out = cli("digest", "--once")
    m = re.search(r"digest (\d+) \(created\)", out)
    if rc != 0 or not m:
        fail("digest --once did not create a digest")
    digest_id = int(m.group(1))
    items = re.search(r"'items': (\d+)", out)
    if not items or int(items.group(1)) < 1:
        fail("the synthetic item is not in the digest")
    if "webhook=sent" not in out:
        fail("first digest --once did not report webhook=sent")
    time.sleep(1)
    if n_posts() != 1:
        fail(f"expected 1 webhook POST after the first digest, got {n_posts()}")
    text = posts[0].get("content") or posts[0].get("text") or ""
    if f"/digests/{digest_id}" not in text or "related articles: 1" not in text:
        fail("the webhook message lacks the digest link or the article count")

    # 3. Run again: same period, rebuilt in place, nothing sent.
    rc, out = cli("digest", "--once")
    if rc != 0 or f"digest {digest_id} (rebuilt)" not in out or "webhook=already_sent" not in out:
        fail("second digest --once did not rebuild the same digest with webhook=already_sent")
    rc, out = cli("deliver", "--digest", str(digest_id), "--channel", "webhook")
    if rc != 0 or "already_sent" not in out:
        fail("deliver without --force did not report already_sent")
    time.sleep(2)
    if n_posts() != 1:
        fail(f"expected still 1 webhook POST after the reruns, got {n_posts()}")

    server.shutdown()
    print("SMOKE-RESULT " + json.dumps({
        "digest_id": digest_id, "items": int(items.group(1)), "feed_requests": len(feed_hits),
        "webhook_posts": n_posts(),
    }), flush=True)


if __name__ == "__main__":
    main()
