"""Mock CLE (Ultra) / KOAN pages that reproduce the *surveyed* structures (docs/ui-discovery.md).

Synthetic data only: student ids look like ``00X00001``, names are ``Dummy Person <n>``.
What is emulated: outline with "load more", late-rendering Ultra Documents with file blocks,
a vertically virtualised gradebook grid (only ~8 rows in the DOM), the KOAN portal menu that
loads the grade-entry flow into an iframe.

Write side (CLE documents): the *surveyed* creation path (outline "+" -> 作成 -> ドキュメント creates a
hidden, empty document at once; title edit; file upload through a file chooser; file options dialog;
visibility combobox; save). Replacing a file of an existing document is NOT surveyed: the mock's edit /
file-menu / replace UI is a hypothesis used to test the update path of the engine, nothing more.
"""
from __future__ import annotations

import hashlib
import html
import json
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse


def _e(s) -> str:
    return html.escape(str(s), quote=True)


@dataclass
class RealState:
    course: str = "_9001_1"
    # outline: (content_id, kind, title, visibility); kind: document | folder | assessment
    outline: list = field(default_factory=list)
    # document_id -> [(block_id, filename)]
    documents: dict = field(default_factory=dict)
    page_size: int = 5  # outline items shown before "load more"
    doc_render_delay_ms: int = 300
    # realistic timing: "load more" appears late and is hidden while a batch loads;
    # file blocks are added one by one after the document panel (edit button) is shown
    stagger: bool = False
    # an "add content" button laid over the load button (as observed after login); clicking it opens a menu
    overlay: bool = False
    conditional: set = field(default_factory=set)  # items with release conditions (extra link)
    overlay_clicks: int = 0
    # gradebook
    columns: list = field(default_factory=list)  # [(col_pk, title)]
    max_points: dict = field(default_factory=dict)  # col_pk -> 最高点 (maximum points; gradable-item list); default 10
    students: list = field(default_factory=list)  # [(user_pk, student_id, name)]
    cells: dict = field(default_factory=dict)  # (user_pk, col_pk) -> (score_text, icon_label or None)
    drop_cell: tuple | None = None  # (user_pk, col_pk) not rendered (fault)
    # koan
    koan_year: str = "2026"
    koan_code: str = "000001"
    koan_rows: list = field(default_factory=list)  # [(student_id, name, grade, saved, finalized, disabled)]
    koan_display: str = "9999"
    # write side, as surveyed 2026-12-07: "保存・登録内容チェック画面へ" (go to the check screen) -> check screen with the radio
    # registrationMethod (1 一時保存 = temporary save, default / 7 確定 = finalize) and one button "上記内容で一時保存または確定". The
    # confirmation after it is NOT observed: the mock asks koan_confirm (None = no dialog)
    koan_pending: dict = field(default_factory=dict)
    koan_saves: int = 0
    koan_finalize_pressed: int = 0
    koan_confirm: str | None = "成績を一時保存します。よろしいですか？"
    koan_default_method: str = "1"
    sso: str | None = None  # None | "bounce" (IdP redirects back) | "stuck" (IdP shows a login form)
    port: int = 0
    require_login: bool = False  # CLE pages redirect to "/?new_loc=..." without the session cookie
    # sign-in page with an SSO button -> identity provider form on the "localhost" origin (dummy account)
    login_form: bool = False
    login_user: str = "u00000x"
    login_password: str = "dummy-Pass-0"
    login_mfa: bool = False          # after a correct password the IdP asks for a one-time code
    login_lookalike: bool = False    # the SSO button leads to a look-alike form on the CLE origin
    idp_session: bool = False        # the IdP still has a session: it redirects back without a form
    login_posts: int = 0
    typed: int = 0                   # input events on the look-alike form
    # CLE document editor (write side)
    next_doc: int = 900
    file_sha: dict = field(default_factory=dict)   # block_id -> sha256 of the uploaded bytes
    uploads: int = 0                               # file uploads received (to count re-uploads)
    created_docs: list = field(default_factory=list)
    unsaved: set = field(default_factory=set)       # created, never saved: opens in the editor directly
    staged: dict = field(default_factory=dict)      # upload token -> sha256 (attached to a block at save)
    saves: int = 0


