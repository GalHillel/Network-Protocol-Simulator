"""The local web server behind the visual lab.

It listens on loopback and answers only pages that it served itself: the Host and
Origin headers are checked, so another website open in the same browser cannot
drive the lab.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import queue
import re
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

from .. import __version__
from ..files import NameRefused, check_name
from ..impairment import PROFILES
from ..inspect import explain
from ..lab import SCENARIOS, Plan, Run, perform
from ..lab.experiment import workspace
from ..lab.export import export
from ..lab.samples import PICTURE
from ..lab.services import Services
from ..trace import Event

log = logging.getLogger("netlab.web")

STATIC = Path(__file__).parent / "static"
MAX_UPLOAD = 2 * 1024 * 1024
MAX_IMPORT = 64 * 1024 * 1024
MAX_RUNS = 40
_PREVIEW = 256 * 1024  # files up to this size are drawn while they arrive
_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".woff2": "font/woff2",
    ".json": "application/json",
    ".csv": "text/csv; charset=utf-8",
    ".pcapng": "application/octet-stream",
}
_RUN_ID = re.compile(r"[0-9a-f-]{1,40}")


class Problem(Exception):
    """An answer other than 200."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class Lab:
    """The state behind the page: runs, services and everyone who watches."""

    def __init__(self, home: Path | None = None) -> None:
        self._folder = workspace()
        self.shared = Path(self._folder.name)
        self.saved = (home or Path(os.environ.get("NETLAB_HOME", Path.home() / ".netlab"))) / "runs"
        self.services = Services(self.shared)
        self._lock = threading.Lock()
        self._one_at_a_time = threading.Lock()  # runs must not compete for the processor
        self._runs: dict[str, Run] = {}
        self._cancel: dict[str, threading.Event] = {}
        self._threads: list[threading.Thread] = []
        self._watchers: set[queue.Queue[dict[str, Any]]] = set()
        self._stop_listening = self.services.trace.listen(
            lambda event: self._tell({"type": "service", "event": event.to_dict()})
        )

    def close(self) -> None:
        with self._lock:
            for cancel in self._cancel.values():
                cancel.set()
            threads = list(self._threads)
        for thread in threads:
            thread.join(5)
        self._stop_listening()
        self.services.stop_all()
        self._folder.cleanup()

    # -- watchers --------------------------------------------------------------

    def watch(self) -> queue.Queue[dict[str, Any]]:
        line: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=100_000)
        with self._lock:
            self._watchers.add(line)
        return line

    def unwatch(self, line: queue.Queue[dict[str, Any]]) -> None:
        with self._lock:
            self._watchers.discard(line)

    def _tell(self, message: dict[str, Any]) -> None:
        for line in list(self._watchers):
            try:
                line.put_nowait(message)
            except queue.Full:  # a page that does not read must not slow down a run
                pass

    # -- runs ------------------------------------------------------------------

    def start(self, plan: Plan) -> Run:
        size = self._file(plan.file).stat().st_size
        run, cancel = Run(plan), threading.Event()
        preview = size <= _PREVIEW
        run.trace.listen(
            lambda event: self._tell(
                {"type": "event", "run": run.id, "event": wire(event, preview)}
            )
        )
        thread = threading.Thread(target=self._perform, args=(run, cancel), daemon=True)
        with self._lock:
            if sum(r.status == "running" for r in self._runs.values()) >= 8:
                raise Problem(429, "Eight experiments are already waiting")
            self._runs[run.id] = run
            self._cancel[run.id] = cancel
            self._threads = [t for t in self._threads if t.is_alive()] + [thread]
            self._forget()
        self._tell({"type": "run", "run": run.brief()})
        thread.start()
        return run

    def _perform(self, run: Run, cancel: threading.Event) -> None:
        with self._one_at_a_time:
            run.trace.restart()
            run.started_at = run.trace.started_at
            try:
                perform(run, self.shared, cancel=cancel)
            except Exception as error:
                log.exception("the run failed")
                run.status, run.error = "failed", f"unexpected error: {error}"
        with self._lock:
            self._cancel.pop(run.id, None)
        self._tell({"type": "run", "run": run.brief()})

    def _forget(self) -> None:
        finished = [key for key, run in self._runs.items() if run.status != "running"]
        for key in finished[: max(0, len(self._runs) - MAX_RUNS)]:
            del self._runs[key]

    def run(self, key: str) -> Run:
        with self._lock:
            if key not in self._runs:
                raise Problem(404, "This run is no longer in memory")
            return self._runs[key]

    def runs(self) -> list[dict[str, Any]]:
        with self._lock:
            return [run.brief() for run in self._runs.values()]

    def cancel(self, key: str) -> None:
        self.run(key)
        with self._lock:
            if key in self._cancel:
                self._cancel[key].set()

    def add(self, run: Run) -> Run:
        with self._lock:
            self._runs[run.id] = run
            self._forget()
        self._tell({"type": "run", "run": run.brief()})
        return run

    def remove(self, key: str) -> None:
        if self.run(key).status == "running":
            raise Problem(409, "Stop the run first")
        with self._lock:
            self._runs.pop(key, None)

    # -- files and saved runs ----------------------------------------------------

    def _file(self, name: str) -> Path:
        try:
            path = self.shared / check_name(name)
        except NameRefused as error:
            raise Problem(400, str(error)) from None
        if not path.is_file():
            raise Problem(404, "There is no such file in the lab")
        return path

    def upload(self, name: str, data: bytes) -> None:
        try:
            path = self.shared / check_name(name)
        except NameRefused as error:
            raise Problem(400, str(error)) from None
        if name.casefold() == PICTURE:  # one file on Windows and macOS
            raise Problem(409, "This name belongs to the sample picture")
        path.write_bytes(data)

    def files(self) -> list[dict[str, Any]]:
        return [{"name": p.name, "size": p.stat().st_size} for p in sorted(self.shared.iterdir())]

    def save(self, key: str) -> str:
        run = self.run(key)
        if run.status == "running":
            raise Problem(409, "Wait until the run ends")
        self.saved.mkdir(parents=True, exist_ok=True)
        name = f"{time.strftime('%Y%m%d-%H%M%S', time.localtime(run.started_at))}-{run.id}"
        (self.saved / f"{name}.json").write_text(run.to_json(), encoding="utf-8")
        return name

    def saved_runs(self) -> list[dict[str, Any]]:
        if not self.saved.is_dir():
            return []
        paths = sorted(self.saved.glob("*.json"), reverse=True)[:200]
        return [{"name": path.stem, "size": path.stat().st_size} for path in paths]

    def saved_path(self, name: str) -> Path:
        if not _RUN_ID.fullmatch(name):
            raise Problem(400, "This is not the name of a saved run")
        path = self.saved / f"{name}.json"
        if not path.is_file():
            raise Problem(404, "This saved run is gone")
        return path


