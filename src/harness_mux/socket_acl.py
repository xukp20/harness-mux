"""Platform-aware inspection and hardening for local AF_UNIX socket directories.

Codex's native ``app-server --listen unix://...`` strictly validates that the
socket directory is owned by and accessible only to the current user:
- On Windows (``codex-rs/uds/src/windows_socket_validation.rs``): not a reparse
  point/junction, owned by the current user SID, protected DACL, and **exactly
  one** standard ``ACCESS_ALLOWED_ACE`` for the current user SID with
  ``OI|CI`` flags (``0x03``) and ``FILE_ALL_ACCESS`` (``0x001F01FF``).
- On POSIX: not a symlink, directory owned by the current UID, mode ``0700``.

On Windows, ``icacls /inheritance:r /grant:r *SID:(OI)(CI)F`` strips inherited
entries but leaves pre-existing explicit ACEs (such as ``NT AUTHORITY\\SYSTEM``
or ``BUILTIN\\Administrators``) untouched. We instead replace the DACL (and
owner when needed) atomically via Win32 ``SetNamedSecurityInfoW`` using SDDL
``D:P(A;OICI;FA;;;<sid>)`` and re-verify against the exact native predicate.
"""
from __future__ import annotations

import csv
import ctypes
import os
from pathlib import Path
import stat
import subprocess
from typing import Any

from .state import private_dir

WELL_KNOWN_SIDS: dict[str, str] = {
    "S-1-1-0": "Everyone",
    "S-1-5-7": "ANONYMOUS LOGON",
    "S-1-5-11": "NT AUTHORITY\\Authenticated Users",
    "S-1-5-18": "NT AUTHORITY\\SYSTEM",
    "S-1-5-19": "NT AUTHORITY\\LOCAL SERVICE",
    "S-1-5-20": "NT AUTHORITY\\NETWORK SERVICE",
    "S-1-5-32-544": "BUILTIN\\Administrators",
    "S-1-5-32-545": "BUILTIN\\Users",
    "S-1-5-32-546": "BUILTIN\\Guests",
}

_SE_FILE_OBJECT = 1
_OWNER_SECURITY_INFORMATION = 0x00000001
_DACL_SECURITY_INFORMATION = 0x00000004
_PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
_SE_DACL_PROTECTED = 0x1000
_SDDL_REVISION_1 = 1
_ACL_SIZE_INFORMATION = 2
_ACCESS_ALLOWED_ACE_TYPE = 0x00
_ACCESS_ALLOWED_OBJECT_ACE_TYPE = 0x05
_ACCESS_ALLOWED_CALLBACK_ACE_TYPE = 0x09
_ACCESS_ALLOWED_CALLBACK_OBJECT_ACE_TYPE = 0x0B
_ACE_OBJECT_TYPE_PRESENT = 0x00000001
_ACE_INHERITED_OBJECT_TYPE_PRESENT = 0x00000002
_OBJECT_INHERIT_ACE = 0x01
_CONTAINER_INHERIT_ACE = 0x02
_REQUIRED_ACE_FLAGS = _OBJECT_INHERIT_ACE | _CONTAINER_INHERIT_ACE
_FILE_ALL_ACCESS = 0x001F01FF
_FILE_ATTRIBUTE_REPARSE_POINT = 0x00000400
_TOKEN_QUERY = 0x0008
_TOKEN_USER = 1
_TOKEN_ELEVATION = 20
_ERROR_SUCCESS = 0
_ERROR_INSUFFICIENT_BUFFER = 122


class SocketAclError(RuntimeError):
    """Raised when a socket directory cannot be made private to the current user."""

    def __init__(self, message: str, *, status: dict[str, Any] | None = None):
        super().__init__(message)
        self.status = status


def format_sid(sid: str) -> str:
    label = WELL_KNOWN_SIDS.get(sid.upper())
    return f"{label} ({sid})" if label else sid


def _is_windows() -> bool:
    return os.name == "nt"


def _is_reparse_point(path: Path) -> bool:
    """Detect symlinks on all OSes and NTFS junctions/reparse points on Windows."""
    if path.is_symlink():
        return True
    try:
        st = path.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    if _is_windows():
        return bool(getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT)
    return False


def _windows_remediation(path: Path) -> str:
    return (
        f"Remove '{path}' so harness-mux can recreate it cleanly, or set "
        f"HMUX_RUNTIME_DIR to a user-private folder outside %TEMP%."
    )