def default_state(n_students=30) -> RealState:
    st = RealState()
    st.outline = [("_100_1", "document", "ご案内", "VISIBLE")]
    for i in range(1, 5):
        st.outline.append((f"_2{i:02d}_1", "document", f"第{i}回 講義資料", "VISIBLE"))
        st.outline.append((f"_3{i:02d}_1", "assessment", f"第{i}回 演習課題", "VISIBLE"))
    st.outline.append(("_400_1", "folder", "第1回 講義資料（講義映像配信）", "PARTIALLY_VISIBLE"))
    st.documents = {
        "_201_1": [("bbml-editor-id_aaaa-1", "第1回：1-2章.pdf")],
        "_202_1": [("bbml-editor-id_aaaa-2", "第2回：2-3章.pdf")],
        "_203_1": [],
        "_204_1": [("bbml-editor-id_aaaa-4", "第4回：4章.pdf"), ("bbml-editor-id_aaaa-5", "extra.pdf")],
        "_100_1": [],
    }
    st.columns = [(f"_7{j}_1", f"第{j}回 演習課題") for j in range(1, 4)]
    for n in range(1, n_students + 1):
        upk = f"_5{n:03d}_1"
        st.students.append((upk, f"00X{n:05d}", f"Dummy Person {n}"))
        for j, (cpk, _) in enumerate(st.columns, 1):
            st.cells[(upk, cpk)] = (str((n + j) % 10), f"Dummy Person {n} の提出物 採点済")
    return st


GRID_JS = r"""
const DATA = __DATA__;
const ROW_H = 30, VIEW = 8;
function cell(s, c) {
  const k = s.pk + '|' + c.pk; const v = DATA.cells[k];
  if (v === undefined) return '';
  const icon = v[1] ? `<span class="icon" aria-label="${v[1]}"></span>` : '';
  return `<td data-testid="course.grade.gradebook.gridview.tableDataCell.${c.pk}-${s.pk}" data-cell-id="${c.pk}-${s.pk}">`
    + `<button id="gradebook-grid-view-cell-button-${s.pk}-${c.pk}" aria-label="${s.name} ${c.title}">`
    + `<div>${v[0]}</div><div>選択して詳細パネルを開く</div></button>${icon}</td>`;
}
function render() {
  const box = document.getElementById('scroller');
  const first = Math.floor(box.scrollTop / ROW_H);
  const last = Math.min(DATA.students.length, first + VIEW + 1);
  let h = `<tr style="height:${first * ROW_H}px"></tr>`;
  for (let i = first; i < last; i++) {
    const s = DATA.students[i];
    h += `<tr data-row-index="${i}" aria-rowindex="${i + 2}" style="height:${ROW_H}px">`
      + `<td data-testid="course.grade.gradebook.gridview.tableDataCell.students-${s.pk}" data-cell-id="students-${s.pk}">${s.name}</td>`
      + `<td data-testid="course.grade.gradebook.gridview.tableDataCell.studentsId-${s.pk}"><span title="${s.sid}">${s.sid}</span></td>`
      + DATA.columns.map(c => cell(s, c)).join('') + '</tr>';
  }
  h += `<tr style="height:${(DATA.students.length - last) * ROW_H}px"></tr>`;
  document.getElementById('body').innerHTML = h;
}
document.getElementById('scroller').addEventListener('scroll', render);
render();
"""


