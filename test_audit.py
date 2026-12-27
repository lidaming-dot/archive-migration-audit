"""合成的只读核验测试。涉及文件变化的用例只修改新建的临时样例。"""
import csv
import hashlib
import io
import json
import os
import shutil
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import audit


SAMPLES = Path(__file__).resolve().parent / "samples"


class AuditTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix="manifest-audit-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.files = self.base / "files"
        self.source = self.base / "baseline.csv"
        self.index = self.base / "index.csv"
        shutil.copytree(SAMPLES / "files", self.files)
        shutil.copyfile(SAMPLES / "baseline.csv", self.source)
        shutil.copyfile(SAMPLES / "clean.csv", self.index)

    def compare(self):
        return audit.compare(self.source, self.index, self.files)

    def snapshot(self):
        return {p.relative_to(self.base): (p.read_bytes(), p.stat().st_mtime_ns)
                for p in self.base.rglob("*") if p.is_file()}

    def test_good_inventory_and_read_only_operation(self):
        before = self.snapshot()
        result = self.compare()
        self.assertTrue(result.ok)
        self.assertEqual(result.verified, 3)
        self.assertEqual(before, self.snapshot())

    def test_equal_totals_and_sizes_do_not_conceal_swapped_files(self):
        shutil.copyfile(SAMPLES / "swapped.csv", self.index)
        result = self.compare()
        self.assertEqual((result.source_rows, result.target_rows, result.target_files), (3, 3, 3))
        self.assertEqual(result.verified, 1)
        self.assertEqual(result.issues, (audit.Issue("content_mismatch", "blue"),
                                         audit.Issue("content_mismatch", "gold")))

    def test_no_overwrite_of_duplicate_references(self):
        shutil.copyfile(SAMPLES / "duplicate.csv", self.index)
        with self.source.open("a", encoding="utf-8") as f:
            f.write(self.source.read_text("utf-8").splitlines()[2] + "\n")
        result = self.compare()
        self.assertEqual(result.verified, 1)
        self.assertEqual(result.issues, (audit.Issue("duplicate_source", "gold"),
                                         audit.Issue("duplicate_target", "blue")))

    def test_broken_index_reports_both_directions(self):
        shutil.copyfile(SAMPLES / "incomplete.csv", self.index)
        result = self.compare()
        self.assertEqual(result.verified, 1)
        self.assertEqual(set(result.issues), {
            audit.Issue("missing_reference", "gold"),
            audit.Issue("unexpected_reference", "extra"),
            audit.Issue("missing_file", "pages/missing.txt"),
            audit.Issue("unreferenced_file", "pages/one.txt"),
        })

    def test_unlisted_file_is_reported_and_retained(self):
        extra = self.files / "unused.txt"
        extra.write_bytes(b"")
        before = self.snapshot()
        self.assertEqual(self.compare().issues, (audit.Issue("unreferenced_file", "unused.txt"),))
        self.assertEqual(self.snapshot(), before)

    def test_truncated_content_differs_from_absent_file(self):
        (self.files / "contents.txt").write_bytes(b"")
        self.assertEqual(self.compare().issues, (audit.Issue("size_mismatch", "index"),))
        (self.files / "contents.txt").unlink()
        self.assertEqual(self.compare().issues, (audit.Issue("missing_file", "contents.txt"),))

    def test_two_references_do_not_claim_one_file(self):
        self.index.write_text(self.index.read_text("utf-8").replace("two.txt", "one.txt"), encoding="utf-8")
        result = self.compare()
        self.assertEqual(result.verified, 1)
        self.assertEqual(set(result.issues), {audit.Issue("shared_file", "pages/one.txt"),
                                             audit.Issue("unreferenced_file", "pages/two.txt")})

    def test_zero_length_and_multiblock_files_both_verify(self):
        with self.source.open("a", encoding="utf-8", newline="") as source:
            with self.index.open("a", encoding="utf-8", newline="") as index:
                for name, data in (("zero", b""), ("large", b"ABC" * 180000)):
                    relative = f"附件,{name}.txt"
                    (self.files / relative).write_bytes(data)
                    csv.writer(index).writerow((name, relative))
                    csv.writer(source).writerow((name, len(data), hashlib.sha256(data).hexdigest()))
        self.assertTrue(self.compare().ok)
        self.assertEqual(self.compare().verified, 5)

    def test_rename_and_new_index_preserve_reference(self):
        (self.files / "pages" / "one.txt").rename(self.files / "blue.txt")
        self.index.write_text(self.index.read_text("utf-8").replace("pages/one.txt", "blue.txt"),
                              encoding="utf-8-sig")
        self.assertTrue(self.compare().ok)

    def test_invalid_baseline_stops_without_partial_success(self):
        for value in ("", "reference,size,sha256\n", "reference,size,sha256\nred,5,unknown\n"):
            with self.subTest(value=value):
                self.source.write_text(value, encoding="utf-8")
                with self.assertRaises(ValueError):
                    self.compare()

    def test_changed_file_stamp_stops_verification(self):
        path = self.files / "contents.txt"
        before = path.stat()
        fields = list(before)
        fields[6] += 1
        changed = os.stat_result(fields)
        with patch.object(audit.os, "fstat", side_effect=[before, changed]):
            with self.assertRaisesRegex(ValueError, "变化"):
                audit.inspect_file(path)

    def test_cli_exit_status_and_json(self):
        for sample, expected in (("clean", 0), ("swapped", 1), ("duplicate", 1), ("incomplete", 1)):
            with self.subTest(sample=sample):
                output = io.StringIO()
                with redirect_stdout(output):
                    code = audit.main(["--sample", sample, "--json"])
                self.assertEqual(code, expected)
                report = json.loads(output.getvalue())
                self.assertEqual(report["ok"], expected == 0)
                self.assertNotIn(str(SAMPLES), output.getvalue())

    def test_unavailable_input_has_distinct_error_status(self):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = audit.main(["--baseline", str(self.base / "not-ready.csv"),
                               "--index", str(self.index), "--files", str(self.files)])
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
