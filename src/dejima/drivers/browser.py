"""Browser driver (Playwright, Chromium).

Generic interpreter for locator manifests: role+accessible name, test id,
label, text, or (restricted) CSS. Every action requires *exactly one* match;
0 or >1 matches raise LocatorError, which stops planning/applying (UI changed).

* navigation only to ``allowed_origins`` of the manifest;
* ``upload`` only of regular files inside the flow's source roots;
* sign-in: by hand in a headed persistent profile (``--login``), or automatically when
  the manifest declares ``login`` and the OS credential store holds that credential
  (D35): the secret is fetched right before filling, only on the declared form origin,
  once per run, and never appears in messages or logs.
"""
from __future__ import annotations

import re
from pathlib import Path

from ..adapter import Blocked, LocatorError, ReadFailure, SafetyViolation, ScopeMismatch
from ..runtime import BaseRuntime

_CSS_ARG = re.compile(r"^[A-Za-z0-9_\-:.]+$")
_NO_FS_ACCESS = ("try { delete window.showOpenFilePicker; } catch (e) {}"
                 "try { if ('showOpenFilePicker' in window) { delete Window.prototype.showOpenFilePicker; } } catch (e) {}")


class _Host:
    def __init__(self, ctx):
        from playwright.sync_api import sync_playwright

        self.pw = sync_playwright().start()
        if ctx.browser_profile is not None:
            Path(ctx.browser_profile).mkdir(parents=True, exist_ok=True)
            self.browser = None
            self.context = self.pw.chromium.launch_persistent_context(str(ctx.browser_profile), headless=ctx.headless)
        else:
            self.browser = self.pw.chromium.launch(headless=ctx.headless)
            self.context = self.browser.new_context()
        self.context.set_default_timeout(ctx.timeout_ms)
        self.page = self.context.pages[0] if self.context.pages else self.context.new_page()

    def close(self):
        try:
            self.context.close()
            if self.browser:
                self.browser.close()
        finally:
            self.pw.stop()


def open_runtime(ctx, adapter):
    if ctx.browser is None:
        ctx.browser = _Host(ctx)

        def _close():
            host, ctx.browser = ctx.browser, None
            if host:
                host.close()

        ctx.closers.append(_close)
    return BrowserRuntime(ctx, adapter, ctx.browser)