def _posix_remediation(path: Path) -> str:
    return (
        f"Ensure '{path}' is a directory owned by your user with mode 0700 "
        f"(chmod 700 '{path}'), or remove it and retry."
    )


def _win32_apis():
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = wintypes.BOOL

    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL

    advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL

    advapi32.ConvertStringSidToSidW.argtypes = [
        wintypes.LPCWSTR,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.ConvertStringSidToSidW.restype = wintypes.BOOL

    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.ULONG),
    ]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL

    advapi32.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.BOOL),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.BOOL),
    ]
    advapi32.GetSecurityDescriptorDacl.restype = wintypes.BOOL

    advapi32.GetSecurityDescriptorControl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.WORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetSecurityDescriptorControl.restype = wintypes.BOOL

    advapi32.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD

    advapi32.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    advapi32.SetNamedSecurityInfoW.restype = wintypes.DWORD

    advapi32.GetAclInformation.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    advapi32.GetAclInformation.restype = wintypes.BOOL

    advapi32.GetAce.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetAce.restype = wintypes.BOOL

    return advapi32, kernel32


def _sid_ptr_to_string(advapi32, kernel32, sid_ptr: ctypes.c_void_p) -> str:
    str_ptr = ctypes.c_void_p()
    if not advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(str_ptr)):
        err = ctypes.get_last_error()
        raise OSError(err, f"ConvertSidToStringSidW failed (Win32 error {err})")
    try:
        return ctypes.wstring_at(str_ptr.value)
    finally:
        if str_ptr.value:
            kernel32.LocalFree(str_ptr)


def windows_is_elevated() -> bool | None:
    """Return True if running with an elevated (Admin) Windows token, False if standard, None on non-Windows/error."""
    if not _is_windows():
        return None
    try:
        from ctypes import wintypes

        class _TOKEN_ELEVATION_STRUCT(ctypes.Structure):
            _fields_ = [("TokenIsElevated", wintypes.DWORD)]

        advapi32, kernel32 = _win32_apis()
        token = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(
            kernel32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)
        ):
            return None
        try:
            elevation = _TOKEN_ELEVATION_STRUCT()
            returned = wintypes.DWORD(0)
            ok = advapi32.GetTokenInformation(
                token,
                _TOKEN_ELEVATION,
                ctypes.byref(elevation),
                ctypes.sizeof(elevation),
                ctypes.byref(returned),
            )
            if not ok or returned.value < ctypes.sizeof(elevation):
                return None
            return bool(elevation.TokenIsElevated)
        finally:
            kernel32.CloseHandle(token)
    except Exception:
        return None


def _windows_current_user_sid() -> str:
    """Return the current Windows user SID via Win32 token API (fallback: whoami)."""
    try:
        from ctypes import wintypes

        class _SID_AND_ATTRIBUTES(ctypes.Structure):
            _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

        advapi32, kernel32 = _win32_apis()
        token = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(
            kernel32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)
        ):
            raise OSError(ctypes.get_last_error(), "OpenProcessToken failed")
        try:
            needed = wintypes.DWORD(0)
            advapi32.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(needed))
            err = ctypes.get_last_error()
            if err != _ERROR_INSUFFICIENT_BUFFER or not needed.value:
                raise OSError(err, f"GetTokenInformation size query failed (Win32 error {err})")
            buf = ctypes.create_string_buffer(needed.value)
            if not advapi32.GetTokenInformation(
                token, _TOKEN_USER, buf, needed.value, ctypes.byref(needed)
            ):
                err = ctypes.get_last_error()
                raise OSError(err, f"GetTokenInformation failed (Win32 error {err})")
            user = _SID_AND_ATTRIBUTES.from_buffer(buf)
            return _sid_ptr_to_string(advapi32, kernel32, ctypes.c_void_p(user.Sid))
        finally:
            kernel32.CloseHandle(token)
    except Exception:
        kwargs: dict[str, Any] = {}
        if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
            kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        identity = subprocess.run(
            ["whoami", "/user", "/fo", "csv", "/nh"],
            capture_output=True,
            text=True,
            check=True,
            **kwargs,
        )
        return next(csv.reader(identity.stdout.strip().splitlines()))[-1]