def _is_file_data(event: Event) -> bool:
    return event.source == "client" and event.kind in ("deliver", "receive")


def wire(event: Event, preview: bool) -> dict[str, Any]:
    """An event for the page. Pieces of a small file come with their bytes."""
    item = event.to_dict()
    if preview and event.raw and _is_file_data(event):
        item["bytes"] = base64.b64encode(event.raw).decode("ascii")
    item["packet"] = event.raw is not None and event.source == "link"
    return item


class Handler(BaseHTTPRequestHandler):
    server: LabServer
    protocol_version = "HTTP/1.1"
    server_version = "netlab"
    sys_version = ""
    timeout = 30

    def log_message(self, format: str, *args: Any) -> None:
        log.debug(format, *args)

    def do_GET(self) -> None:
        self._answer(self._get)

    def do_POST(self) -> None:
        self._answer(self._post)

    def do_DELETE(self) -> None:
        self._answer(self._delete)

    # -- plumbing ----------------------------------------------------------------

    def _answer(self, function: Any) -> None:
        self._unread = self.command == "POST"
        try:
            if self.headers.get("Host", "") not in self.server.hosts:
                raise Problem(403, "This address is not the lab")
            if self.command != "GET" and self.headers.get("Origin") not in self.server.origins:
                raise Problem(403, "Only the lab's own page may do this")
            function(unquote(urlsplit(self.path).path))
        except Problem as problem:
            self._json({"error": str(problem)}, problem.status)
        except ValueError as error:
            self._json({"error": str(error)}, 400)
        except (ConnectionError, TimeoutError):
            self.close_connection = True
        except Exception:
            log.exception("a request failed")
            self._json({"error": "The lab had an internal error. See the terminal."}, 500)

    def _send(self, data: bytes, kind: str, status: int = 200, **headers: str) -> None:
        if self._unread:
            # Closing with unread data would reset the connection, and the browser
            # would report that instead of our answer.
            length = self.headers.get("Content-Length", "")
            if length.isdigit() and int(length) <= 64 * 1024:
                self.rfile.read(int(length))
            self._unread = False
        if status >= 400:
            self.close_connection = True
        self.send_response(status, HTTPStatus(status).phrase)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'self'; style-src 'self'; font-src 'self'; "
            "img-src 'self' blob: data:; connect-src 'self'; base-uri 'none'; "
            "form-action 'none'; frame-ancestors 'none'",
        )
        if self.close_connection:
            self.send_header("Connection", "close")
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(data)

    def _json(self, item: Any, status: int = 200) -> None:
        data = json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send(data, "application/json", status)

    def _body(self, limit: int) -> bytes:
        length = self.headers.get("Content-Length", "")
        if not length.isdigit():
            raise Problem(411, "The length is missing")
        if int(length) > limit:
            raise Problem(413, f"The limit is {limit // 1024 // 1024} MB")
        self._unread = False
        return self.rfile.read(int(length))

    def _item(self) -> dict[str, Any]:
        try:
            item = json.loads(self._body(64 * 1024) or b"{}")
        except json.JSONDecodeError:
            raise Problem(400, "The request is not JSON") from None
        if not isinstance(item, dict):
            raise Problem(400, "The request is not an object")
        return item

    # -- routes --------------------------------------------------------------------

    def _get(self, path: str) -> None:
        lab = self.server.lab
        parts = path.strip("/").split("/")
        if parts[0] != "api":
            self._static(path)
        elif parts == ["api", "state"]:
            self._json(
                {
                    "version": __version__,
                    "profiles": {key: p.to_dict() for key, p in PROFILES.items()},
                    "scenarios": [s.to_dict() for s in SCENARIOS],
                    "files": lab.files(),
                    "picture": PICTURE,
                    "runs": lab.runs(),
                    "saved": lab.saved_runs(),
                    **lab.services.state(),
                }
            )
        elif parts == ["api", "services"]:
            self._json(lab.services.state())
        elif parts == ["api", "services", "events"]:
            self._json([event.to_dict() for event in lab.services.trace.events()[-400:]])
        elif parts[:3] == ["api", "services", "packet"] and len(parts) == 4:
            self._json(explain(_event(lab.services.trace.events(), parts[3])))
        elif parts == ["api", "stream"]:
            self._stream()
        elif parts == ["api", "saved"]:
            self._json(lab.saved_runs())
        elif parts[:2] == ["api", "runs"] and len(parts) == 3:
            run = lab.run(parts[2])
            events = run.trace.events()
            size = sum(len(e.raw or b"") for e in events if _is_file_data(e))
            self._json({**run.brief(), "events": [wire(e, size <= _PREVIEW) for e in events]})
        elif parts[:2] == ["api", "runs"] and len(parts) == 5 and parts[3] == "packets":
            self._json(explain(_event(lab.run(parts[2]).trace.events(), parts[4])))
        elif parts[:2] == ["api", "runs"] and len(parts) == 4 and parts[3] == "export":
            self._export(lab.run(parts[2]))
        else:
            raise Problem(404, "Not found")

    def _post(self, path: str) -> None:
        lab = self.server.lab
        parts = path.strip("/").split("/")
        if parts == ["api", "runs"]:
            try:
                plan = Plan.from_dict(self._item())
            except (TypeError, KeyError) as error:
                raise Problem(400, f"The experiment is not valid: {error}") from None
            self._json(lab.start(plan).brief())
        elif parts == ["api", "import"]:
            text = self._body(MAX_IMPORT).decode("utf-8", "replace")
            self._json(lab.add(Run.from_json(text)).brief())
        elif parts[:2] == ["api", "files"] and len(parts) == 3:
            lab.upload(parts[2], self._body(MAX_UPLOAD))
            self._json(lab.files())
        elif parts[:2] == ["api", "saved"] and len(parts) == 3:
            text = lab.saved_path(parts[2]).read_text(encoding="utf-8")
            self._json(lab.add(Run.from_json(text)).brief())
        elif parts[:2] == ["api", "runs"] and len(parts) == 4 and parts[3] in ("cancel", "save"):
            if parts[3] == "cancel":
                lab.cancel(parts[2])
                self._json({})
            else:
                self._json({"name": lab.save(parts[2])})
        elif parts == ["api", "dns"]:
            item = self._item()
            answer = lab.services.ask_dns(str(item.get("name", "")), str(item.get("type", "A")))
            self._json(answer)
        elif parts == ["api", "dhcp"]:
            item = self._item()
            self._json(lab.services.dhcp(str(item.get("action")), int(item.get("client", 0))))
        elif parts == ["api", "services", "profile"]:
            key = self._item().get("profile")
            if key not in PROFILES:
                raise Problem(400, "There is no such profile")
            lab.services.set_profile(PROFILES[key])
            self._json(lab.services.state())
        elif parts[:2] == ["api", "services"] and len(parts) == 4:
            if parts[3] == "start":
                lab.services.start(parts[2])
            elif parts[3] == "stop":
                lab.services.stop(parts[2])
            else:
                raise Problem(404, "Not found")
            self._json(lab.services.state())
        else:
            raise Problem(404, "Not found")

    def _delete(self, path: str) -> None:
        lab = self.server.lab
        parts = path.strip("/").split("/")
        if parts[:2] == ["api", "runs"] and len(parts) == 3:
            lab.remove(parts[2])
        elif parts[:2] == ["api", "saved"] and len(parts) == 3:
            lab.saved_path(parts[2]).unlink()
        else:
            raise Problem(404, "Not found")
        self._json({})

    def _static(self, path: str) -> None:
        name = "index.html" if path == "/" else path.lstrip("/")
        file = (STATIC / name).resolve()
        if not file.is_relative_to(STATIC.resolve()) or not file.is_file():
            raise Problem(404, "Not found")
        self._send(file.read_bytes(), _TYPES.get(file.suffix, "application/octet-stream"))

    def _export(self, run: Run) -> None:
        suffix = "." + parse_qs(urlsplit(self.path).query).get("as", ["json"])[0]
        data = export(run, suffix)
        name = quote(f"netlab-{run.id}{suffix}")
        self._send(data, _TYPES[suffix], Content_Disposition=f'attachment; filename="{name}"')

    def _stream(self) -> None:
        """Server-sent events: everything that happens, in small batches."""
        line = self.server.lab.watch()
        self.close_connection = True
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b": ready\n\n")
            while not self.server.stopping.is_set():
                batch = []
                try:
                    batch.append(line.get(timeout=0.5))
                    time.sleep(0.03)  # let a few more arrive, so the page wakes less often
                    while len(batch) < 2000:
                        batch.append(line.get_nowait())
                except queue.Empty:
                    pass
                if batch:
                    data = json.dumps(batch, ensure_ascii=False, separators=(",", ":"))
                    self.wfile.write(f"data: {data}\n\n".encode())
                else:
                    self.wfile.write(b": still here\n\n")
        finally:
            self.server.lab.unwatch(line)


