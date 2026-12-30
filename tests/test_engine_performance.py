"""Regression tests for low-resource discovery and shared GUI/CLI helpers."""
from __future__ import annotations

import errno
import json
import sys
import tempfile
import types
import unittest
from unittest import mock
from pathlib import Path

PROJECT_SRC = Path(__file__).resolve().parents[1] / "src"
if str(PROJECT_SRC) not in sys.path:
    sys.path.insert(0, str(PROJECT_SRC))

# YARA is an external native dependency. The engine tests use a tiny test stub
# when it is not installed; production code still requires real yara-python.
try:
    import yara  # noqa: F401
except ImportError:  # pragma: no cover - exercised on minimal CI images
    class _FakeRules:
        def match(self, **_kwargs):
            return []

        def __iter__(self):
            return iter(())

    _yara_stub = types.ModuleType("yara")
    _yara_stub.Error = type("Error", (Exception,), {})
    _yara_stub.compile = lambda **_kwargs: _FakeRules()
    _yara_stub.__yarasort_test_stub__ = True
    sys.modules["yara"] = _yara_stub

from yarasort.config import Config
from yarasort import fsops
from yarasort.journal import Journal, list_runs, undo_run
from yarasort.planner import (
    apply_moves,
    find_duplicate_groups,
    free_name,
    iter_candidates,
    plan_moves,
    same_content,
    sha256_file,
)


def make_config(recursive: bool = False) -> Config:
    return Config(
        layout="{category}",
        other_folder="Other",
        duplicates_folder="_Duplicates",
        recursive=recursive,
        skip_hidden=True,
        min_age_seconds=0,
        max_scan_mb=64,
        exclude=["*.tmp"],
        extra_rules=[],
        categories=[("Docs", "Documents")],
        watch_paths=[],
        poll_interval=5,
        settle_seconds=5,
        watch_recursive=False,
    )


class FixedClassifier:
    def classify(self, _path: Path) -> str:
        return "Documents"