class BrowserRuntime(BaseRuntime):
    def __init__(self, ctx, adapter, host):
        super().__init__(ctx, adapter)
        self.host = host
        self.page = host.page
        self.locators = adapter.MANIFEST.get("locators", {})
        self.allowed = [self.sub(o) for o in adapter.MANIFEST.get("allowed_origins", [])]
        self.transit = [self.sub(o) for o in adapter.MANIFEST.get("transit_origins", [])]
        self.login = adapter.MANIFEST.get("login")
        if adapter.MANIFEST.get("file_picker") == "input" and not getattr(host, "no_fs_access", False):
            # before any page of this session loads: applications then use <input type=file>
            host.context.add_init_script(_NO_FS_ACCESS)
            host.no_fs_access = True

    # ---------------------------------------------------------------- locators
    def _fmt(self, s: str, args: dict, css: bool = False) -> str:
        if not args:
            return self.sub(s)
        safe = {}
        for k, v in args.items():
            v = "" if v is None else str(v)
            if css and not _CSS_ARG.match(v):
                raise SafetyViolation(f"value {v!r} not allowed inside a CSS locator")
            safe[k] = v
        return self.sub(s).format(**safe)

    def _loc(self, spec: dict, args: dict | None = None, root=None):
        args = args or {}
        base = root if root is not None else self.page
        if spec.get("frame") and root is None:
            base = self.page.frame_locator(self._fmt(spec["frame"], {}, css=False))
        if spec.get("within"):
            parent = self.locators.get(spec["within"])
            if parent is None:
                raise LocatorError(f"unknown parent locator {spec['within']}")
            base = self._loc(parent, args, root if root is not None else None)
        exact = spec.get("exact", True)
        if spec.get("role"):
            name = spec.get("name")
            return base.get_by_role(spec["role"], name=self._fmt(name, args) if name else None, exact=exact)
        if spec.get("testid"):
            return base.get_by_test_id(self._fmt(spec["testid"], args))
        if spec.get("label"):
            return base.get_by_label(self._fmt(spec["label"], args), exact=exact)
        if spec.get("text"):
            return base.get_by_text(self._fmt(spec["text"], args), exact=exact)
        if spec.get("css"):
            return base.locator(self._fmt(spec["css"], args, css=True))
        raise LocatorError(f"locator without selector: {spec}")

    def _one(self, spec, args=None, *, timeout_ms=None):
        loc = self._loc(spec, args)
        try:
            loc.first.wait_for(state="attached", timeout=timeout_ms or self.ctx.timeout_ms)
        except Exception:  # noqa: BLE001
            raise LocatorError(f"no element for {spec} {args or ''}") from None
        n = loc.count()
        if n != 1:
            raise LocatorError(f"expected exactly 1 element for {spec} {args or ''}, found {n}")
        return loc

    @staticmethod
    def _in(url: str, origins) -> bool:
        return any(url == o or url.startswith(o.rstrip("/") + "/") or url.startswith(o + ":") or url.startswith(o + "?")
                   for o in origins)

    def _check_origin(self, url: str):
        if not self._in(url, self.allowed):
            raise SafetyViolation(f"navigation to {url.split('?')[0]} outside allowed origins {self.allowed}")

    @staticmethod
    def _same_page(u: str, target: str) -> bool:
        from urllib.parse import urlparse

        a, b = urlparse(u), urlparse(target)
        return (a.scheme, a.netloc, a.path.rstrip("/")) == (b.scheme, b.netloc, b.path.rstrip("/"))

    def _await_login(self, target: str):
        """Interactive mode only: wait until the user has logged in and the requested page is shown.
        Here the tool does not touch the login page; the user types in the browser."""
        if not self.ctx.login_wait_s or self._same_page(self.page.url, target):
            return
        import sys

        print(f"  waiting up to {self.ctx.login_wait_s}s: please log in in the opened browser window ...", file=sys.stderr)
        try:
            self.page.wait_for_url(lambda u: self._same_page(u, target), timeout=self.ctx.login_wait_s * 1000)
            self.page.wait_for_load_state()
        except Exception:  # noqa: BLE001
            raise ReadFailure("login was not completed in time") from None

    # ---------------------------------------------------------------- automatic sign-in (D35)
    @staticmethod
    def _origin(u: str) -> tuple:
        from urllib.parse import urlparse

        p = urlparse(u)
        return (p.scheme, (p.hostname or "").lower(), p.port or {"http": 80, "https": 443}.get(p.scheme))

    def _visible(self, spec) -> bool:
        try:
            loc = self._loc(spec)
            return loc.count() > 0 and loc.first.is_visible()
        except Exception:  # noqa: BLE001
            return False

    def _poll(self, cond, seconds: float) -> bool:
        import time

        end = time.monotonic() + seconds
        while True:
            try:
                if cond():
                    return True
            except Exception:  # noqa: BLE001 - page navigating
                pass
            if time.monotonic() >= end:
                return False
            self.page.wait_for_timeout(250)

    def _auto_login(self, target: str):
        """Sign in with the stored credential if the navigation landed on the declared sign-in flow.
        Returns silently (old behaviour) when no login is declared, no credential is stored, or the
        page is not a sign-in page; raises when a sign-in was attempted and did not succeed."""
        lg, store = self.login, self.ctx.credentials
        if not lg or store is None or self._same_page(self.page.url, target):
            return
        from .. import credentials as cr

        name = lg["credential"]
        form = self._origin(self.sub(lg["form_origin"]))
        on_form = lambda: self._origin(self.page.url) == form  # noqa: E731
        if not on_form():
            if not (lg.get("detect") and self._in(self.page.url, self.allowed) and self._visible(lg["detect"])):
                return  # not the application's sign-in page
        if name in self.ctx.login_attempted:
            return
        if cr.is_rejected(self.ctx.state_dir, name):
            if self.ctx.login_wait_s:
                return  # manual sign-in still possible
            raise ReadFailure(f"automatic sign-in disabled after a rejected attempt: "
                              f"check the ID/password, then `dejima credentials set --name {name}`")
        if not store.exists(name):
            return
        self.ctx.login_attempted.add(name)
        if not on_form() and lg.get("start"):
            self._one(lg["start"]).click()  # navigation to the identity provider
            arrived = self._poll(lambda: self._same_page(self.page.url, target) or
                                 (on_form() and self._visible(lg["username"])), lg.get("timeout_s", 60))
            if self._same_page(self.page.url, target):
                return  # the identity provider still had a session
            if not arrived:
                raise ReadFailure("automatic sign-in: the sign-in form did not appear")
        elif on_form() and not self._poll(lambda: self._same_page(self.page.url, target) or
                                          self._visible(lg["username"]), lg.get("timeout_s", 60)):
            raise ReadFailure("automatic sign-in: the sign-in form did not appear")
        if self._same_page(self.page.url, target):
            return
        if not on_form():
            raise SafetyViolation("sign-in form is not on the declared login.form_origin: credentials not entered")
        user_el, pw_el, submit_el = self._one(lg["username"]), self._one(lg["password"]), self._one(lg["submit"])
        if (pw_el.get_attribute("type") or "").lower() != "password":
            raise SafetyViolation("login.password does not designate a password field: credentials not entered")
        try:
            cred = store.get(name)
            if cred is None:
                return
            if not on_form():  # re-check right before typing
                raise SafetyViolation("sign-in page changed origin: credentials not entered")
            user_el.fill(cred[0])
            pw_el.fill(cred[1])
            cred = None
            if not on_form():
                raise SafetyViolation("sign-in page changed origin: credentials not submitted")
            submit_el.click()
        except SafetyViolation:
            raise
        except Exception:  # noqa: BLE001 - never chain: driver messages could echo typed values
            raise ReadFailure("automatic sign-in: could not fill or submit the sign-in form") from None
        if self._poll(lambda: self._same_page(self.page.url, target), lg.get("timeout_s", 60)):
            self.page.wait_for_load_state()
            return
        if on_form() and self._visible(lg["password"]):
            cr.mark_rejected(self.ctx.state_dir, name)
            msg = (f"automatic sign-in rejected (wrong ID or password?); no further automatic attempts until "
                   f"`dejima credentials set --name {name}`")
        else:
            msg = "automatic sign-in needs a further step (e.g. multi-factor authentication)"
        if self.ctx.login_wait_s:
            import sys

            print(f"  {msg}: please complete the sign-in in the opened browser window", file=sys.stderr)
            return
        raise ReadFailure(msg + ": run once with --login to finish it by hand")

    def _await_return(self):
        """After a redirect into a transit origin (SSO), wait passively for the way back."""
        if self._in(self.page.url, self.allowed) or not self._in(self.page.url, self.transit):
            return
        try:
            self.page.wait_for_url(lambda u: self._in(u, self.allowed), timeout=self.ctx.timeout_ms * 3)
            self.page.wait_for_load_state()
        except Exception:  # noqa: BLE001
            raise ReadFailure("stopped at a sign-in page (session expired?): log in with `dejima discover --view <view>` and retry") from None

    # ---------------------------------------------------------------- instructions
    def navigate(self, *, page, args=None):
        url = self.sub(page["url"])
        if args:  # e.g. the id of an item captured by an earlier stage: '{document_id}' in the page URL
            from urllib.parse import quote

            url = url.format(**{k: quote("" if v is None else str(v), safe="") for k, v in args.items()})
        self._check_origin(url)
        try:
            resp = self.page.goto(url)
            self.page.wait_for_load_state()
        except Exception as e:  # noqa: BLE001
            raise ReadFailure(f"navigation to {url} failed: {type(e).__name__}") from None
        if resp is not None and resp.status >= 400:
            raise ReadFailure(f"navigation to {url} returned HTTP {resp.status}")
        self._auto_login(url)
        self._await_login(url)
        self._await_return()
        self._check_origin(self.page.url)  # redirects (e.g. to a login page elsewhere) stop here
        if self._lost_query(url, self.page.url):
            # a sign-in round trip may return to the page without the requested query (observed: a
            # portal's tab parameter was dropped): ask once more, now with the session in place
            try:
                self.page.goto(url)
                self.page.wait_for_load_state()
            except Exception as e:  # noqa: BLE001
                raise ReadFailure(f"navigation to {url} failed: {type(e).__name__}") from None
            self._check_origin(self.page.url)

    @staticmethod
    def _lost_query(wanted: str, got: str) -> bool:
        from urllib.parse import parse_qsl, urlsplit

        w, g = urlsplit(wanted), urlsplit(got)
        return w.path == g.path and not set(parse_qsl(w.query)) <= set(parse_qsl(g.query))

    def assert_scope(self, *, locator):
        if locator.get("url_regex"):
            rx = self.sub(locator["url_regex"])
            if not re.search(rx, self.page.url):
                raise ScopeMismatch(f"page {self.page.url} does not match scope {rx}")
        if any(locator.get(k) for k in ("role", "testid", "label", "text", "css")):
            # the page (or a frame) may still be loading after a click: poll until it matches or time runs out
            waited, step = 0, 250
            while True:
                try:
                    el = self._one(locator)
                    txt = (el.get_attribute(locator["attr"]) or "") if locator.get("attr") else el.inner_text()
                    txt, err = txt.strip(), None
                except LocatorError as e:
                    txt, err = None, e
                if err is None and (not locator.get("text_regex") or re.search(self.sub(locator["text_regex"]), txt)):
                    return
                if waited >= self.ctx.timeout_ms:
                    if err is not None:
                        raise err
                    raise ScopeMismatch(f"scope element {locator.get('attr') or 'text'} {txt!r} does not match "
                                        f"{self.sub(locator['text_regex'])}")
                self.page.wait_for_timeout(step)
                waited += step

    def capture(self, *, source, pattern):
        """A value observed after a write stage (design §9.2): group 1 of `pattern` in the page URL."""
        if source != "url":
            raise Blocked(f"capture from {source} not supported")
        m = re.search(pattern, self.page.url)
        if not m:
            raise LocatorError(f"capture: {pattern} not found in the page URL")
        return m.group(1)

    def assert_visible(self, *, locator, args=None):
        if not self._one(locator, args).is_visible():
            raise LocatorError(f"element not visible: {locator} {args or ''}")

    def assert_unique(self, *, locator, args=None):
        self._one(locator, args)

    def click(self, *, locator, args=None):
        el = self._one(locator, args)
        self.mutated = True  # conservatively: a click may commit something
        seen = []

        def on_dialog(d):  # the message may contain personal data: it is matched, never logged
            spec = locator.get("dialog")
            ok = bool(spec) and not (spec.get("reject") and re.search(self.sub(spec["reject"]), d.message))                 and bool(re.search(self.sub(spec["accept"]), d.message))
            seen.append(ok)
            d.accept() if ok else d.dismiss()

        self.page.on("dialog", on_dialog)
        try:
            if locator.get("click") == "dispatch":
                el.dispatch_event("click")
            else:
                el.click()
            if locator.get("dialog"):
                self.page.wait_for_timeout(500)
                self.page.wait_for_load_state()
        finally:
            self.page.remove_listener("dialog", on_dialog)
        if any(not ok for ok in seen):
            raise LocatorError("an unexpected browser dialog was cancelled (message not shown: it may hold personal data)")

    def fill(self, *, locator, value, args=None):
        self._one(locator, args).fill("" if value is None else str(value))

    def select(self, *, locator, value, args=None):
        self._one(locator, args).select_option(str(value))

    def upload(self, *, locator, path, args=None, expect_sha256=None):
        p = Path(str(path)).resolve()
        roots = self.ctx.upload_roots
        if not roots or not any(_within(p, r) for r in roots):
            raise SafetyViolation(f"upload of {p} refused: not inside an allowed source root")
        if not p.is_file():
            raise SafetyViolation(f"upload of {p} refused: not a regular file")
        if expect_sha256 is not None:
            import hashlib

            h = hashlib.sha256()
            with open(p, "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            if h.hexdigest() != expect_sha256:
                raise SafetyViolation(f"{p.name} changed since the plan (sha256 mismatch); re-plan")
        el = self._one(locator, args)
        self.mutated = True
        if locator.get("file_chooser"):
            try:
                with self.page.expect_file_chooser(timeout=self.ctx.timeout_ms) as fc:
                    el.click()
            except Exception as e:  # noqa: BLE001
                raise LocatorError(f"no file chooser opened by {locator}: {type(e).__name__}") from None
            fc.value.set_files(str(p))
        else:
            el.set_input_files(str(p))

    def wait_visible(self, *, locator, args=None, timeout_ms=None):
        try:
            self._loc(locator, args).first.wait_for(state="visible", timeout=timeout_ms or self.ctx.timeout_ms)
        except Exception as e:  # noqa: BLE001
            raise LocatorError(f"not visible in time: {locator}: {type(e).__name__}") from None

    def wait_hidden(self, *, locator, args=None, timeout_ms=None):
        try:
            self._loc(locator, args).first.wait_for(state="hidden", timeout=timeout_ms or self.ctx.timeout_ms)
        except Exception as e:  # noqa: BLE001
            raise LocatorError(f"still visible: {locator}: {type(e).__name__}") from None

    def follow(self, *, locator, args=None):
        """Click a navigation element (link / menu entry) while reading. Commits nothing."""
        el = self._one(locator, args)
        try:
            el.click()
            self.page.wait_for_load_state()
            try:  # a menu may load a frame asynchronously: let the network settle before the next step
                self.page.wait_for_load_state("networkidle", timeout=self.ctx.timeout_ms)
            except Exception:  # noqa: BLE001
                pass
        except Exception as e:  # noqa: BLE001
            raise ReadFailure(f"follow {locator.get('name') or locator.get('css') or ''} failed: {type(e).__name__}") from None
        self._await_return()
        self._check_origin(self.page.url)

    # ---------------------------------------------------------------- extraction
    def _table_root(self, table):
        return self.page.frame_locator(self.sub(table["frame"])) if table.get("frame") else None

    def _col(self, el_root, col: str, ce: dict, rownum: int):
        """One column value. Error messages never contain the value (it may be personal data)."""
        if ce.get("locator"):
            el = self._loc(ce["locator"], root=el_root)
            n = el.count()
            if n == 0:
                if ce.get("optional") or ce.get("classify"):
                    return self._classify(col, ce, None) if ce.get("classify") else None
                raise ReadFailure(f"column {col}: no element in row {rownum}")
            if n > 1 and not ce.get("all"):
                raise LocatorError(f"column {col}: {n} elements in row {rownum}")
            if ce.get("all"):
                vals = [(e.get_attribute(ce["attr"]) if ce.get("attr") else e.inner_text()) or "" for e in el.all()]
                v = "\n".join(vals)
                return self._classify(col, ce, v) if ce.get("classify") else v
        else:
            el = el_root
        if ce.get("input_value"):
            v = el.input_value()
        elif ce.get("attr"):
            v = el.get_attribute(ce["attr"])
        else:
            v = el.inner_text()
        if ce.get("classify"):
            return self._classify(col, ce, v)
        if v is None:
            return None
        v = v.strip()
        if ce.get("regex"):
            m = re.search(ce["regex"], v)
            if not m:
                if ce.get("optional"):
                    return None
                raise ReadFailure(f"column {col}: value in row {rownum} does not match the column regex")
            v = m.group(1)
        return v

    def _classify(self, col, ce, v):
        if v is not None:
            for label, rx in ce["classify"].items():
                if re.search(rx, v):
                    return label
        if ce.get("default") is not None:
            return ce["default"]
        raise ReadFailure(f"column {col}: value not classifiable (no rule matched, no default)")

    def _visible_rows(self, table, root, start: int):
        """[(row_record, [cell_record ...])] for the rows currently in the DOM."""
        out = []
        for i, r in enumerate(self._loc(table["row"], root=root).all()):
            rec = {col: self._col(r, col, ce, start + i + 1) for col, ce in table["columns"].items()}
            cells = None
            if table.get("cells"):
                cells = [{col: self._col(c, col, ce, start + i + 1) for col, ce in table["cells"]["columns"].items()}
                         for c in self._loc(table["cells"]["locator"], root=r).all()]
            out.append((rec, cells))
        return out

    def _settle(self, pag):
        self.page.wait_for_timeout(pag.get("settle_ms", 300))

    def _wait_stable(self, table, root, stable_ms: int) -> bool:
        """Wait until the number of rows has not changed for `stable_ms` (bounded)."""
        if not stable_ms:
            return True
        step = 250
        limit = max(stable_ms * 4, self.ctx.timeout_ms * 2)
        rows = self._loc(table["row"], root=root)
        last, quiet, waited = rows.count(), 0, 0
        while quiet < stable_ms:
            if waited >= limit:
                self.complete = False
                self.diagnostics.append(f"row count did not settle within {limit} ms")
                return False
            self.page.wait_for_timeout(step)
            waited += step
            n = rows.count()
            quiet = quiet + step if n == last else 0
            last = n
        return True

    def extract_rows(self, *, table):
        root = self._table_root(table)
        rows: list[tuple] = []
        expected = None
        pag = table.get("pagination") or {}
        mode = pag.get("mode", "next") if pag else None
        if table.get("ready"):
            try:
                self._loc(table["ready"], root=root).first.wait_for(state="visible")
            except Exception:  # noqa: BLE001
                raise ReadFailure(f"table not ready on {self.page.url}") from None
        if table.get("count"):
            c = self._loc(table["count"]["locator"], root=root)
            if c.count() != 1:
                raise LocatorError(f"row count indicator: {c.count()} elements")
            m = re.search(table["count"].get("regex", r"(\d+)"), c.inner_text())
            if not m:
                raise ReadFailure("row count indicator not parseable")
            expected = int(m.group(1))

        self._wait_stable(table, root, table.get("stable_ms") or 0)
        if mode == "load_more":
            clicks = 0
            while True:
                btn = self._loc(pag["next"], root=root)
                if btn.count() == 0 or not btn.first.is_visible():
                    # the button may be hidden while a batch loads, or appear late: only stop when
                    # the rows have settled and the button is still gone
                    self._wait_stable(table, root, max(2 * pag.get("settle_ms", 300), table.get("stable_ms") or 0))
                    btn = self._loc(pag["next"], root=root)
                    if btn.count() == 0 or not btn.first.is_visible():
                        break
                    continue
                if clicks >= pag.get("max_pages", 50):
                    self.complete = False
                    self.diagnostics.append(f"load_more stopped at max_pages={clicks}")
                    break
                if pag.get("click") == "dispatch":
                    btn.first.dispatch_event("click")
                else:
                    btn.first.click()
                clicks += 1
                self._settle(pag)
            rows = self._visible_rows(table, root, 0)
        elif mode == "scroll":
            key = pag["key"]
            seen: set = set()
            if pag.get("container"):
                box = self._loc(pag["container"], root=root)
                if box.count() != 1:
                    raise LocatorError(f"scroll container: {box.count()} elements")
                box = box.first.element_handle()
            else:  # nearest scrollable ancestor of the rows
                first = self._loc(table["row"], root=root).first
                try:
                    first.wait_for(state="attached")
                except Exception:  # noqa: BLE001
                    raise ReadFailure("scroll pagination: no rows") from None
                box = first.evaluate_handle(
                    "e => { let p = e.parentElement; while (p) { const s = getComputedStyle(p);"
                    " if (/(auto|scroll)/.test(s.overflowY) && p.scrollHeight > p.clientHeight) return p;"
                    " p = p.parentElement; } return document.scrollingElement; }").as_element()
            box.evaluate("e => { e.scrollTop = 0; }")
            self._settle(pag)
            steps = 0
            while True:
                fresh = 0
                for rec, cells in self._visible_rows(table, root, len(rows)):
                    k = tuple(rec.get(c) for c in key)
                    if k in seen:
                        continue
                    if any(x is None for x in k):
                        raise ReadFailure("scroll pagination: row without key")
                    seen.add(k)
                    rows.append((rec, cells))
                    fresh += 1
                at_end = box.evaluate(
                    "e => { const before = e.scrollTop; e.scrollTop = before + Math.max(1, e.clientHeight * 0.7);"
                    " return e.scrollTop === before; }")
                steps += 1
                if at_end:
                    self._settle(pag)
                    # one last look after the final scroll
                    for rec, cells in self._visible_rows(table, root, len(rows)):
                        k = tuple(rec.get(c) for c in key)
                        if k not in seen:
                            seen.add(k)
                            rows.append((rec, cells))
                    break
                if steps >= pag.get("max_pages", 50):
                    self.complete = False
                    self.diagnostics.append(f"scroll stopped at max_pages={steps}")
                    break
                self._settle(pag)
        else:
            pages = 0
            while True:
                pages += 1
                if pages > 1 and table.get("ready"):
                    try:
                        self._loc(table["ready"], root=root).first.wait_for(state="visible")
                    except Exception:  # noqa: BLE001
                        raise ReadFailure(f"table not ready on {self.page.url}") from None
                rows.extend(self._visible_rows(table, root, len(rows)))
                if not pag:
                    break
                nxt = self._loc(pag["next"], root=root)
                if nxt.count() == 0 or not nxt.first.is_enabled():
                    break
                if pages >= pag.get("max_pages", 50):
                    self.complete = False
                    self.diagnostics.append(f"pagination stopped at max_pages={pages}")
                    break
                nxt.first.click()
                self.page.wait_for_load_state()
                self._check_origin(self.page.url)
        if expected is not None and expected != len(rows):
            self.complete = False
            self.diagnostics.append(f"row count mismatch: page says {expected}, extracted {len(rows)}")
        if not table.get("cells"):
            return [rec for rec, _ in rows]
        return [{**rec, **cell} for rec, cells in rows for cell in cells]

    def extract_each(self, *, table, rows, url_column, carry, match=None):
        """For each parent row: open its URL (same origin rules) and extract `table` there."""
        from urllib.parse import urljoin

        out = []
        for n, parent in enumerate(rows, 1):
            if any(not re.search(self.sub(rx), str(parent.get(c) or "")) for c, rx in (match or {}).items()):
                continue
            url = parent.get(url_column)
            if not url:
                self.complete = False
                self.diagnostics.append(f"extract_each: parent row {n} has no {url_column}")
                continue
            url = urljoin(self.page.url, url)
            self._check_origin(url)
            try:
                resp = self.page.goto(url)
                self.page.wait_for_load_state()
            except Exception as e:  # noqa: BLE001
                raise ReadFailure(f"extract_each: navigation failed: {type(e).__name__}") from None
            if resp is not None and resp.status >= 400:
                raise ReadFailure(f"extract_each: HTTP {resp.status} for parent row {n}")
            self._await_return()
            self._check_origin(self.page.url)
            for child in self.extract_rows(table=table):
                out.append({**{c: parent.get(c) for c in carry}, **child})
        return out


def _within(p: Path, root: Path) -> bool:
    try:
        p.relative_to(root)
        return True
    except ValueError:
        return False
