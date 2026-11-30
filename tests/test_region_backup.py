import importlib.util
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "region_grid_backup", ROOT / "scripts/region_grid_backup.py"
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class RegionBackup(unittest.TestCase):
    def test_read_only_snapshot_roundtrip_restores_only_region_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "device db.sqlite"
            output = Path(directory) / "private.sql"
            with sqlite3.connect(path) as db:
                db.executescript(
                    'CREATE TABLE regions(camera TEXT PRIMARY KEY,grid TEXT,last_update); CREATE TABLE recordings(id TEXT); INSERT INTO recordings VALUES ("preserved");'
                )
                original = [
                    (
                        "test camera",
                        json.dumps(
                            [[{"sizes": [0.1, 0.2], "mean": 0.15, "std_dev": 0.05}]]
                        ),
                        123.5,
                    ),
                    ("camera'quoted", '[[{"sizes":[]}]]', 456),
                ]
                db.executemany("INSERT INTO regions VALUES (?,?,?)", original)
            before = path.read_bytes()
            report = module.backup(path, output)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(report["cameras"], 2)
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            with sqlite3.connect(path) as db:
                db.execute("UPDATE regions SET grid=?", ("migrated",))
                db.executescript(output.read_text())
                self.assertEqual(
                    db.execute("SELECT * FROM regions ORDER BY camera").fetchall(),
                    sorted(original),
                )
                self.assertEqual(
                    db.execute("SELECT * FROM recordings").fetchall(), [("preserved",)]
                )
            with self.assertRaises(FileExistsError):
                module.backup(path, output)

    def test_missing_schema_leaves_no_partial_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "db.sqlite"
            sqlite3.connect(db).close()
            output = Path(directory) / "private.sql"
            with self.assertRaises(ValueError):
                module.backup(db, output)
            self.assertFalse(output.exists())
            self.assertEqual(list(Path(directory).glob(".region-grid-backup-*")), [])


if __name__ == "__main__":
    unittest.main()