class Handler(BaseHTTPRequestHandler):
    st: RealState = None

    def log_message(self, *a):
        pass

    def _send(self, body, status=200, script=""):
        data = (f'<!doctype html><html><head><meta charset="utf-8"><title>mock</title></head>'
                f"<body>{body}<script>{script}</script></body></html>").encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        st = self.st
        base = f"/ultra/courses/{st.course}"
        if st.require_login and u.path.startswith("/ultra/") and "mocksession=1" not in self.headers.get("Cookie", ""):
            self.send_response(302)
            self.send_header("Location", "/?new_loc=" + quote(u.path, safe=""))
            self.end_headers()
            return
        if u.path == "/" and "new_loc" in q and st.login_form:  # CLE-like sign-in page
            idp = (f"http://127.0.0.1:{st.port}" if st.login_lookalike else f"http://localhost:{st.port}")
            dest = idp + "/idp/sso_redirect?back=" + quote(q["new_loc"][0], safe="")
            return self._send('<form action="/webapps/login/" method="post"><input type="button" id="loginsaml" value="SSO"'
                              f' onclick="location.href={html.escape(json.dumps(dest))}">'
                              '<div style="display:none"><input id="user_id"><input type="password" id="password"></div></form>')
        if u.path == "/idp/sso_redirect":
            back = q.get("back", ["/"])[0]
            if st.idp_session and not st.login_lookalike:
                return self._redirect(f"http://127.0.0.1:{st.port}/_session?back=" + quote(back, safe=""))
            return self._send(self._idp_form(back))
        if u.path == "/_session":
            self.send_response(302)
            self.send_header("Set-Cookie", "mocksession=1; Path=/")
            self.send_header("Location", q.get("back", ["/"])[0])
            self.end_headers()
            return
        if u.path == "/_typed":
            st.typed += 1
            return self._send("")
        if u.path == "/" and "new_loc" in q:  # login page; the "user" logs in after 1.5 s
            return self._send("<form><input name=user><input type=password name=pw></form>",
                              script="setTimeout(() => { document.cookie = 'mocksession=1; path=/';"
                                     f" location.href = {json.dumps(q['new_loc'][0])}; }}, 1500);")
        if u.path == "/_overlay_clicked":
            st.overlay_clicks += 1
            return self._send("")
        if u.path == f"{base}/outline":
            return self._outline()
        if u.path == f"{base}/outline/create/document":  # creates the document at once (as observed)
            did = f"_{st.next_doc}_1"
            st.next_doc += 1
            st.outline.insert(0, (did, "document", "新しいドキュメント2026/12/07", "HIDDEN"))
            st.documents[did] = []
            st.created_docs.append(did)
            st.unsaved.add(did)
            return self._redirect(f"{base}/document/{did}?view=content&state=new")  # as observed 2026-12-07
        if u.path.startswith(f"{base}/document/"):
            did = u.path.rsplit("/", 1)[1]
            if did in st.unsaved or q.get("edit") == ["1"]:  # a never-saved document opens in the editor
                return self._editor(did)
            return self._document(did)
        if u.path == f"{base}/grades" and q.get("gradebookView") == ["grid"]:
            return self._grid()
        if u.path == f"{base}/grades" and q.get("gradebookView") == ["list"]:
            return self._items()
        if u.path == "/campusweb/campusportal.do":
            if st.sso and "back" not in q and self.headers.get("Host", "").startswith("127.0.0.1"):
                self.send_response(302)
                self.send_header("Location", f"http://localhost:{st.port}/idp")
                self.end_headers()
                return
            return self._portal()
        if u.path == "/idp":  # served on the "localhost" origin = a different origin (mock SSO)
            if st.sso == "bounce":
                back = f"http://127.0.0.1:{st.port}/campusweb/campusportal.do?page=main&tabId=si&back=1"
                return self._send("<p>signing in...</p>", script=f"setTimeout(() => location.href = {json.dumps(back)}, 300);")
            return self._send('<form><input name="user"><input type="password" name="pw"><button>login</button></form>')
        if u.path == "/campusweb/campussquare.do":
            return self._koan(q.get("step", ["home"])[0])
        self._send("not found", 404)

    def _redirect(self, loc):
        self.send_response(302)
        self.send_header("Location", loc)
        self.end_headers()

    def _idp_form(self, back, error=""):
        spy = ' oninput="fetch(`/_typed`)"' if self.st.login_lookalike else ""
        return (f'<p>{error}</p><form method="post" action="/idp/authnPwd"{spy}>'
                f'<input type="hidden" name="back" value="{_e(back)}">'
                '<label for="USER_ID">ID :</label><input type="text" id="USER_ID" name="USER_ID">'
                '<label for="USER_PASSWORD">Password :</label><input type="password" id="USER_PASSWORD" name="USER_PASSWORD">'
                '<input type="button" name="cmdForm.Submit" value="Login" onclick="this.form.submit()"></form>')

    def do_POST(self):
        st = self.st
        u = urlparse(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n)
        q = parse_qs(u.query)
        if u.path == "/_upload":  # bytes uploaded; attached to the document only at save (as observed)
            st.uploads += 1
            tok = f"tok{st.uploads}"
            st.staged[tok] = hashlib.sha256(body).hexdigest()
            data = tok.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if u.path == "/_koan_check":  # the form's values go to the check screen (nothing stored yet)
            st.koan_pending = json.loads(body.decode("utf-8"))
            return self._send("ok")
        if u.path == "/_koan_save":  # 一時保存 (temporary save): every row of the form is stored as shown on the check screen
            st.koan_saves += 1
            st.koan_rows = [(sid, n, st.koan_pending.get(sid, g) if not dis else g,
                             st.koan_pending.get(sid, g) if not dis else sv, fin, dis)
                            for sid, n, g, sv, fin, dis in st.koan_rows]
            st.koan_pending = {}
            return self._send("ok")
        if u.path == "/_koan_finalize":
            st.koan_finalize_pressed += 1
            return self._send("ok")
        if u.path == "/_delete":  # (hypothetical UI) used only by compensation tests
            did = q["doc"][0]
            st.outline = [x for x in st.outline if x[0] != did]
            st.documents.pop(did, None)
            return self._send("ok")
        if u.path == "/_save":  # every change of the editor is committed here, at once
            did = q["doc"][0]
            d = json.loads(body.decode("utf-8"))
            st.saves += 1
            st.outline = [(c, k, d["title"] if c == did else t, d["visibility"] if c == did else v)
                          for c, k, t, v in st.outline]
            blocks = []
            for i, b in enumerate(d["blocks"]):
                bid = b["bid"] or f"bbml-editor-id_new-{did}-{st.saves}-{i}"
                if b.get("token"):
                    st.file_sha[bid] = st.staged.pop(b["token"])
                blocks.append((bid, b["name"]))
            st.documents[did] = blocks
            st.unsaved.discard(did)
            return self._send("ok")
        f = parse_qs(body.decode("utf-8"))
        if u.path != "/idp/authnPwd":
            return self._send("not found", 404)
        st.login_posts += 1
        back = f.get("back", ["/"])[0]
        if f.get("USER_ID", [""])[0] != st.login_user or f.get("USER_PASSWORD", [""])[0] != st.login_password:
            return self._send(self._idp_form(back, error="ID or password is incorrect"))
        if st.login_mfa:
            return self._send('<form><label for="otp">One-time code</label><input id="otp" name="otp"></form>')
        st.idp_session = True
        return self._redirect(f"http://127.0.0.1:{st.port}/_session?back=" + quote(back, safe=""))

    # ---------------------------------------------------------------- CLE
    def _outline(self):
        st = self.st
        items = []
        for i, (cid, kind, title, vis) in enumerate(st.outline):
            aid = {"document": "content.item.coures.outline.document.link",
                   "folder": "content.item.course.outline.courseContent.link",
                   "assessment": "content.item.courses.outline.gradebook.item.assessment.link"}[kind]
            href = f"/ultra/courses/{st.course}/document/{cid}?view=content" if kind == "document" else "#"
            hidden = ' style="display:none"' if i >= st.page_size else ""
            items.append(
                f'<div class="content-list-item" data-content-id="{cid}"{hidden}>'
                f'<a data-analytics-id="{aid}" href="{href}">{_e(title)}</a>'
                + (f'<a data-analytics-id="components.directives.content-item-base.conditionalRelease.link"'
                   f' href="/ultra/courses/{st.course}/outline/conditional/{cid}">条件</a>' if cid in st.conditional else '')
                + f'<input type="hidden" data-analytics-id="course.content.visibility.button" value="{vis}">'
                f'<button id="content-item-overflow-menu-button-{cid}" aria-label="more" '
                f'onclick="openMenu(`{cid}`)">⋯</button></div>')
        add = ('<button id="add-content-menu-button-start-0" aria-haspopup="menu" style="opacity:0" '
               'onclick="document.getElementById(`add-content-menu-start-0`).style.display=``">+</button>'
               '<ul id="add-content-menu-start-0" style="display:none">'
               '<li data-analytics-id="components.directives.add-content-button.contextualMenu.menuItem" '
               'onclick="document.getElementById(`create-panel`).style.display=``">作成</li></ul>'
               '<div id="create-panel" style="display:none"><a analytics-id="course.content.document.create.link" '
               f'href="/ultra/courses/{st.course}/outline/create/document?positionBefore=start">ドキュメント</a></div>')
        items.insert(0, add)
        more = len(st.outline) - st.page_size
        btn = f'<button id="more">あと{more}個のコンテンツ項目をロード</button>' if more > 0 else ""
        if btn and st.overlay:
            btn = ('<div style="position:relative">' + btn + '<button id="add-content-menu-button" aria-haspopup="menu"'
                   ' aria-label="上記の新しいコンテンツを追加" style="position:absolute; inset:0; opacity:0.5"'
                   ' onclick="fetch(`/_overlay_clicked`); document.body.insertAdjacentHTML(`beforeend`, `<div role=menu id=addmenu></div>`)">'
                   '+</button></div>')
        # items beyond the first page are detached from the DOM until "load more" is clicked
        js = f"const PAGE = {st.page_size}; const STAGGER = {'true' if st.stagger else 'false'};" + """
        // item menu (編集 / コピー / 削除) and the deletion confirmation exist only while open (as observed);
        // the dialog does not name the document
        function openMenu(cid) {
          document.querySelectorAll('[role=menu],[role=alertdialog]').forEach(e => e.remove());
          const ul = document.createElement('ul'); ul.setAttribute('role', 'menu');
          for (const [k, t] of [['global.edit', '編集'], ['contentItems.duplicate.Page', 'コピー'], ['global.delete', '削除']]) {
            const li = document.createElement('li'); li.setAttribute('role', 'menuitem'); li.textContent = t;
            li.setAttribute('data-analytics-id', 'components.directives.content-item-base.overflowMenu.' + k + '.link');
            if (t === '削除') li.onclick = () => confirmDelete(cid);
            ul.appendChild(li);
          }
          document.body.appendChild(ul);
        }
        function confirmDelete(cid) {
          document.querySelectorAll('[role=menu]').forEach(e => e.remove());
          const d = document.createElement('div'); d.setAttribute('role', 'alertdialog');
          d.innerHTML = '<h1>ドキュメントを削除しますか？</h1>'
            + '<button data-analytics-id="components.directives.content-item-base.overflowMenu.cancel.button">キャンセル</button>'
            + '<button data-analytics-id="components.directives.content-item-base.overflowMenu.confirm.button">削除</button>';
          d.querySelector('[data-analytics-id$="confirm.button"]').onclick =
            () => fetch('/_delete?doc=' + encodeURIComponent(cid), {method: 'POST'}).then(() => location.reload());
          document.body.appendChild(d);
        }
        const b = document.getElementById('more');
        const store = [];
        document.querySelectorAll('.content-list-item').forEach(e => {
          if (e.style.display === 'none') { store.push(e); e.remove(); } });
        if (b && STAGGER) { b.style.display = 'none'; setTimeout(() => { b.style.display = ''; }, 700); }
        if (b) b.addEventListener('click', () => {
          if (STAGGER) b.style.display = 'none';
          setTimeout(() => {
            const list = document.getElementById('list');
            store.splice(0, PAGE).forEach(e => { e.style.display = ''; list.appendChild(e); });
            if (!store.length) b.remove();
            else { b.textContent = 'あと' + store.length + '個のコンテンツ項目をロード'; b.style.display = ''; }
          }, STAGGER ? 900 : 120);
        });"""
        self._send(f'<div id="list">{"".join(items)}</div>{btn}', script=js)

    def _document(self, did):
        st = self.st
        if did not in st.documents:
            return self._send("no such document", 404)
        blocks = [
            f'<div role="region" aria-label="ファイル" data-block-id="{bid}">'
            f'<button aria-label="ファイル {_e(fn)} をプレビュー"></button>'
            f'<button data-analytics-id="document.panel.row.block.block.file.action.menu" aria-label="{_e(fn)} のその他のオプション"></button>'
            f"</div>" for bid, fn in st.documents[did]]
        edit = (f'<button data-analytics-id="document.panel.edit.button" onclick="location.href=\'/ultra/courses/'
                f'{st.course}/document/{did}?view=content&edit=1\'">コンテンツを編集する</button>')
        d = st.doc_render_delay_ms
        if st.stagger:  # panel first, then each block 700 ms apart
            js = f"setTimeout(() => {{ document.getElementById('panel').innerHTML = {json.dumps(edit)}; }}, {d});"
            for k, blk in enumerate(blocks, 1):
                js += f"setTimeout(() => {{ document.getElementById('panel').insertAdjacentHTML('beforeend', {json.dumps(blk)}); }}, {d + 700 * k});"
        else:
            js = f"setTimeout(() => {{ document.getElementById('panel').innerHTML = {json.dumps(edit + ''.join(blocks))}; }}, {d});"
        self._send('<div id="panel"></div>', script=js)

    def _editor(self, did):
        """Document editor as surveyed 2026-12-07 on a hidden test document: title, file upload ("ファイルの
        アップロード" of an empty document), file options dialog, visibility, per-block delete ("ブロックを削除",
        no confirmation), save. Nothing is committed before "保存". There is no "replace file": a file is
        replaced by deleting its block and uploading the new file."""
        st = self.st
        if did not in st.documents:
            return self._send("no such document", 404)
        title = next(t for c, _, t, _ in st.outline if c == did)
        vis = next(v for c, _, _, v in st.outline if c == did)
        body = (
            f'<h1 id="t">{_e(title)}</h1>'
            '<button data-analytics-id="document.panel.enter-edit-mode-button" '
            'onclick="document.getElementById(`ti`).style.display=``">タイトルを編集</button>'
            f'<input data-analytics-id="document.panel.header-text-input" id="ti" style="display:none" value="{_e(title)}">'
            '<div id="blocks"></div>'
            '<button data-analytics-id="documents.emptySection.fileUpload.button" id="up" onclick="pick()">'
            'ファイルのアップロード</button>'
            '<input type="file" id="fi" style="display:none">'
            '<div id="dlg" style="display:none" role="dialog" aria-label="ファイルオプションの編集">'
            '<button data-analytics-id="document.panel.row.block.file-properties-dialog.dialogFooter.save.button" '
            'onclick="closeDlg()">保存</button></div>'
            f'<div role="combobox" aria-label="コンテンツの表示設定" id="vis" data-value="{vis}" '
            'onclick="document.getElementById(`opts`).style.display=``">表示設定</div>'
            '<ul id="opts" style="display:none"><li role="option" data-value="VISIBLE" onclick="setVis(`VISIBLE`)">学生に表示</li>'
            '<li role="option" data-value="HIDDEN" onclick="setVis(`HIDDEN`)">学生に非表示</li></ul>'
            '<button data-analytics-id="document.panel.save.button" id="save" onclick="save()">保存</button>')
        js = (f"const DOC = {json.dumps(did)}; let blocks = {json.dumps([{'bid': b, 'name': n} for b, n in st.documents[did]])};"
              + """
        let pending = null;
        function render() {
          const el = document.getElementById('blocks'); el.innerHTML = '';
          blocks.forEach((b, i) => {
            const d = document.createElement('div');
            const m = document.createElement('button'); m.setAttribute('aria-label', b.name + ' のその他のオプション');
            m.setAttribute('data-analytics-id', 'document.panel.row.block.block.file.action.menu'); m.textContent = '⋯';
            const x = document.createElement('button'); x.setAttribute('aria-label', 'ブロックを削除');
            x.setAttribute('data-analytics-id', 'document.panel.row.block.delete.button'); x.textContent = '×';
            x.onclick = () => { blocks.splice(i, 1); render(); };
            d.appendChild(m); d.appendChild(x); el.appendChild(d);
          });
          document.getElementById('up').style.display = blocks.length ? 'none' : '';
        }
        function pick() { document.getElementById('fi').click(); }
        document.getElementById('fi').addEventListener('change', async (e) => {
          const f = e.target.files[0];
          const r = await fetch('/_upload?name=' + encodeURIComponent(f.name), {method: 'POST', body: await f.arrayBuffer()});
          pending = {bid: '', name: f.name, token: await r.text()};
          setTimeout(() => { document.getElementById('dlg').style.display = ''; }, 200);
        });
        function closeDlg() { document.getElementById('dlg').style.display = 'none'; blocks.push(pending); pending = null; render(); }
        function setVis(v) { document.getElementById('vis').dataset.value = v;
                             document.getElementById('opts').style.display = 'none'; }
        async function save() {
          const title = document.getElementById('ti').value, visibility = document.getElementById('vis').dataset.value;
          await fetch('/_save?doc=' + encodeURIComponent(DOC), {method: 'POST', body: JSON.stringify({title, visibility, blocks})});
          setTimeout(() => document.getElementById('save').remove(), 300);
        }
        render();""")
        self._send(body, script=js)

    def _grid(self):
        st = self.st
        heads = "".join(f'<th data-testid="course.grade.gradebook.gridview.{c}" aria-label="{_e(t)}">{_e(t)}</th>'
                        for c, t in st.columns)
        data = {
            "students": [{"pk": u, "sid": s, "name": n} for u, s, n in st.students],
            "columns": [{"pk": c, "title": t} for c, t in st.columns],
            "cells": {f"{u}|{c}": v for (u, c), v in st.cells.items() if (u, c) != st.drop_cell},
        }
        body = (
            '<div id="scroller" style="height:240px; overflow:auto">'
            '<table role="grid" aria-label="成績" style="border-collapse:collapse">'
            f'<thead><tr><th>学生 ({len(st.students)})</th><th>学籍番号</th>{heads}</tr>'
            f'<tr class="sticky-clone"><th></th><th></th>{heads}</tr></thead>'
            '<tbody id="body"></tbody></table></div>')
        self._send(body, script=GRID_JS.replace("__DATA__", json.dumps(data, ensure_ascii=False)))

    # ---------------------------------------------------------------- KOAN
    def _items(self):  # gradable-item list as surveyed 2026-12-07 (項目 / カテゴリ / 最高点 / 期限日 / ... = item / category / maximum points / due date / ...)
        st = self.st
        rows = "".join(
            f'<tr class="drag-element tabular-row grade-list js-row" data-column-id="{cpk}">'
            f'<td>{_e(title)}<br>2人未提出 | 10人中8人提出済み</td><td>課題</td>'
            f'<td>{st.max_points.get(cpk, 10)}</td><td>2026/10/09 17:00</td><td>すべて採点済み</td><td></td></tr>'
            for cpk, title in st.columns)
        self._send('<table aria-label="採点可能項目"><thead><tr><th>項目</th><th>カテゴリ</th><th>最高点</th>'
                   f'<th>期限日</th><th>採点ステータス</th><th>投稿</th></tr></thead><tbody>{rows}</tbody></table>')

    def _portal(self):
        body = ('<div class="menu"><span onclick="loadPortletMenu(\'main\', \'x\')">成績登録</span></div>'
                '<iframe id="portlet" src="/campusweb/campussquare.do?step=home" style="width:900px;height:700px"></iframe>')
        js = "function loadPortletMenu(a, b) { document.getElementById('portlet').src = '/campusweb/campussquare.do?step=list'; }"
        self._send(body, script=js)

    def _koan(self, step):
        st = self.st
        if step == "home":
            return self._send("<p>お知らせ</p>")
        if step == "list":
            return self._send(
                '<table><tr><th>曜日・時限</th><th>年度</th><th>時間割コード</th><th>開講科目名</th></tr>'
                f'<tr><td>水1</td><td>{st.koan_year}</td><td><a href="?step=form">{st.koan_code}</a></td><td>Mock Course</td></tr>'
                '<tr><td>木2</td><td>2026</td><td><a href="?step=other">999999</a></td><td>Other</td></tr></table>')
        if step == "check":
            changed = sum(1 for sid, _, g, *_ in st.koan_rows if sid in st.koan_pending and st.koan_pending[sid] != g)
            m = st.koan_default_method
            rows = "".join(f'<tr><td>{sid}</td><td><input type="text" name="inputHyoka{n}" value="{_e(st.koan_pending.get(sid, g))}"></td></tr>'
                           for n, (sid, _, g, *_r) in enumerate(st.koan_rows, 1))
            confirm = f"if (!confirm({json.dumps(st.koan_confirm)})) return;" if st.koan_confirm else ""
            return self._send(
                f'<form name="InputForm"><p>{changed} 件の変更</p>'
                '<input type="radio" name="targetKind" value="1" checked>全学生'
                f'<input type="radio" name="registrationMethod" value="1"{" checked" if m == "1" else ""}>一時保存'
                f'<input type="radio" name="registrationMethod" value="7"{" checked" if m == "7" else ""}>確定'
                f'<table>{rows}</table>'
                '<input type="button" value="再チェック"><input type="button" value="履修者一覧に戻る">'
                '<input type="button" value="上記内容で一時保存または確定" onclick="callBlockUpdate()"></form>',
                script="function callBlockUpdate() {" + confirm +
                "  const m = document.querySelector('input[name=registrationMethod]:checked').value;"
                "  fetch(m === '7' ? '/_koan_finalize' : '/_koan_save', {method: 'POST'}).then(() => location.href = '?step=saved'); }")
        if step == "saved":
            return self._send('<div role="status">一時保存しました</div>')
        if step != "form":
            return self._send("other course")
        rows = []
        n_show = len(st.koan_rows) if st.koan_display == "9999" else min(len(st.koan_rows), int(st.koan_display))
        for n, (sid, name, grade, saved, finalized, disabled) in enumerate(st.koan_rows[:n_show], 1):
            rows.append(
                f"<tr><td>{n}</td><td>{sid}</td><td>{_e(name)}</td><td>在学</td>"
                f'<td><input type="text" name="inputHyoka{n}" maxlength="3" value="{_e(grade)}"{" disabled" if disabled else ""}>'
                f'<input type="hidden" name="backuphyoka{n}" value="{_e(saved)}">'
                f'<input type="hidden" name="gakuNo{n}" value="{sid}"></td>'
                f'<td><input type="checkbox" name="kobetsuKakuteiFlg{n}"{" checked" if finalized else ""}></td></tr>')
        opts = "".join(f'<option value="{v}"{" selected" if v == st.koan_display else ""}>{v}</option>'
                       for v in ("5", "10", "20", "50", "100", "200", "9999"))
        self._send(
            '<form name="ObservationForm"><input type="hidden" name="nendo" value=""><input type="hidden" name="jikanwaricd" value=""></form>'
            f'<form name="downloadForm"><input type="hidden" name="nendo" value="{st.koan_year}"><input type="hidden" name="jikanwariCd" value="{st.koan_code}"></form>'
            '<table class="layout"><tr><td>'   # as in KOAN: the student table sits inside a layout row
            '<form name="InputForm"><input type="hidden" name="gakuNo" value="">'
            f'<select name="_displayCount">{opts}</select>'
            '<table><tr><th>#</th><th>学籍番号</th><th>学生氏名</th><th>現況区分</th><th>評価</th><th>個別</th></tr>'
            + "".join(rows) +
            '</table><input type="button" value="保存・登録内容チェック画面へ" onclick="callBlocCheckFunc()">'
            '<input type="button" value="ク リ ア"></form></td></tr></table>',
            script="""async function callBlocCheckFunc() {
              const v = {};
              document.querySelectorAll('input[name^="inputHyoka"]').forEach(i => {
                const n = i.name.slice(10); v[document.querySelector('input[name="gakuNo' + n + '"]').value] = i.value; });
              await fetch('/_koan_check', {method: 'POST', body: JSON.stringify(v)});
              location.href = '?step=check';
            }""")


class RealMockServer:
    def __init__(self, state: RealState):
        self.state = state
        handler = type("H", (Handler,), {"st": state})
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        state.port = self.httpd.server_address[1]
        self.transit = f"http://localhost:{state.port}"

    def __enter__(self):
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
