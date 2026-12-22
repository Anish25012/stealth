"""Loopback-only form fixtures. No external resources or access logs."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import TracebackType
from typing import Self
from urllib.parse import parse_qs

EXTRA = {
    "robot": '<div class="g-recaptcha"><iframe src="/challenge"></iframe></div>',
    "id": "<input type=file required name=identity>",
    "marketing": "<label><input type=checkbox required>Send me offers</label>",
    "changed": "<label>Orbit<input required></label><button>Send</button>",
    "account": "<input type=password name=password required>",
    "details": "<label>Phone<input name=phone></label><label>Address<input name=address></label>",
}


class FormsSite:
    def __init__(self, page: str = "plain") -> None:
        self.page = page
        self.posts: list[dict[str, list[str]]] = []
        self.clicks = 0
        site = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                pass

            def reply(self, html: str) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(html.encode("utf-8"))

            def do_GET(self) -> None:
                if self.path == "/challenge":
                    self.reply("""<button onclick="fetch('/click')">I'm not a robot</button>""")
                elif self.path == "/click":
                    site.clicks += 1
                    self.reply("OK")
                elif site.page == "redirect":
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:1/elsewhere")
                    self.end_headers()
                else:
                    action = "http://127.0.0.1:1/post" if site.page == "outside" else "/submit"
                    self.reply(f"""<!doctype html><form action="{action}" method="post">
                    <label>Full name<input name=name required></label>
                    <label>Email<input type=email name=email required></label>
                    <label>Request type<select name=request required>
                    <option value="">Choose</option><option value="delete">Erasure</option>
                    </select></label>
                    <label>Message<textarea name=message required></textarea></label>
                    <label><input name=confirm type=checkbox required>
                    I confirm the information is accurate</label>
                    {EXTRA.get(site.page, "")}
                    <button>Submit request</button></form>""")

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                site.posts.append(parse_qs(body.decode("utf-8"), keep_blank_values=True))
                self.reply(
                    "An error occurred."
                    if site.page == "error"
                    else "Thank you, your request has been received"
                )

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)

    def __enter__(self) -> Self:
        self.thread.start()
        return self

    def __exit__(
        self, typ: type[BaseException] | None, value: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