def evaluate_windows_dacl(
    path: Path,
    *,
    expected_sid: str,
    owner_sid: str | None,
    protected: bool,
    null_dacl: bool,
    aces: list[dict[str, Any]],
) -> dict[str, Any]:
    """Pure predicate matching native Codex's Windows socket-directory validation.

    Requires:
    - Owner SID == expected_sid
    - SE_DACL_PROTECTED is set and DACL is non-null
    - Exactly one ACE, which is ACCESS_ALLOWED_ACE_TYPE (0), with
      AceFlags == OI|CI (0x03), Mask == FILE_ALL_ACCESS (0x001F01FF),
      and SID == expected_sid.
    """
    expected_upper = expected_sid.upper()
    owner_matches = bool(owner_sid and owner_sid.upper() == expected_upper)
    unexpected: list[str] = []
    seen_unexpected: set[str] = set()

    def _add(item: str) -> None:
        if item not in seen_unexpected:
            seen_unexpected.add(item)
            unexpected.append(item)

    exact_single_match = False

    if null_dacl:
        _add("Everyone (NULL DACL)")
    else:
        for ace in aces:
            ace_type = ace.get("type")
            ace_flags = ace.get("flags", 0)
            ace_mask = ace.get("mask", 0)
            ace_sid = ace.get("sid")
            if ace_sid is None:
                _add(ace.get("label") or f"unrecognized-ace (type={ace_type})")
                continue
            if ace_sid.upper() != expected_upper:
                _add(format_sid(ace_sid))
                continue
            if ace_type != _ACCESS_ALLOWED_ACE_TYPE:
                _add(f"current user non-standard ACE (type={ace_type})")
            elif ace_flags != _REQUIRED_ACE_FLAGS:
                _add(f"current user ACE flags 0x{ace_flags:02x} (expected 0x{_REQUIRED_ACE_FLAGS:02x})")
            elif ace_mask != _FILE_ALL_ACCESS:
                _add(f"current user ACE mask 0x{ace_mask:08x} (expected 0x{_FILE_ALL_ACCESS:08x})")

        if len(aces) == 0:
            _add("empty DACL (no ACE for current user)")
        elif len(aces) > 1 and not unexpected:
            _add(f"multiple ACEs ({len(aces)}) for current user")
        elif len(aces) == 1 and not unexpected:
            only = aces[0]
            exact_single_match = (
                only.get("type") == _ACCESS_ALLOWED_ACE_TYPE
                and only.get("flags") == _REQUIRED_ACE_FLAGS
                and only.get("mask") == _FILE_ALL_ACCESS
                and isinstance(only.get("sid"), str)
                and only["sid"].upper() == expected_upper
            )

    is_private = (
        owner_matches
        and protected
        and not null_dacl
        and exact_single_match
        and not unexpected
    )
    return {
        "path": str(path),
        "platform": "windows",
        "private": is_private,
        "ownerMatches": owner_matches,
        "owner": format_sid(owner_sid) if owner_sid else None,
        "protected": protected,
        "unexpectedPrincipals": unexpected,
        "repaired": False,
        "removedPrincipals": [],
        "error": None,
        "remediation": None if is_private else _windows_remediation(path),
    }


