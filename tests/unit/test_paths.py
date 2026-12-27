import os
import tempfile
import unittest
from pathlib import Path

from kuzey.errors import InputError
from kuzey.paths import database_files, resolve_input, resolve_output


class PathTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.db = self.root / "market.db"
        self.db.write_bytes(b"db")

    def test_missing_file_is_rejected_and_not_created(self):
        missing = self.root / "yok.db"
        with self.assertRaises(InputError):
            resolve_input(missing, "Veritabanı")
        self.assertFalse(missing.exists())

    def test_directory_is_not_a_file(self):
        with self.assertRaises(InputError):
            resolve_input(self.root, "Veritabanı")

    def test_output_cannot_alias_database(self):
        symlink = self.root / "symlink.json"
        symlink.symlink_to(self.db)
        hardlink = self.root / "hardlink.json"
        os.link(self.db, hardlink)
        folder = self.root / "alt"
        folder.mkdir()
        indirect = folder / ".." / "market.db"
        for alias in (self.db, indirect, symlink, hardlink):
            with self.subTest(alias=alias), self.assertRaisesRegex(InputError, "aynı"):
                resolve_output(alias, database_files(self.db))

    def test_output_cannot_be_a_sqlite_sidecar(self):
        # Yan dosya henüz yokken de korunmalı.
        for suffix in ("-wal", "-shm", "-journal"):
            with self.subTest(suffix=suffix), self.assertRaisesRegex(InputError, "aynı"):
                resolve_output(self.root / f"market.db{suffix}", database_files(self.db))

    def test_output_folder_must_exist(self):
        with self.assertRaisesRegex(InputError, "klasörü yok"):
            resolve_output(self.root / "yok" / "out.json", [self.db])
        self.assertFalse((self.root / "yok").exists())

    def test_output_cannot_be_a_directory(self):
        with self.assertRaisesRegex(InputError, "normal bir dosya değil"):
            resolve_output(self.root, [self.db])

    @unittest.skipIf(not hasattr(os, "geteuid") or os.geteuid() == 0, "root izinleri aşar")
    def test_unwritable_folder_is_rejected(self):
        locked = self.root / "kilitli"
        locked.mkdir()
        locked.chmod(0o555)
        self.addCleanup(locked.chmod, 0o755)
        with self.assertRaisesRegex(InputError, "yazma izni"):
            resolve_output(locked / "out.json", [self.db])

    def test_new_and_existing_plain_files_are_accepted(self):
        old = self.root / "eski.json"
        old.write_text("[]", encoding="utf-8")
        for output in (self.root / "yeni.json", old):
            with self.subTest(output=output.name):
                self.assertEqual(resolve_output(output, [self.db]), output)


if __name__ == "__main__":
    unittest.main()
