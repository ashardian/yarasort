"""Finding files, planning moves (collision-safe) and applying them."""
from __future__ import annotations

import fnmatch
import hashlib
import errno
import logging
import os
import stat
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from .classify import Classifier
from .config import Config, render_layout
from .fsops import rename_noreplace
from .journal import Journal

log = logging.getLogger("yarasort")

# Sorting these would be dangerous or pointless, so yarasort refuses outright.
_REFUSE_EXACT = {"/", "/home", "/mnt", "/media", "/opt", "/srv", "/tmp", "/var", "/root", "/run"}
_REFUSE_UNDER = ("/bin", "/boot", "/dev", "/etc", "/lib", "/lib32", "/lib64",
                 "/libx32", "/proc", "/sbin", "/sys", "/usr")


class UnsafeTargetError(Exception):
    """The folder is one that must never be bulk-sorted."""


def check_safe_target(base: Path) -> Path:
    p = base.expanduser().resolve()
    s = str(p)
    if not p.is_dir():
        raise UnsafeTargetError(f"not a folder: {p}")
    if s in _REFUSE_EXACT or any(s == r or s.startswith(r + "/") for r in _REFUSE_UNDER):
        raise UnsafeTargetError(f"refusing to sort {p}: system or top-level directory")
    home = Path.home().resolve()
    if p == home or p in home.parents:
        raise UnsafeTargetError(
            f"refusing to sort {p}: it is your home directory (or contains it). "
            "Point yarasort at a specific folder such as ~/Downloads."
        )
    return p


