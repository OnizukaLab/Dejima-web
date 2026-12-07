"""Local mock web applications for E2E tests (anonymised, synthetic data only).

They implement the *assumed* UI procedures that the view definitions encode
(the real CLE/KOAN UIs have not been surveyed yet). Test-only fault injection:

* ``state.drop_next_create``: create the item but drop the HTTP response
* ``state.grades_drop_page``: page number of the gradebook that comes back empty
"""
from __future__ import annotations

import hashlib
import html
import threading
from dataclasses import dataclass, field
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse


@dataclass
class Material:
    id: str
    title: str
    filename: str
    sha256: str
    visibility: str = "hidden"


@dataclass
class MockState:
    course: str = "_T1"
    materials: dict = field(default_factory=dict)
    next_id: int = 100
    drop_next_create: bool = False
    ignore_file_replacement: bool = False
    creates: int = 0
    # gradebook: student -> {assessment: (status, score)}
    grades: dict = field(default_factory=dict)
    grades_page_size: int = 3
    grades_drop_page: int | None = None
    # koan: student -> {"grade": str, "status": unregistered|draft|confirmed}
    koan_scope: str = "TEST-SCOPE-2026"
    koan: dict = field(default_factory=dict)
    koan_finalize_pressed: int = 0
    koan_saves: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def add_material(self, title, filename, data: bytes):
        self.next_id += 1
        mid = f"_{self.next_id}_1"
        self.materials[mid] = Material(mid, title, filename, hashlib.sha256(data).hexdigest())
        return mid


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{title}</title></head>
<body><main>{body}</main></body></html>"""


def _e(s) -> str:
    return html.escape(str(s), quote=True)


class Handler(BaseHTTPRequestHandler):
    state: MockState = None  # set per server

    def log_message(self, *a):  # quiet
        pass

    def _send(self, body: str, status=200, title="mock"):
        data = PAGE.format(title=title, body=body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, loc):
        self.send_response(303)
        self.send_header("Location", loc)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n)

    def _multipart(self) -> dict:
        raw = self._body()
        msg = BytesParser(policy=HTTP).parsebytes(
            b"Content-Type: " + self.headers["Content-Type"].encode() + b"\r\n\r\n" + raw
        )
        out = {}
        for part in msg.iter_parts():
            name = part.get_param("name", header="content-disposition")
            out[name] = (part.get_filename(), part.get_payload(decode=True) or b"")
        return out

    # ------------------------------------------------------------ routing
    def do_GET(self):
        u = urlparse(self.path)
        parts = [p for p in u.path.split("/") if p]
        q = parse_qs(u.query)
        s = self.state
        if parts[:2] == ["ultra", "courses"] and len(parts) >= 4 and parts[2] == s.course:
            if parts[3] == "outline" and len(parts) == 4:
                return self._outline()
            if parts[3] == "outline" and parts[4:] == ["new"]:
                return self._form(None)
            if parts[3] == "outline" and len(parts) == 6 and parts[5] == "edit" and parts[4] in s.materials:
                return self._form(s.materials[parts[4]])
            if parts[3] == "grades":
                return self._grades(int(q.get("page", ["1"])[0]))
        if parts == ["koan", "grades"]:
            return self._koan(saved="saved" in q)
        self._send("<h1>Not found</h1>", 404)

    def do_POST(self):
        u = urlparse(self.path)
        parts = [p for p in u.path.split("/") if p]
        s = self.state
        if parts[:3] == ["ultra", "courses", s.course] and parts[3] == "outline":
            form = self._multipart()
            title = form.get("title", (None, b""))[1].decode("utf-8").strip()
            fname, data = form.get("file", (None, b""))
            with s.lock:
                if parts[4:] == ["new"]:
                    if not title or not fname:
                        return self._send("<p role='alert'>title and file required</p>", 400)
                    s.add_material(title, fname, data)
                    s.creates += 1
                    if s.drop_next_create:
                        s.drop_next_create = False
                        self.close_connection = True
                        self.connection.close()  # response lost after the side effect
                        return
                elif len(parts) == 6 and parts[5] == "edit" and parts[4] in s.materials:
                    m = s.materials[parts[4]]
                    if title:
                        m.title = title
                    if fname and not s.ignore_file_replacement:
                        m.filename = fname
                        m.sha256 = hashlib.sha256(data).hexdigest()
                else:
                    return self._send("not found", 404)
            return self._redirect(f"/ultra/courses/{s.course}/outline")
        if parts == ["koan", "grades"]:
            form = parse_qs(self._body().decode("utf-8"), keep_blank_values=True)
            action = form.get("action", [""])[0]
            with s.lock:
                if action == "finalize":
                    s.koan_finalize_pressed += 1
                    for r in s.koan.values():
                        r["status"] = "confirmed"
                elif action == "save":
                    s.koan_saves += 1
                    for sid, r in s.koan.items():
                        if r["status"] == "confirmed":
                            continue
                        v = form.get(f"g_{sid}", [None])[0]
                        if v is None:
                            continue
                        v = v.strip()
                        r["grade"] = v
                        if v and r["status"] == "unregistered":
                            r["status"] = "draft"
            return self._redirect("/koan/grades?saved=1")
        self._send("not found", 404)

    # ------------------------------------------------------------ pages
    def _outline(self):
        s = self.state
        items = "".join(
            f'<li data-dejima="content-item" data-content-id="{_e(m.id)}">'
            f'<span data-dejima="title">{_e(m.title)}</span> '
            f'<span data-dejima="file">{_e(m.filename)}</span> '
            f'<a role="button" aria-label="Edit {_e(m.id)}" href="/ultra/courses/{s.course}/outline/{m.id}/edit">Edit</a></li>'
            for m in s.materials.values()
        )
        body = (
            f"<h1>Course {_e(s.course)}</h1>"
            f'<a role="button" href="/ultra/courses/{s.course}/outline/new">Add content</a>'
            f'<section data-dejima="content-list"><h2>Course content</h2><ul>{items}</ul></section>'
        )
        self._send(body, title="outline")

    def _form(self, m: Material | None):
        file_label = "File" if m is None else "Replace file"
        body = (
            f"<h1>{'New content' if m is None else 'Edit ' + _e(m.id)}</h1>"
            '<form method="post" enctype="multipart/form-data">'
            f'<label>{file_label} <input type="file" name="file"></label>'
            f'<label>Title <input name="title" value="{_e(m.title) if m else ""}"></label>'
            '<button type="submit">Save</button></form>'
        )
        self._send(body, title="form")

    def _grades(self, page: int):
        s = self.state
        sids = sorted(s.grades)
        n = s.grades_page_size
        chunk = sids[(page - 1) * n: page * n]
        if s.grades_drop_page == page:
            chunk = []
        rows = ""
        for sid in chunk:
            cells = ""
            for a in ("A1", "A2"):
                st, sc = s.grades[sid].get(a, ("not_submitted", None))
                cells += f'<td data-assessment-id="{a}" data-status="{st}">{"" if sc is None else _e(sc)}</td>'
            rows += f'<tr data-dejima="student-row" data-student-id="{_e(sid)}"><td>{_e(sid)}</td>{cells}</tr>'
        more = page * n < len(sids)
        nxt = f'<a href="?page={page + 1}">Next</a>' if more else ""
        body = (
            f"<h1>Gradebook {_e(s.course)}</h1>"
            f'<p data-dejima="student-count">Students: {len(sids)}</p>'
            f'<table data-dejima="gradebook"><tr><th>ID</th><th>A1</th><th>A2</th></tr>{rows}</table>{nxt}'
        )
        self._send(body, title="grades")

    def _koan(self, saved=False):
        s = self.state
        rows = ""
        for sid, r in sorted(s.koan.items()):
            dis = " disabled" if r["status"] == "confirmed" else ""
            rows += (
                f'<tr data-dejima="grade-row" data-student-id="{_e(sid)}"><td>{_e(sid)}</td>'
                f'<td><input name="g_{_e(sid)}" aria-label="Grade {_e(sid)}" value="{_e(r["grade"])}"{dis}></td>'
                f'<td data-dejima="status">{_e(r["status"])}</td></tr>'
            )
        note = '<p role="status">Saved as draft</p>' if saved else ""
        body = (
            f'<div data-testid="course-scope">{_e(s.koan_scope)}</div>{note}'
            f'<form method="post"><table>{rows}</table>'
            '<button type="submit" name="action" value="save">Save draft</button>'
            '<button type="submit" name="action" value="finalize">Finalize</button></form>'
        )
        self._send(body, title="koan")


class MockServer:
    def __init__(self, state: MockState | None = None):
        self.state = state or MockState()
        handler = type("H", (Handler,), {"state": self.state})
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
