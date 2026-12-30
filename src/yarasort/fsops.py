"""Small Linux filesystem primitives with fail-closed overwrite protection."""
from __future__ import annotations

import ctypes
import errno
import os
import stat
import sys
from pathlib import Path

_AT_FDCWD = -100
_RENAME_NOREPLACE = 1

_LIBC = None
_RENAMEAT2 = None
if sys.platform.startswith("linux"):
    try:
        _LIBC = ctypes.CDLL(None, use_errno=True)
        _RENAMEAT2 = getattr(_LIBC, "renameat2", None)
        if _RENAMEAT2 is not None:
            _RENAMEAT2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
            _RENAMEAT2.restype = ctypes.c_int
    except OSError:
        _LIBC = None
        _RENAMEAT2 = None


_UNSUPPORTED_NOREPLACE = {
    errno.EINVAL,
    errno.ENOSYS,
    getattr(errno, "EOPNOTSUPP", errno.ENOTSUP),
    errno.ENOTSUP,
}


def _stat_identity(st: os.stat_result) -> tuple:
    return st.st_dev, st.st_ino, st.st_mode


def _link_unlink_noreplace(source: Path, destination: Path) -> None:
    """Safe same-filesystem fallback when renameat2 flags are unsupported.

    Creating a hard link is atomic and fails with EEXIST rather than replacing
    an existing destination. The source is removed only after both names are
    verified to refer to the same regular-file inode. If unlinking the source
    fails, both names are deliberately retained; data is never discarded.
    """
    source = Path(source)
    destination = Path(destination)
    before = os.stat(source, follow_symlinks=False)
    if not stat.S_ISREG(before.st_mode):
        raise OSError(errno.EINVAL, "safe fallback only supports regular files", os.fspath(source))

    # os.link creates destination atomically and never replaces an existing path.
    # It also fails safely on filesystems that do not support hard links.
    try:
        os.link(source, destination, follow_symlinks=False)
    except OSError as exc:
        if exc.errno in {
            getattr(errno, "EOPNOTSUPP", errno.ENOTSUP),
            errno.ENOTSUP,
            errno.EPERM,
        }:
            raise OSError(
                exc.errno,
                "this filesystem does not support the safe no-overwrite move fallback; source was left untouched",
                os.fspath(source),
                None,
                os.fspath(destination),
            ) from exc
        raise

    linked = os.stat(destination, follow_symlinks=False)
    current_source = os.stat(source, follow_symlinks=False)
    if _stat_identity(linked) != _stat_identity(before) or _stat_identity(current_source) != _stat_identity(linked):
        # The source path changed during the operation. Leave both entries in
        # place rather than unlinking a path that may now refer to other data.
        raise OSError(errno.ESTALE, "source changed during safe move; both paths were retained", os.fspath(source))

    # If this fails, destination is a second hard link and the source remains.
    # The caller reports the operation as failed, allowing the user to inspect it.
    os.unlink(source)


def rename_noreplace(source: Path, destination: Path) -> None:
    """Move a regular file without replacing an existing destination.

    Prefer Linux ``renameat2(RENAME_NOREPLACE)``. Some filesystems and older
    kernels reject that flag with EINVAL/ENOSYS/EOPNOTSUPP. On those systems,
    fall back to an atomic hard-link creation followed by source unlink. The
    fallback is limited to same-filesystem regular files. It never copies data,
    never replaces an existing destination, and leaves both names intact if
    the source cannot safely be removed.

    Cross-filesystem moves remain intentionally unsupported.
    """
    source = Path(source)
    destination = Path(destination)
    if not sys.platform.startswith("linux"):
        raise OSError(errno.ENOTSUP, "safe no-overwrite moves require Linux", os.fspath(source))

    source_metadata = os.stat(source, follow_symlinks=False)
    if not stat.S_ISREG(source_metadata.st_mode):
        raise OSError(errno.EINVAL, "safe moves only support regular files", os.fspath(source))

    if _RENAMEAT2 is None:
        _link_unlink_noreplace(source, destination)
        return

    result = _RENAMEAT2(
        _AT_FDCWD,
        os.fsencode(os.fspath(source)),
        _AT_FDCWD,
        os.fsencode(os.fspath(destination)),
        _RENAME_NOREPLACE,
    )
    if result == 0:
        return

    error_number = ctypes.get_errno()
    if error_number in _UNSUPPORTED_NOREPLACE:
        _link_unlink_noreplace(source, destination)
        return

    raise OSError(
        error_number,
        os.strerror(error_number),
        os.fspath(source),
        None,
        os.fspath(destination),
    )