def _windows_inspect_acl(path: Path, expected_sid: str) -> dict[str, Any]:
    """Read-only inspection of a Windows directory's owner and DACL."""
    from ctypes import wintypes

    class _ACL_SIZE_INFO(ctypes.Structure):
        _fields_ = [
            ("AceCount", wintypes.DWORD),
            ("AclBytesInUse", wintypes.DWORD),
            ("AclBytesFree", wintypes.DWORD),
        ]

    advapi32, kernel32 = _win32_apis()
    owner_sid = ctypes.c_void_p()
    dacl = ctypes.c_void_p()
    sd = ctypes.c_void_p()
    rc = advapi32.GetNamedSecurityInfoW(
        str(path),
        _SE_FILE_OBJECT,
        _OWNER_SECURITY_INFORMATION | _DACL_SECURITY_INFORMATION,
        ctypes.byref(owner_sid),
        None,
        ctypes.byref(dacl),
        None,
        ctypes.byref(sd),
    )
    if rc != _ERROR_SUCCESS:
        raise OSError(rc, f"GetNamedSecurityInfoW failed (Win32 error {rc})")
    try:
        owner_str = _sid_ptr_to_string(advapi32, kernel32, owner_sid) if owner_sid.value else None
        control = wintypes.WORD(0)
        revision = wintypes.DWORD(0)
        protected = False
        if advapi32.GetSecurityDescriptorControl(sd, ctypes.byref(control), ctypes.byref(revision)):
            protected = bool(control.value & _SE_DACL_PROTECTED)

        null_dacl = not bool(dacl.value)
        aces: list[dict[str, Any]] = []
        if not null_dacl:
            info = _ACL_SIZE_INFO()
            if not advapi32.GetAclInformation(
                dacl, ctypes.byref(info), ctypes.sizeof(info), _ACL_SIZE_INFORMATION
            ):
                err = ctypes.get_last_error()
                raise OSError(err, f"GetAclInformation failed (Win32 error {err})")
            for idx in range(info.AceCount):
                ace_ptr = ctypes.c_void_p()
                if not advapi32.GetAce(dacl, idx, ctypes.byref(ace_ptr)) or not ace_ptr.value:
                    err = ctypes.get_last_error()
                    raise OSError(err, f"GetAce({idx}) failed (Win32 error {err})")
                ace_type = ctypes.c_ubyte.from_address(ace_ptr.value).value
                ace_flags = ctypes.c_ubyte.from_address(ace_ptr.value + 1).value
                ace_size = ctypes.c_uint16.from_address(ace_ptr.value + 2).value
                ace_mask = ctypes.c_uint32.from_address(ace_ptr.value + 4).value if ace_size >= 8 else 0
                sid_offset: int | None = None
                if ace_type in (_ACCESS_ALLOWED_ACE_TYPE, _ACCESS_ALLOWED_CALLBACK_ACE_TYPE):
                    sid_offset = 8
                elif ace_type in (_ACCESS_ALLOWED_OBJECT_ACE_TYPE, _ACCESS_ALLOWED_CALLBACK_OBJECT_ACE_TYPE):
                    if ace_size >= 12:
                        flags = ctypes.c_uint32.from_address(ace_ptr.value + 8).value
                        sid_offset = 12
                        if flags & _ACE_OBJECT_TYPE_PRESENT:
                            sid_offset += 16
                        if flags & _ACE_INHERITED_OBJECT_TYPE_PRESENT:
                            sid_offset += 16
                if sid_offset is None or sid_offset >= ace_size:
                    aces.append({
                        "type": ace_type,
                        "flags": ace_flags,
                        "mask": ace_mask,
                        "sid": None,
                        "label": f"non-allow-ace (type={ace_type})" if sid_offset is None else f"unrecognized-allow-ace (type={ace_type})",
                    })
                    continue
                ace_sid = _sid_ptr_to_string(
                    advapi32, kernel32, ctypes.c_void_p(ace_ptr.value + sid_offset)
                )
                aces.append({
                    "type": ace_type,
                    "flags": ace_flags,
                    "mask": ace_mask,
                    "sid": ace_sid,
                })

        return evaluate_windows_dacl(
            path,
            expected_sid=expected_sid,
            owner_sid=owner_str,
            protected=protected,
            null_dacl=null_dacl,
            aces=aces,
        )
    finally:
        if sd.value:
            kernel32.LocalFree(sd)


def _windows_apply_private_acl(path: Path, sid: str, *, set_owner: bool = False) -> None:
    """Atomically replace a directory's DACL (and owner if requested) in one Win32 call."""
    from ctypes import wintypes

    advapi32, kernel32 = _win32_apis()

    owner_ptr = ctypes.c_void_p()
    sd = ctypes.c_void_p()
    try:
        if set_owner:
            if not advapi32.ConvertStringSidToSidW(sid, ctypes.byref(owner_ptr)):
                err = ctypes.get_last_error()
                raise OSError(err, f"ConvertStringSidToSidW failed (Win32 error {err})")

        sddl = f"D:P(A;OICI;FA;;;{sid})"
        if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, _SDDL_REVISION_1, ctypes.byref(sd), None
        ):
            err = ctypes.get_last_error()
            raise OSError(err, f"ConvertStringSecurityDescriptorToSecurityDescriptorW failed (Win32 error {err})")

        dacl_present = wintypes.BOOL(0)
        dacl = ctypes.c_void_p()
        dacl_defaulted = wintypes.BOOL(0)
        if not advapi32.GetSecurityDescriptorDacl(
            sd, ctypes.byref(dacl_present), ctypes.byref(dacl), ctypes.byref(dacl_defaulted)
        ) or not dacl_present.value or not dacl.value:
            raise OSError("Constructed security descriptor is missing a DACL")

        sec_info = _DACL_SECURITY_INFORMATION | _PROTECTED_DACL_SECURITY_INFORMATION
        if set_owner:
            sec_info |= _OWNER_SECURITY_INFORMATION

        rc = advapi32.SetNamedSecurityInfoW(
            str(path),
            _SE_FILE_OBJECT,
            sec_info,
            owner_ptr if set_owner else None,
            None,
            dacl,
            None,
        )
        if rc != _ERROR_SUCCESS:
            raise OSError(rc, f"SetNamedSecurityInfoW failed (Win32 error {rc})")
    finally:
        if sd.value:
            kernel32.LocalFree(sd)
        if owner_ptr.value:
            kernel32.LocalFree(owner_ptr)