class EnginePerformanceTests(unittest.TestCase):
    def test_scandir_traversal_filters_symlinks_hidden_and_managed_dirs(self):
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            (base / "top.txt").write_text("top")
            (base / "skip.tmp").write_text("tmp")
            (base / ".secret").write_text("hidden")
            (base / "sub").mkdir()
            (base / "sub" / "nested.txt").write_text("nested")
            (base / "Documents").mkdir()
            (base / "Documents" / "managed.txt").write_text("managed")
            try:
                (base / "linked").symlink_to(base / "sub", target_is_directory=True)
            except OSError:
                pass

            found = {p.relative_to(base).as_posix() for p in iter_candidates(base, make_config(True))}
            self.assertIn("top.txt", found)
            self.assertIn("sub/nested.txt", found)
            self.assertNotIn("skip.tmp", found)
            self.assertNotIn(".secret", found)
            self.assertNotIn("Documents/managed.txt", found)
            self.assertNotIn("linked/nested.txt", found)


    def test_scandir_yields_files_without_materializing_the_directory(self):
        class FakeEntry:
            name = "first.txt"
            path = "/tmp/first.txt"

            def is_dir(self, follow_symlinks=False):
                return False

            def is_file(self, follow_symlinks=False):
                return True

        class TrackingScandir:
            def __init__(self):
                self.reads = 0

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def __iter__(self):
                for name in ("first.txt", "second.txt", "third.txt"):
                    self.reads += 1
                    entry = FakeEntry()
                    entry.name = name
                    entry.path = f"/tmp/{name}"
                    yield entry

        scanner = TrackingScandir()
        with mock.patch("yarasort.planner.os.scandir", return_value=scanner):
            candidates = iter_candidates(Path("/tmp"), make_config())
            first = next(candidates)
            self.assertEqual(first, Path("/tmp/first.txt"))
            self.assertEqual(scanner.reads, 1, "scanner should yield before consuming the whole directory")
            candidates.close()

    def test_same_content_uses_edge_prefilter_before_full_hash(self):
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            left = base / "left.bin"
            right = base / "right.bin"
            left.write_bytes(b"A" * 200_000)
            right.write_bytes(b"B" + b"A" * 199_999)
            with mock.patch("yarasort.planner.sha256_file", side_effect=AssertionError("full hash should be skipped")):
                self.assertFalse(same_content(left, right))

    def test_repeated_collision_names_use_incremental_suffix_allocator(self):
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            target = base / "out"
            target.mkdir()
            planned = {}
            next_suffix = {}
            destinations = []
            # Simulate a recursive flatten where hundreds of source folders
            # contain the same filename. Suffixes must be unique and monotonic.
            (target / "report.pdf").write_text("occupied")
            for index in range(1, 501):
                source = Path(f"/source/{index}/report.pdf")
                destination = free_name(target, source.name, planned, next_suffix)
                planned[destination] = source
                destinations.append(destination.name)
            self.assertEqual(len(set(destinations)), 500)
            self.assertEqual(destinations[0], "report (1).pdf")
            self.assertEqual(destinations[-1], "report (500).pdf")

    def test_duplicate_prefilter_still_requires_full_sha256(self):
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            original = b"A" * 200_000
            same = base / "same.bin"
            duplicate = base / "copy.bin"
            middle_difference = base / "middle-difference.bin"
            edge_difference = base / "edge-difference.bin"
            same.write_bytes(original)
            duplicate.write_bytes(original)
            changed_middle = bytearray(original)
            changed_middle[100_000] = ord("B")
            middle_difference.write_bytes(changed_middle)
            edge_difference.write_bytes(b"B" + original[1:])

            result = find_duplicate_groups(lambda: iter((same, duplicate, middle_difference, edge_difference)))
            self.assertEqual(result["scanned"], 4)
            self.assertEqual(len(result["groups"]), 1)
            self.assertEqual(set(result["groups"][0][1]), {same, duplicate})
            self.assertEqual(result["wasted"], len(original))

    def test_sha256_refuses_symlink_paths(self):
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            original = base / "private.bin"
            link = base / "link.bin"
            original.write_bytes(b"private data")
            try:
                link.symlink_to(original)
            except OSError:
                self.skipTest("symlinks are unavailable on this filesystem")
            with self.assertRaises(OSError):
                sha256_file(link)

    def test_large_file_hashing_can_be_cancelled_between_chunks(self):
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "large.bin"
            path.write_bytes(b"x" * (3 * 1024 * 1024))
            checks = {"count": 0}

            def cancel_after_one_chunk():
                checks["count"] += 1
                return checks["count"] > 1

            with self.assertRaises(InterruptedError):
                sha256_file(path, cancelled=cancel_after_one_chunk)
            self.assertEqual(path.stat().st_size, 3 * 1024 * 1024)

    def test_apply_refuses_file_changed_after_preview(self):
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            source = base / "report.dat"
            source.write_text("before")
            moves, errors = plan_moves(base, [source], FixedClassifier(), make_config())
            self.assertFalse(errors)
            self.assertEqual(len(moves), 1)

            # Change the source after preview. Apply must leave it in place.
            source.write_text("after and changed")
            with Journal(base / "journal") as journal:
                result = apply_moves(moves, journal)

            self.assertEqual(result["moved"], 0)
            self.assertEqual(result["changed"], 1)
            self.assertTrue(source.exists())
            self.assertFalse((base / "Documents" / "report.dat").exists())

    def test_apply_refuses_symlink_replacement_after_preview(self):
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            source = base / "report.dat"
            real_file = base / "real-report.dat"
            source.write_text("private source")
            moves, errors = plan_moves(base, [source], FixedClassifier(), make_config())
            self.assertFalse(errors)
            self.assertEqual(len(moves), 1)

            # Substitute the planned source path with a symlink after preview.
            source.rename(real_file)
            try:
                source.symlink_to(real_file)
            except OSError as exc:
                self.skipTest(f"symlinks unavailable: {exc}")

            with Journal(base / "journal") as journal:
                result = apply_moves(moves, journal)

            self.assertEqual(result["moved"], 0)
            self.assertEqual(result["changed"], 1)
            self.assertTrue(source.is_symlink())
            self.assertEqual(real_file.read_text(), "private source")
            self.assertFalse((base / "Documents" / "report.dat").exists())

    def test_low_level_move_refuses_symlink_sources(self):
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            target = base / "real.txt"
            link = base / "link.txt"
            destination = base / "destination.txt"
            target.write_text("do not move the link")
            try:
                link.symlink_to(target)
            except OSError as exc:
                self.skipTest(f"symlinks unavailable: {exc}")
            with self.assertRaises(OSError):
                fsops.rename_noreplace(link, destination)
            self.assertTrue(link.is_symlink())
            self.assertTrue(target.exists())
            self.assertFalse(destination.exists())

    def test_apply_never_replaces_a_destination_created_after_preview(self):
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            source = base / "report.dat"
            source.write_text("source data")
            moves, errors = plan_moves(base, [source], FixedClassifier(), make_config())
            self.assertFalse(errors)
            destination = moves[0].dest
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text("pre-existing destination")

            with Journal(base / "journal") as journal:
                result = apply_moves(moves, journal)

            self.assertEqual(result["moved"], 0)
            self.assertEqual(result["skipped"], 1)
            self.assertEqual(source.read_text(), "source data")
            self.assertEqual(destination.read_text(), "pre-existing destination")

    def test_rename_falls_back_when_filesystem_rejects_noreplace_flag(self):
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            source = base / "source.txt"
            destination = base / "nested" / "destination.txt"
            destination.parent.mkdir()
            source.write_text("private file contents")

            def unsupported(*_args):
                import ctypes
                ctypes.set_errno(errno.EINVAL)
                return -1

            with mock.patch.object(fsops, "_RENAMEAT2", unsupported):
                fsops.rename_noreplace(source, destination)

            self.assertFalse(source.exists())
            self.assertEqual(destination.read_text(), "private file contents")

    def test_noreplace_fallback_never_overwrites_existing_destination(self):
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            source = base / "source.txt"
            destination = base / "destination.txt"
            source.write_text("original source")
            destination.write_text("important existing data")

            def unsupported(*_args):
                import ctypes
                ctypes.set_errno(errno.EINVAL)
                return -1

            with mock.patch.object(fsops, "_RENAMEAT2", unsupported):
                with self.assertRaises(FileExistsError):
                    fsops.rename_noreplace(source, destination)

            self.assertEqual(source.read_text(), "original source")
            self.assertEqual(destination.read_text(), "important existing data")

    def test_noreplace_fallback_fails_closed_when_hardlinks_are_unsupported(self):
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            source = base / "source.txt"
            destination = base / "destination.txt"
            source.write_text("keep this data")

            def unsupported_rename(*_args):
                import ctypes
                ctypes.set_errno(errno.EINVAL)
                return -1

            def unsupported_link(*_args, **_kwargs):
                raise OSError(errno.EOPNOTSUPP, "hard links unsupported")

            with mock.patch.object(fsops, "_RENAMEAT2", unsupported_rename), mock.patch.object(fsops.os, "link", unsupported_link):
                with self.assertRaises(OSError):
                    fsops.rename_noreplace(source, destination)

            self.assertTrue(source.exists())
            self.assertFalse(destination.exists())
            self.assertEqual(source.read_text(), "keep this data")

    def test_apply_works_for_unchanged_source_and_records_history(self):
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            source = base / "report.dat"
            source.write_text("stable")
            moves, errors = plan_moves(base, [source], FixedClassifier(), make_config())
            self.assertFalse(errors)

            journal_dir = base / "journal"
            with Journal(journal_dir) as journal:
                result = apply_moves(moves, journal)
                run_id = journal.run_id

            self.assertEqual(result["moved"], 1)
            self.assertEqual(result["changed"], 0)
            self.assertFalse(source.exists())
            self.assertTrue((base / "Documents" / "report.dat").exists())
            runs = list_runs(journal_dir)
            self.assertEqual(len(runs), 1)
            self.assertEqual(runs[0]["run_id"], run_id)
            self.assertEqual(runs[0]["moves"], 1)
            restored = undo_run(runs[0], apply=True)
            self.assertEqual(restored[0][0], "restore")
            self.assertTrue(source.exists())
            self.assertFalse((base / "Documents" / "report.dat").exists())
            self.assertTrue(list_runs(journal_dir)[0]["undone"])

    def test_journal_files_and_directory_are_private(self):
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw) / "journal"
            source = Path(raw) / "source.txt"
            destination = Path(raw) / "destination.txt"
            source.write_text("private path test")
            with Journal(directory) as journal:
                journal.record(source, destination, "move")
                journal_path = journal.path

            self.assertEqual(directory.stat().st_mode & 0o777, 0o700)
            self.assertEqual(journal_path.stat().st_mode & 0o777, 0o600)

    def test_history_counts_journal_lines_without_loading_records_as_a_list(self):
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            journal = directory / "20261211-120000.jsonl"
            journal.write_text("\n".join(json.dumps({"index": i}) for i in range(2500)))
            runs = list_runs(directory)
            self.assertEqual(len(runs), 1)
            self.assertEqual(runs[0]["moves"], 2500)

            journal.write_text('{"valid": true}\nnot-json\n')
            runs = list_runs(directory)
            self.assertEqual(runs[0]["moves"], -1)


if __name__ == "__main__":
    unittest.main()