def sha256_file(path: Path, cancelled: Optional[Callable[[], bool]] = None) -> str:
    """Hash a file without loading it into memory.

    ``hashlib.file_digest`` uses an efficient buffered implementation when no
    cancellation callback is needed. Chunked reads retain Python 3.9/3.10
    compatibility and provide cancellation checkpoints for GUI duplicate scans.
    A before/after stat check detects common changes during the read.
    """
    h = hashlib.sha256()
    # O_NOFOLLOW prevents a path replaced by a symlink between enumeration and
    # hashing from redirecting the operation to an unrelated private file.
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as fh:
        before = os.fstat(fh.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise OSError(errno.EINVAL, "not a regular file", os.fspath(path))
        file_digest = getattr(hashlib, "file_digest", None)
        if file_digest is not None and cancelled is None:
            digest = file_digest(fh, "sha256")
        else:
            # Chunked mode also provides cancellation checkpoints for the GUI.
            while True:
                if cancelled and cancelled():
                    raise InterruptedError("file hashing cancelled")
                chunk = fh.read(1 << 20)
                if not chunk:
                    break
                h.update(chunk)
            digest = h
        after = os.fstat(fh.fileno())
    if _stat_identity(before) != _stat_identity(after):
        raise OSError(f"file changed while it was being read: {path}")
    return digest.hexdigest()


def _stat_identity(st: os.stat_result) -> tuple:
    """Stable identity fields used to detect common concurrent modifications."""
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _sample_fingerprint(path: Path, size: int, sample_bytes: int = 64 * 1024) -> str:
    """Fingerprint file edges to avoid fully hashing obviously different files.

    This is only a pre-filter. Any reported duplicate is still verified with a
    complete SHA-256 digest, so matching samples can never create a false
    duplicate result.
    """
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    h = hashlib.sha256()
    h.update(size.to_bytes(16, "big", signed=False))
    with os.fdopen(fd, "rb") as fh:
        before = os.fstat(fh.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise OSError(errno.EINVAL, "not a regular file", os.fspath(path))
        if before.st_size != size:
            raise OSError(errno.ESTALE, "file size changed before fingerprinting", os.fspath(path))
        head = fh.read(sample_bytes)
        h.update(head)
        if size > sample_bytes:
            fh.seek(max(0, size - sample_bytes), os.SEEK_SET)
            h.update(fh.read(sample_bytes))
        after = os.fstat(fh.fileno())
    if _stat_identity(before) != _stat_identity(after):
        raise OSError(f"file changed while it was being inspected: {path}")
    return h.hexdigest()


def same_content(a: Path, b: Path) -> bool:
    try:
        a_stat = a.lstat()
        b_stat = b.lstat()
        if not (stat.S_ISREG(a_stat.st_mode) and stat.S_ISREG(b_stat.st_mode)):
            return False
        if a_stat.st_size != b_stat.st_size:
            return False
        # A cheap edge filter prevents reading two very large, same-sized files
        # in full when their content is already clearly different. Matching
        # samples are never accepted as proof; SHA-256 still verifies equality.
        size = a_stat.st_size
        if size > 128 * 1024:
            if _sample_fingerprint(a, size) != _sample_fingerprint(b, size):
                return False
        return sha256_file(a) == sha256_file(b)
    except OSError:
        return False


def _matches(name: str, patterns: Sequence[str]) -> bool:
    return any(fnmatch.fnmatch(name, pat) for pat in patterns)


def iter_candidates(
    base: Path,
    cfg: Config,
    recursive: Optional[bool] = None,
    min_age: Optional[float] = None,
    skip_managed: bool = True,
    now: Optional[float] = None,
) -> Iterator[Path]:
    """Yield eligible regular files using low-overhead ``os.scandir`` traversal.

    DirEntry type checks reuse metadata collected by the directory iterator and
    avoid the repeated lstat/stat calls made by ``islink`` + ``isfile``. The
    child-directory traversal is sorted for predictable collision naming, while
    files are yielded in filesystem order to avoid retaining every directory
    entry in memory. Directory symlinks are never followed.
    """
    recursive = cfg.recursive if recursive is None else recursive
    min_age = cfg.min_age_seconds if min_age is None else min_age
    now = time.time() if now is None else now
    managed = cfg.managed_folders() if skip_managed else set()
    base = Path(base)
    stack = [base]

    while stack:
        directory = stack.pop()
        child_directories: List[Tuple[str, Path]] = []
        at_top = directory == base
        try:
            # Stream file entries instead of materializing and sorting every
            # DirEntry in a directory. Large Downloads folders can contain
            # tens of thousands of files; retaining those objects spikes RAM.
            # Only child-directory names are retained, then sorted to keep
            # traversal order stable where recursive flattening can create
            # destination-name collisions. File order within one directory
            # does not affect collision naming because names there are unique.
            with os.scandir(directory) as iterator:
                for entry in iterator:
                    name = entry.name
                    if cfg.skip_hidden and name.startswith("."):
                        continue
                    if _matches(name, cfg.exclude):
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if at_top and name in managed:
                                continue
                            if recursive:
                                child_directories.append((name, Path(entry.path)))
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        if min_age > 0:
                            metadata = entry.stat(follow_symlinks=False)
                            if now - metadata.st_mtime < min_age:
                                continue
                    except OSError:
                        continue
                    yield Path(entry.path)
        except OSError:
            # Match os.walk's default behavior: an unreadable subtree is skipped.
            continue

        # Sorting only directories preserves stable traversal for collisions
        # while avoiding an O(files-in-directory) DirEntry allocation.
        child_directories.sort(key=lambda item: item[0])
        stack.extend(path for _name, path in reversed(child_directories))


def find_duplicate_groups(
    files_factory: Callable[[], Iterable[Path]],
    min_size: int = 1,
    cancelled: Optional[Callable[[], bool]] = None,
    progress: Optional[Callable[[int], None]] = None,
) -> Dict[str, object]:
    """Find exact duplicates using size + edge fingerprint + full SHA-256.

    The first pass retains only file-size counters, not every path. The second
    pass reads just the first/last 64 KiB for candidates sharing a size. Full
    hashing is reserved for candidates with identical edge fingerprints.
    Results are conservative: a reported pair always has matching full hashes.
    """
    def is_cancelled() -> bool:
        return bool(cancelled and cancelled())

    size_counts: Dict[int, int] = {}
    scanned = 0
    errors = 0
    for path in files_factory():
        if is_cancelled():
            raise InterruptedError("duplicate scan cancelled")
        scanned += 1
        try:
            metadata = path.lstat()
            if not stat.S_ISREG(metadata.st_mode):
                raise OSError(errno.EINVAL, "not a regular file", os.fspath(path))
            size = metadata.st_size
        except OSError:
            errors += 1
            continue
        if size >= min_size:
            size_counts[size] = size_counts.get(size, 0) + 1
        if progress and scanned % 250 == 0:
            progress(scanned)

    candidate_sizes = {size for size, count in size_counts.items() if count > 1}
    if not candidate_sizes:
        return {"groups": [], "scanned": scanned, "errors": errors, "wasted": 0}

    sample_bytes = 64 * 1024
    sample_buckets: Dict[Tuple[int, str], List[Path]] = {}
    exact_buckets: Dict[Tuple[int, str], List[Path]] = {}
    inspected = 0
    for path in files_factory():
        if is_cancelled():
            raise InterruptedError("duplicate scan cancelled")
        try:
            metadata = path.lstat()
            if not stat.S_ISREG(metadata.st_mode):
                raise OSError(errno.EINVAL, "not a regular file", os.fspath(path))
            size = metadata.st_size
            if size not in candidate_sizes or size < min_size:
                continue
            if size <= sample_bytes * 2:
                # Small files are cheap to hash completely; avoid reading them
                # once for a sample and again for SHA-256 verification.
                fingerprint = sha256_file(path, cancelled=is_cancelled)
                exact_buckets.setdefault((size, fingerprint), []).append(path)
            else:
                fingerprint = _sample_fingerprint(path, size, sample_bytes)
                sample_buckets.setdefault((size, fingerprint), []).append(path)
        except InterruptedError:
            raise
        except OSError:
            errors += 1
            continue
        inspected += 1
        if progress and inspected % 250 == 0:
            progress(scanned + inspected)

    groups: List[Tuple[int, List[Path]]] = []
    wasted = 0

    def add_verified_group(size: int, matches: List[Path]) -> None:
        nonlocal wasted
        if len(matches) > 1:
            matches.sort()
            groups.append((size, matches))
            wasted += size * (len(matches) - 1)

    for (size, _digest), matches in exact_buckets.items():
        add_verified_group(size, matches)

    for (size, _fingerprint), paths in sample_buckets.items():
        if is_cancelled():
            raise InterruptedError("duplicate scan cancelled")
        if len(paths) < 2:
            continue
        hashes: Dict[str, List[Path]] = {}
        for path in paths:
            if is_cancelled():
                raise InterruptedError("duplicate scan cancelled")
            try:
                digest = sha256_file(path, cancelled=is_cancelled)
            except InterruptedError:
                raise
            except OSError:
                errors += 1
                continue
            hashes.setdefault(digest, []).append(path)
        for matches in hashes.values():
            add_verified_group(size, matches)

    groups.sort(key=lambda item: (-item[0], str(item[1][0]) if item[1] else ""))
    return {"groups": groups, "scanned": scanned, "errors": errors, "wasted": wasted}


@dataclass
class Move:
    src: Path
    dest: Path
    action: str  # "move" | "renamed" | "duplicate"
    source_identity: Optional[tuple] = None


def free_name(
    folder: Path,
    name: str,
    planned: Dict[Path, Path],
    next_suffix: Optional[Dict[Tuple[Path, str, str], int]] = None,
) -> Path:
    """Find a free collision name without repeatedly probing old suffixes.

    ``next_suffix`` is shared by a planning pass. Without it, a folder with
    thousands of files named ``report.pdf`` in different subfolders would
    probe ``(1)``, ``(2)``, ... from the beginning for every collision (O(n²)).
    """
    p = Path(name)
    key = (folder, p.stem, p.suffix)
    n = next_suffix.get(key, 0) if next_suffix is not None else 0
    while True:
        candidate_name = name if n == 0 else f"{p.stem} ({n}){p.suffix}"
        candidate = folder / candidate_name
        if not os.path.lexists(candidate) and candidate not in planned:
            if next_suffix is not None:
                next_suffix[key] = n + 1
            return candidate
        n += 1


def destination_dir(base: Path, cfg: Config, folder_name: str, src: Path,
                    source_stat: Optional[os.stat_result] = None) -> Path:
    metadata = source_stat if source_stat is not None else src.lstat()
    dt = datetime.fromtimestamp(metadata.st_mtime)
    rel = render_layout(cfg.layout, folder_name, f"{dt:%Y}", f"{dt:%m}", src.suffix.lstrip("."))
    return base / rel


def plan_moves(
    base: Path,
    files: Iterable[Path],
    classifier: Classifier,
    cfg: Config,
) -> Tuple[List[Move], List[Tuple[Path, str]]]:
    """Decide where every file goes. Touches nothing on disk."""
    planned: Dict[Path, Path] = {}  # destination -> source, for collisions inside this batch
    next_suffix: Dict[Tuple[Path, str, str], int] = {}
    moves: List[Move] = []
    errors: List[Tuple[Path, str]] = []

    for src in files:
        try:
            source_stat = src.lstat()
            if not stat.S_ISREG(source_stat.st_mode):
                continue
            folder_name = classifier.classify(src)
            # Classification may take time. Ensure the path still names the
            # same regular file before making a move plan for it.
            current_stat = src.lstat()
            if _stat_identity(current_stat) != _stat_identity(source_stat):
                raise OSError(f"source changed while it was being classified: {src}")
            folder = destination_dir(base, cfg, folder_name, src, source_stat)
        except OSError as exc:
            errors.append((src, str(exc)))
            continue
        except Exception as exc:  # ClassifyError and friends: skip the file, keep going
            errors.append((src, str(exc)))
            continue

        dest = folder / src.name
        if dest == src:  # already where it belongs
            continue

        occupant = dest if os.path.lexists(dest) else planned.get(dest)
        if occupant is None:
            action = "move"
        elif same_content(occupant, src):
            dest = free_name(base / cfg.duplicates_folder, src.name, planned, next_suffix)
            action = "duplicate"
        else:
            dest = free_name(folder, src.name, planned, next_suffix)
            action = "renamed"

        planned[dest] = src
        moves.append(Move(src, dest, action, _stat_identity(source_stat)))
    return moves, errors


def apply_moves(moves: Sequence[Move], journal: Journal) -> Dict[str, int]:
    """Perform reviewed moves, refusing changed sources and occupied targets."""
    done = skipped = failed = changed = 0
    failure_details: List[str] = []
    for m in moves:
        try:
            current_stat = m.src.lstat()
            if m.source_identity is not None and _stat_identity(current_stat) != m.source_identity:
                log.warning("skipped, source changed after preview: %s", m.src)
                changed += 1
                continue
            if not stat.S_ISREG(current_stat.st_mode):
                log.warning("skipped, source is no longer a regular file: %s", m.src)
                changed += 1
                continue
            m.dest.parent.mkdir(parents=True, exist_ok=True)
            try:
                rename_noreplace(m.src, m.dest)
            except FileExistsError:
                log.warning("skipped, destination appeared meanwhile: %s", m.dest)
                skipped += 1
                continue
        except OSError as exc:
            if exc.errno == errno.EXDEV:
                log.error("refused cross-filesystem move for %s; source was left untouched", m.src)
            else:
                log.error("could not safely move %s: %s", m.src, exc)
            if len(failure_details) < 5:
                failure_details.append(
                    f"{m.src.name}\n  From: {m.src}\n  To: {m.dest}\n  Error: {exc}"
                )
            failed += 1
            continue
        journal.record(m.src, m.dest, m.action)
        done += 1
    return {
        "moved": done,
        "skipped": skipped,
        "failed": failed,
        "changed": changed,
        "failure_details": failure_details,
    }
