"""Sign-in credentials in the operating system's credential store (design decision D35).

* Secrets live only in the OS store of the logged-in user (Windows Credential Manager,
  protected with DPAPI, persisted per machine - not roaming). Never in files, configs,
  params, environment variables, logs or the shared folder.
* They are entered only through an interactive prompt (``dejima credentials set``);
  there is no argv / env / file input path.
* The driver fetches a secret only immediately before filling a sign-in form whose
  origin is declared in the locator manifest (see ``drivers/browser.py``).
* After a rejected automatic sign-in a marker (no secret in it) blocks further
  automatic attempts until the credential is set again - repeated wrong attempts
  could lock the account.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

from .adapter import Blocked

_NAME = re.compile(r"^[A-Za-z0-9_.\-]+$")
_PREFIX = "dejima:"


def check_name(name: str) -> str:
    if not _NAME.match(name or ""):
        raise ValueError(f"bad credential name {name!r}")
    return name


class WindowsCredentialStore:
    """Generic credentials in Windows Credential Manager (CredReadW / CredWriteW / CredDeleteW)."""

    CRED_TYPE_GENERIC = 1
    CRED_PERSIST_LOCAL_MACHINE = 2
    ERROR_NOT_FOUND = 1168

    def __init__(self):
        if sys.platform != "win32":
            raise Blocked("no supported OS credential store on this platform")
        import ctypes
        from ctypes import wintypes

        class FILETIME(ctypes.Structure):
            _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]

        class CREDENTIALW(ctypes.Structure):
            _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
                        ("Comment", wintypes.LPWSTR), ("LastWritten", FILETIME),
                        ("CredentialBlobSize", wintypes.DWORD), ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                        ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD),
                        ("Attributes", ctypes.c_void_p), ("TargetAlias", wintypes.LPWSTR),
                        ("UserName", wintypes.LPWSTR)]

        adv = ctypes.WinDLL("advapi32", use_last_error=True)
        self._read = adv.CredReadW
        self._read.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                               ctypes.POINTER(ctypes.POINTER(CREDENTIALW))]
        self._read.restype = wintypes.BOOL
        self._write = adv.CredWriteW
        self._write.argtypes = [ctypes.POINTER(CREDENTIALW), wintypes.DWORD]
        self._write.restype = wintypes.BOOL
        self._delete = adv.CredDeleteW
        self._delete.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
        self._delete.restype = wintypes.BOOL
        self._free = adv.CredFree
        self._free.argtypes = [ctypes.c_void_p]
        self._ct, self._CRED = ctypes, CREDENTIALW

    def _target(self, name):
        return _PREFIX + check_name(name)

    def get(self, name: str) -> tuple[str, str] | None:
        ct = self._ct
        p = ct.POINTER(self._CRED)()
        if not self._read(self._target(name), self.CRED_TYPE_GENERIC, 0, ct.byref(p)):
            if ct.get_last_error() == self.ERROR_NOT_FOUND:
                return None
            raise Blocked("credential store not readable")
        try:
            c = p.contents
            blob = ct.string_at(c.CredentialBlob, c.CredentialBlobSize)
            return (c.UserName or ""), blob.decode("utf-16-le")
        finally:
            self._free(p)

    def exists(self, name: str) -> bool:
        return self.get(name) is not None

    def set(self, name: str, user: str, secret: str) -> None:
        ct = self._ct
        data = secret.encode("utf-16-le")
        buf = (ct.c_ubyte * max(1, len(data))).from_buffer_copy(data or b"\0")
        c = self._CRED()
        c.Type = self.CRED_TYPE_GENERIC
        c.TargetName = self._target(name)
        c.Comment = "dejima sign-in credential"
        c.CredentialBlobSize = len(data)
        c.CredentialBlob = ct.cast(buf, ct.POINTER(ct.c_ubyte))
        c.Persist = self.CRED_PERSIST_LOCAL_MACHINE
        c.UserName = user
        ok = self._write(ct.byref(c), 0)
        ct.memset(buf, 0, len(data))
        if not ok:
            raise Blocked("credential store not writable")

    def delete(self, name: str) -> bool:
        if self._delete(self._target(name), self.CRED_TYPE_GENERIC, 0):
            return True
        if self._ct.get_last_error() == self.ERROR_NOT_FOUND:
            return False
        raise Blocked("credential store: delete failed")


def default_store():
    """The OS credential store, or None where none is supported (automatic sign-in then stays off)."""
    try:
        return WindowsCredentialStore()
    except Blocked:
        return None


# ------------------------------------------------------------------ rejected-attempt marker
def _marker(state_dir, name) -> Path | None:
    return None if state_dir is None else Path(state_dir) / "login-rejected" / check_name(name)


def is_rejected(state_dir, name) -> bool:
    m = _marker(state_dir, name)
    return bool(m and m.exists())


def mark_rejected(state_dir, name) -> None:
    m = _marker(state_dir, name)
    if m:
        m.parent.mkdir(parents=True, exist_ok=True)
        m.write_text("automatic sign-in was rejected; run `dejima credentials set` to re-enable\n", encoding="utf-8")


def clear_rejected(state_dir, name) -> None:
    m = _marker(state_dir, name)
    if m and m.exists():
        m.unlink()
