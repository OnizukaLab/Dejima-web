"""Automatic sign-in (D35) against the mock: CLE-like sign-in page -> SSO button -> identity provider
form on a different origin ("localhost"). Dummy account only; the credential store is a fake."""
import os
import sys

import pytest
import yaml
from test_real_structures import pull, real  # noqa: F401 - fixture

from dejima import credentials as cr
from dejima.adapter import ReadFailure, ScopeMismatch
from dejima.cli import main
from dejima.compiler import load_adapter
from dejima.dsl import DSLError, parse_manifest

USER, SECRET = "u00000x", "dummy-Pass-0"


class FakeStore:
    def __init__(self, items=None):
        self.items = dict(items or {})
        self.gets = 0

    def exists(self, name):
        return name in self.items

    def get(self, name):
        self.gets += 1
        return self.items.get(name)


def read(ws, store, view="cle_lectures", **kw):
    with ws.ctx(credentials=store, **kw) as c:
        return load_adapter(ws.proj, view, ws.gen).read(c)


@pytest.fixture
def signin(real):  # noqa: F811
    real.site.require_login = True
    real.site.login_form = True
    real.edit_yaml("selectors/cle.yaml", lambda d: d["login"].update(timeout_s=4))
    return real


def test_signs_in_with_the_stored_credential(signin):
    store = FakeStore({"ou-idp": (USER, SECRET)})
    s = read(signin, store)
    assert s.complete and len(s.rows) == 4
    assert signin.site.login_posts == 1 and store.gets == 1
    assert len(read(signin, store).rows) == 4  # session kept within the profile: no second sign-in
    assert signin.site.login_posts == 1


def test_without_stored_credential_behaviour_is_unchanged(signin):
    with pytest.raises(ScopeMismatch):  # stops on the sign-in page, as before
        read(signin, FakeStore())
    assert signin.site.login_posts == 0


def test_identity_provider_session_needs_no_form(signin):
    signin.site.idp_session = True
    store = FakeStore({"ou-idp": (USER, SECRET)})
    assert len(read(signin, store).rows) == 4
    assert signin.site.login_posts == 0 and store.gets == 0


def test_wrong_password_is_tried_once_then_disabled(signin):
    store = FakeStore({"ou-idp": (USER, "wrong-Pass-9")})
    with pytest.raises(ReadFailure, match="rejected"):
        read(signin, store)
    assert signin.site.login_posts == 1
    with pytest.raises(ReadFailure, match="disabled after a rejected attempt"):
        read(signin, store)
    assert signin.site.login_posts == 1  # no second attempt (account lock-out)
    cr.clear_rejected(signin.home, "ou-idp")  # what `credentials set` does
    store.items["ou-idp"] = (USER, SECRET)
    assert len(read(signin, store).rows) == 4


def test_lookalike_form_on_undeclared_origin_gets_nothing(signin):
    signin.site.login_lookalike = True  # form served by the application origin, not login.form_origin
    store = FakeStore({"ou-idp": (USER, SECRET)})
    with pytest.raises(ReadFailure, match="did not appear"):
        read(signin, store)
    assert signin.site.typed == 0 and signin.site.login_posts == 0 and store.gets == 0


def test_extra_step_after_password_stops_or_waits_for_the_user(signin):
    signin.site.login_mfa = True
    store = FakeStore({"ou-idp": (USER, SECRET)})
    with pytest.raises(ReadFailure, match="further step"):
        read(signin, store)
    assert signin.site.login_posts == 1
    assert not cr.is_rejected(signin.home, "ou-idp")  # a correct password is not marked as rejected
    with pytest.raises(ReadFailure, match="not completed in time"):  # --login: waits for the user to finish
        read(signin, store, login_wait_s=3)


def test_secret_never_reaches_console_logs_or_state(signin, capsys, monkeypatch):
    for k, v in signin.params.items():
        monkeypatch.setenv(f"DEJIMA_PARAM_{k}", v)
    monkeypatch.setenv("DEJIMA_HOME", str(signin.home))
    import dejima.cli as cli

    for pw in ("wrong-Pass-9", SECRET):
        cr.clear_rejected(signin.home, "ou-idp")
        monkeypatch.setattr(cli, "_credential_store", lambda pw=pw: FakeStore({"ou-idp": (USER, pw)}))
        main(["--config", str(signin.cfg), "--selectors", str(signin.selectors), "--generated", str(signin.gen),
              "pull", "--view", "cle_lectures", "--show", "5"])
    o = capsys.readouterr()
    assert "rejected" in o.err
    blob = o.out + o.err
    for root, _, files in os.walk(signin.home):
        for f in files:
            blob += open(os.path.join(root, f), "rb").read().decode("utf-8", "replace")
    for s in (SECRET, "wrong-Pass-9", USER):
        assert s not in blob


def test_login_definition_is_validated():
    base = {"version": 1, "manifest": "m", "allowed_origins": ["https://app.example"],
            "transit_origins": ["https://idp.example"],
            "login": {"credential": "idp", "form_origin": "https://idp.example",
                      "username": {"css": "#u"}, "password": {"css": "#p"}, "submit": {"css": "#s"}}}
    parse_manifest(base)
    bad = yaml.safe_load(yaml.safe_dump(base))
    bad["login"]["form_origin"] = "https://other.example"
    with pytest.raises(DSLError, match="transit_origins"):
        parse_manifest(bad)
    bad["login"]["form_origin"] = bad["transit_origins"][0] = "http://idp.example"
    with pytest.raises(DSLError, match="https"):
        parse_manifest(bad)


@pytest.mark.skipif(sys.platform != "win32" or not os.environ.get("DEJIMA_TEST_WINCRED"),
                    reason="writes a dummy entry to Windows Credential Manager; opt in with DEJIMA_TEST_WINCRED=1")
def test_windows_credential_store_roundtrip():
    st = cr.WindowsCredentialStore()
    name = "selftest-dummy"
    try:
        assert st.get(name) is None
        st.set(name, "dummy-user", "dummy-ｐａｓｓ-0")
        assert st.get(name) == ("dummy-user", "dummy-ｐａｓｓ-0")
    finally:
        st.delete(name)
    assert st.get(name) is None
