import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from app import database, scanner


class TestIncrementalScanner(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmpdir.name)
        self.media_dir = self.tmp_path / "photos"
        self.media_dir.mkdir()
        self._orig_db_path = database.DB_PATH
        database.DB_PATH = self.tmp_path / "test_lumina.db"
        database.init_db()

    def tearDown(self):
        database.close_cached_connections()
        database.DB_PATH = self._orig_db_path
        self._tmpdir.cleanup()

    def _write_jpeg(self, name: str, size_px: tuple[int, int] = (64, 48), color=(10, 20, 30)) -> Path:
        p = self.media_dir / name
        Image.new("RGB", size_px, color=color).save(p, format="JPEG", quality=85)
        return p

    def test_rescan_skips_unchanged_files_and_exif_reads(self):
        p1 = self._write_jpeg("a.jpg", (80, 60))
        p2 = self._write_jpeg("b.jpg", (100, 80))

        # Cold scan indexes both files and extracts dimensions
        scanner.run_scan([str(self.media_dir)], extract_exif=True)
        with database.db_session() as conn:
            rows = conn.execute(
                "SELECT path, width, height FROM media_files WHERE status = 'active' ORDER BY path"
            ).fetchall()
            root = conn.execute("SELECT file_count, total_bytes FROM scan_roots").fetchone()
        self.assertEqual(len(rows), 2)
        self.assertEqual((rows[0]["width"], rows[0]["height"]), (80, 60))
        self.assertEqual((rows[1]["width"], rows[1]["height"]), (100, 80))
        self.assertEqual(root["file_count"], 2)
        self.assertEqual(root["total_bytes"], p1.stat().st_size + p2.stat().st_size)

        # Incremental re-scan must skip Pillow EXIF extraction and SQLite batch writes for unchanged files
        with (
            patch("app.scanner._extract_image_meta", wraps=scanner._extract_image_meta) as mock_meta,
            patch("app.scanner._flush_batch", wraps=scanner._flush_batch) as mock_flush,
        ):
            scanner.run_scan([str(self.media_dir)], extract_exif=True)
            self.assertEqual(mock_meta.call_count, 0)
            self.assertEqual(mock_flush.call_count, 0)

        self.assertEqual(scanner.scan_progress.processed, 2)
        with database.db_session() as conn:
            root_after = conn.execute("SELECT file_count, total_bytes FROM scan_roots").fetchone()
        self.assertEqual(root_after["file_count"], 2)
        self.assertEqual(root_after["total_bytes"], p1.stat().st_size + p2.stat().st_size)

    def test_rescan_updates_modified_file(self):
        p1 = self._write_jpeg("a.jpg", (80, 60))
        scanner.run_scan([str(self.media_dir)], extract_exif=True)

        # Replace with a differently sized image and bump mtime so signature differs
        self._write_jpeg("a.jpg", (160, 120), color=(200, 50, 50))
        stat_now = p1.stat()
        os.utime(p1, (stat_now.st_atime, stat_now.st_mtime + 2.0))

        with patch("app.scanner._extract_image_meta", wraps=scanner._extract_image_meta) as mock_meta:
            scanner.run_scan([str(self.media_dir)], extract_exif=True)
            self.assertEqual(mock_meta.call_count, 1)

        with database.db_session() as conn:
            row = conn.execute("SELECT width, height FROM media_files WHERE path = ?", (str(p1),)).fetchone()
        self.assertEqual((row["width"], row["height"]), (160, 120))

    def test_rescan_with_exif_backfills_missing_dimensions(self):
        p1 = self._write_jpeg("a.jpg", (90, 70))
        scanner.run_scan([str(self.media_dir)], extract_exif=False)

        with database.db_session() as conn:
            row = conn.execute("SELECT width, height FROM media_files WHERE path = ?", (str(p1),)).fetchone()
        self.assertIsNone(row["width"])

        with patch("app.scanner._extract_image_meta", wraps=scanner._extract_image_meta) as mock_meta:
            scanner.run_scan([str(self.media_dir)], extract_exif=True)
            self.assertEqual(mock_meta.call_count, 1)

        with database.db_session() as conn:
            row = conn.execute("SELECT width, height FROM media_files WHERE path = ?", (str(p1),)).fetchone()
        self.assertEqual((row["width"], row["height"]), (90, 70))


if __name__ == "__main__":
    unittest.main()
