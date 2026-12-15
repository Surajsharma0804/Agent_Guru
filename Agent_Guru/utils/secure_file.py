"""Shared secure-file helpers for Agent Guru.

This module exists to REMOVE duplication, not to add another way of doing
things. Two byte-identical copies of ``_restrict_file_permissions`` lived in
``platform/features/user_memory.py`` and ``speech/biometric/speaker_verifier.py``
(each one's docstring notes the gap was "already found and fixed" in a sibling
module -- which is what copy-paste looks like from the inside). Both now call
the single implementation here, and a third site that had no protection at all
-- ``memory/conversation_memory.py``, which writes the AES-256 key for the
user's entire conversation history -- uses it too.

It also closes a gap every copy shared: they chmod'd the file *after* writing
it, so the data sat on disk under the process umask (commonly world-readable)
for the duration of the write. ``secure_write_bytes`` creates the file
owner-only from its first byte and swaps it into place atomically, so a crash
mid-write cannot truncate the previous contents either.

Security scope:
    Owner-only permissions are defense-in-depth for personal data on a
    shared machine. They are not a boundary against a local attacker running
    as the same user, nor against root/Administrator.

Performance:
    - restrict_file_permissions: one syscall on Unix; one short subprocess on
      Windows, bounded by a 5s timeout.
    - secure_write_bytes: O(n) in the payload, one fsync per write.
"""

from __future__ import annotations

import contextlib
import datetime
import logging
import os
import stat
import sys
import tempfile
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)

#: Owner read/write only (0o600).
OWNER_ONLY = stat.S_IRUSR | stat.S_IWUSR


def _windows_user():
    import win32api
    import win32security

    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32security.TOKEN_QUERY)
    try:
        return win32security.GetTokenInformation(token, win32security.TokenUser)[0]
    finally:
        token.Close()


def _open_private(path: Path) -> int:
    """Create evidence with restrictive access before writing any user data."""
    if sys.platform != "win32":
        return os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, OWNER_ONLY)

    import msvcrt

    import win32file  # type: ignore[import-untyped]
    import win32security as sec

    user = _windows_user()
    acl = sec.ACL()
    acl.AddAccessAllowedAce(sec.ACL_REVISION, win32file.FILE_ALL_ACCESS, user)
    attrs = sec.SECURITY_ATTRIBUTES()
    descriptor = attrs.SECURITY_DESCRIPTOR
    descriptor.SetSecurityDescriptorOwner(user, False)
    descriptor.SetSecurityDescriptorDacl(True, acl, False)
    descriptor.SetSecurityDescriptorControl(sec.SE_DACL_PROTECTED, sec.SE_DACL_PROTECTED)
    handle = win32file.CreateFile(str(path), win32file.GENERIC_WRITE, win32file.FILE_SHARE_READ,
                                  attrs, win32file.CREATE_NEW, win32file.FILE_ATTRIBUTE_NORMAL, None)
    fd = msvcrt.open_osfhandle(int(handle), os.O_WRONLY | os.O_BINARY)
    handle.Detach()
    return fd


def _verify_private(path: Path, original: os.stat_result) -> None:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or not os.path.samestat(info, original):
        raise PermissionError
    if sys.platform != "win32":
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != OWNER_ONLY:
            raise PermissionError
        return

    import win32file
    import win32security as sec

    user = _windows_user()
    sd = sec.GetNamedSecurityInfo(str(path), sec.SE_FILE_OBJECT,
                                  sec.OWNER_SECURITY_INFORMATION | sec.DACL_SECURITY_INFORMATION)
    acl = sd.GetSecurityDescriptorDacl()
    if (sd.GetSecurityDescriptorOwner() != user or not sd.GetSecurityDescriptorControl()[0] & sec.SE_DACL_PROTECTED
            or acl is None or acl.GetAceCount() != 1):
        raise PermissionError
    (kind, flags), mask, principal = acl.GetAce(0)
    if kind != sec.ACCESS_ALLOWED_ACE_TYPE or flags or principal != user or mask != win32file.FILE_ALL_ACCESS:
        raise PermissionError