def _posix_inspect_acl(path: Path) -> dict[str, Any]:
    st = path.lstat()
    if not stat.S_ISDIR(st.st_mode):
        return {
            "path": str(path),
            "platform": "posix",
            "private": False,
            "ownerMatches": False,
            "protected": True,
            "unexpectedPrincipals": ["not a directory"],
            "repaired": False,
            "removedPrincipals": [],
            "error": f"Runtime socket path '{path}' exists and is not a directory",
            "remediation": _posix_remediation(path),
        }
    uid = os.getuid() if hasattr(os, "getuid") else st.st_uid
    owner_matches = st.st_uid == uid
    mode = stat.S_IMODE(st.st_mode)
    unexpected: list[str] = []
    if mode & 0o077:
        unexpected.append(f"group/other mode bits (0o{mode:03o})")
    if (mode & 0o700) != 0o700:
        unexpected.append(f"missing owner rwx bits (0o{mode:03o})")
    is_private = owner_matches and not unexpected
    return {
        "path": str(path),
        "platform": "posix",
        "private": is_private,
        "ownerMatches": owner_matches,
        "protected": True,
        "unexpectedPrincipals": unexpected,
        "repaired": False,
        "removedPrincipals": [],
        "error": None,
        "remediation": None if is_private else _posix_remediation(path),
    }


def _reparse_error_status(path: Path, platform_name: str) -> dict[str, Any]:
    label = "symbolic link or junction" if platform_name == "windows" else "symbolic link"
    return {
        "path": str(path),
        "platform": platform_name,
        "private": False,
        "ownerMatches": False,
        "protected": False,
        "unexpectedPrincipals": [label],
        "repaired": False,
        "removedPrincipals": [],
        "error": f"Runtime socket directory must not be a {label}",
        "remediation": f"Remove {label} '{path}' and retry.",
    }


def inspect_socket_directory(path: Path) -> dict[str, Any]:
    """Read-only inspection of whether an existing socket directory is private."""
    platform_name = "windows" if _is_windows() else "posix"
    if _is_reparse_point(path):
        return _reparse_error_status(path, platform_name)
    if not path.exists():
        return {
            "path": str(path),
            "platform": platform_name,
            "exists": False,
            "private": True,
            "ownerMatches": True,
            "protected": True,
            "unexpectedPrincipals": [],
            "repaired": False,
            "removedPrincipals": [],
            "error": None,
            "remediation": None,
        }
    try:
        st = path.lstat()
    except OSError as error:
        return {
            "path": str(path),
            "platform": platform_name,
            "private": False,
            "ownerMatches": False,
            "protected": False,
            "unexpectedPrincipals": [],
            "repaired": False,
            "removedPrincipals": [],
            "error": str(error),
            "remediation": _windows_remediation(path) if _is_windows() else _posix_remediation(path),
        }
    if not stat.S_ISDIR(st.st_mode):
        return {
            "path": str(path),
            "platform": platform_name,
            "private": False,
            "ownerMatches": False,
            "protected": False,
            "unexpectedPrincipals": ["not a directory"],
            "repaired": False,
            "removedPrincipals": [],
            "error": f"Runtime socket path '{path}' exists and is not a directory",
            "remediation": _windows_remediation(path) if _is_windows() else _posix_remediation(path),
        }
    if _is_windows():
        try:
            sid = _windows_current_user_sid()
            return _windows_inspect_acl(path, sid)
        except Exception as error:
            return {
                "path": str(path),
                "platform": "windows",
                "private": False,
                "ownerMatches": False,
                "protected": False,
                "unexpectedPrincipals": [],
                "repaired": False,
                "removedPrincipals": [],
                "error": str(error),
                "remediation": _windows_remediation(path),
            }
    return _posix_inspect_acl(path)