def _event(events: list[Event], key: str) -> Event:
    for event in events:
        if str(event.id) == key and event.raw is not None:
            return event
    raise Problem(404, "This packet is no longer recorded")


class LabServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"  # on Windows this would share a taken port

    def __init__(self, port: int, lab: Lab) -> None:
        super().__init__(("127.0.0.1", port), Handler)
        self.lab = lab
        self.stopping = threading.Event()
        actual = self.server_address[1]
        self.hosts = {f"127.0.0.1:{actual}", f"localhost:{actual}"}
        self.origins = {f"http://{host}" for host in self.hosts}

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/"


def serve(port: int = 8600, *, open_browser: bool = True) -> int:
    lab = Lab()
    try:
        try:
            server = LabServer(port, lab)
        except OSError:
            if port == 0:
                raise
            server = LabServer(0, lab)
            print(f"Port {port} is in use, so another one was chosen.")
        lab.services.start_all()
        print(
            f"The lab is open at {server.url} on this computer only. Stop with Ctrl+C.", flush=True
        )
        if open_browser:
            webbrowser.open(server.url)
        try:
            server.serve_forever(poll_interval=0.2)
        except KeyboardInterrupt:
            print("\nStopping.")
        finally:
            server.stopping.set()
            server.server_close()
    finally:
        lab.close()
    return 0