def preserve_recovery_bytes(path: Path, data: bytes, *, before_publish: Callable[[], None]) -> Path:
    """Publish a verified copy without replacing existing evidence or the source."""
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = _open_private(tmp)
    try:
        with os.fdopen(fd, "wb") as handle:
            original = os.fstat(fd)
            _verify_private(tmp, original)
            if handle.write(data) != len(data):
                raise OSError
            handle.flush()
            os.fsync(fd)
        _verify_private(tmp, original)
        if tmp.read_bytes() != data:
            raise OSError
        stamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%S%fZ")
        while True:
            target = path.with_name(f"{path.stem}.recovery.{stamp}.{uuid.uuid4().hex}{path.suffix}")
            before_publish()
            try:
                os.link(tmp, target)
            except FileExistsError:
                continue
            break
        _verify_private(target, original)
        if target.read_bytes() != data:
            raise OSError
        if sys.platform != "win32":
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        return target
    finally:
        # The published link is permanent, even if final verification failed.
        with contextlib.suppress(OSError):
            tmp.unlink()


def restrict_file_permissions(path: Path) -> None:
    """Best-effort: restrict *path* to owner-only access.

    Unix: chmod 0600.
    Windows: ``icacls`` granting only the current user and removing inherited
    broader ACEs, using the built-in tool so no extra dependency (pywin32) is
    needed. chmod alone is close to a no-op on Windows, which is why the ACL
    path exists at all.

    Failures are logged at debug level and never raise: this is hardening
    layered on top of a save, and it must not be able to fail the save.
    """
    try:
        if os.name != "nt":
            path.chmod(OWNER_ONLY)
            return

        import subprocess  # nosec B404

        user = os.environ.get("USERNAME", "")
        if not user:
            logger.debug("Could not determine USERNAME - skipping Windows ACL restriction")
            return
        subprocess.run(  # nosec B603 B607
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"],
            capture_output=True,
            timeout=5,
            check=False,
        )
    except Exception:
        logger.debug("Best-effort file-permission restriction failed for %s", path, exc_info=True)


def restrict_dir_permissions(path: Path) -> None:
    """Best-effort: restrict a directory to owner-only access (0o700 on Unix).

    A 0600 file inside a 0755 directory is still unreadable by others, but a
    private directory also hides the file's existence, size and mtime -- which
    for a conversation-history store is itself information about the user.
    """
    try:
        if os.name != "nt":
            path.chmod(stat.S_IRWXU)  # 0o700
            return
        restrict_file_permissions(path)
    except Exception:
        logger.debug(
            "Best-effort directory-permission restriction failed for %s", path, exc_info=True,
        )


def secure_write_bytes(path: Path, data: bytes, *, before_replace: Callable[[Path], None] | None = None) -> None:
    """Atomically write *data* to *path*, owner-only from the first byte.

    Why both properties matter together:

    * **Owner-only from the start.** Writing the file and *then* chmod'ing it
      leaves a window in which sensitive bytes are readable under whatever the
      process umask allows. ``tempfile.mkstemp`` creates its file 0600, so the
      data is never on disk under looser permissions.
    * **Atomic replace.** ``Path.write_bytes`` truncates before writing, so a
      crash partway through destroys the previous contents. For an AES-GCM
      blob a truncated file is not partially readable, it is *entirely*
      unreadable -- the whole history would be gone. Writing to a temporary
      file in the same directory and calling ``os.replace`` means a reader
      sees either the old file or the new one, never a torn one.

    ``os.replace`` is atomic on POSIX and on Windows, and the temporary file is
    created in the destination directory so the rename never crosses a
    filesystem boundary.

    Note: the file's bytes are fsync'd, but the parent directory entry is not
    (there is no portable way to fsync a directory on Windows). That guarantees
    readers never observe a torn file; it does not guarantee the rename itself
    survives a power loss on every filesystem.

    If supplied, before_replace receives the prepared temporary path just
    before publication. Raising aborts the replacement and cleans up the file.

    Raises:
        OSError: if the file cannot be written or replaced.

    """
    path.parent.mkdir(parents=True, exist_ok=True)

    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    replaced = False
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        restrict_file_permissions(tmp)
        if before_replace is not None:
            before_replace(tmp)
        os.replace(tmp, path)
        replaced = True
    finally:
        if not replaced:
            with contextlib.suppress(OSError):
                tmp.unlink()

    # Re-apply to the final name: on Windows the ACL is attached to the path,
    # and on Unix this is a cheap idempotent chmod.
    restrict_file_permissions(path)