def _format_failure_message(status: dict[str, Any]) -> str:
    parts: list[str] = []
    if not status.get("ownerMatches"):
        owner = status.get("owner")
        parts.append(f"owner is {owner}" if owner else "owner is not the current user")
    unexpected = status.get("unexpectedPrincipals") or []
    if unexpected:
        parts.append("ACL includes " + ", ".join(unexpected))
    if not status.get("protected", True):
        parts.append("DACL inheritance is still enabled")
    if status.get("error"):
        parts.append(str(status["error"]))
    detail = "; ".join(parts) if parts else "directory permissions are not private"
    remediation = status.get("remediation")
    suffix = f" {remediation}" if remediation else ""
    return f"Runtime socket directory '{status['path']}' is not private to the current user ({detail}).{suffix}"


def _ensure_dir_or_raise(path: Path, platform_name: str) -> None:
    try:
        private_dir(path)
    except OSError as error:
        remediation = _windows_remediation(path) if platform_name == "windows" else _posix_remediation(path)
        status = {
            "path": str(path),
            "platform": platform_name,
            "private": False,
            "ownerMatches": False,
            "protected": False,
            "unexpectedPrincipals": [],
            "repaired": False,
            "removedPrincipals": [],
            "error": str(error),
            "remediation": remediation,
        }
        msg = _format_failure_message(status)
        status["error"] = msg
        raise SocketAclError(msg, status=status) from error


def ensure_private_socket_directory(path: Path) -> dict[str, Any]:
    """Create (if missing), harden, and verify a private socket directory.

    Automatically repairs pre-existing directories that carry leftover explicit
    or inherited ACEs (for example ``NT AUTHORITY\\SYSTEM`` and
    ``BUILTIN\\Administrators`` on Windows). Raises ``SocketAclError`` with a
    structured ``status`` report if the directory still cannot be made private.
    """
    platform_name = "windows" if _is_windows() else "posix"
    if _is_reparse_point(path):
        status = _reparse_error_status(path, platform_name)
        raise SocketAclError(status["error"], status=status)

    existed_before = path.exists()
    if existed_before:
        try:
            st = path.lstat()
        except OSError as error:
            status = inspect_socket_directory(path)
            raise SocketAclError(_format_failure_message(status), status=status) from error
        if not stat.S_ISDIR(st.st_mode):
            status = inspect_socket_directory(path)
            msg = _format_failure_message(status)
            status["error"] = msg
            raise SocketAclError(msg, status=status)

    before: dict[str, Any] | None = None

    if not _is_windows():
        if existed_before:
            before = _posix_inspect_acl(path)
        _ensure_dir_or_raise(path, "posix")
        after = _posix_inspect_acl(path)
        if not after["private"] and after["ownerMatches"]:
            try:
                os.chmod(path, 0o700)
            except OSError as error:
                after["error"] = str(error)
            else:
                after = _posix_inspect_acl(path)
        if not after["private"]:
            msg = _format_failure_message(after)
            after["error"] = msg
            raise SocketAclError(msg, status=after)
        if before is not None and not before["private"]:
            after["repaired"] = True
            after["removedPrincipals"] = list(before.get("unexpectedPrincipals") or [])
        return after

    sid = _windows_current_user_sid()
    if existed_before:
        try:
            before = _windows_inspect_acl(path, sid)
        except Exception:
            before = None
    _ensure_dir_or_raise(path, "windows")

    if _is_reparse_point(path):
        status = _reparse_error_status(path, "windows")
        raise SocketAclError(status["error"], status=status)

    current = before
    if current is None:
        try:
            current = _windows_inspect_acl(path, sid)
        except Exception:
            current = None

    if current is not None and current["private"]:
        return current

    apply_error: str | None = None
    try:
        need_owner = not (current and current.get("ownerMatches"))
        _windows_apply_private_acl(path, sid, set_owner=need_owner)
    except Exception as error:
        apply_error = str(error)

    try:
        after = _windows_inspect_acl(path, sid)
    except Exception as error:
        err_text = apply_error or str(error)
        failed = {
            "path": str(path),
            "platform": "windows",
            "private": False,
            "ownerMatches": False,
            "protected": False,
            "unexpectedPrincipals": list((current or {}).get("unexpectedPrincipals") or []),
            "repaired": False,
            "removedPrincipals": [],
            "error": err_text,
            "remediation": _windows_remediation(path),
        }
        msg = _format_failure_message(failed)
        failed["error"] = msg
        raise SocketAclError(msg, status=failed) from error

    if not after["private"]:
        if apply_error:
            after["error"] = apply_error
        msg = _format_failure_message(after)
        after["error"] = msg
        raise SocketAclError(msg, status=after)

    if existed_before and (current is None or not current["private"]):
        after["repaired"] = True
        after["removedPrincipals"] = list((current or {}).get("unexpectedPrincipals") or [])
    return after
