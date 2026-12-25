import tempfile
import unittest
from pathlib import Path

from PIL import Image

from app import database, dedup


class TestDedupBatchingAndBurst(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmpdir.name)
        self.media_dir = self.tmp_path / "photos"
        self.media_dir.mkdir()
        self._orig_db_path = database.DB_PATH
        database.DB_PATH = self.tmp_path / "test_dedup.db"
        database.init_db()

    def tearDown(self):
        database.close_cached_connections()
        database.DB_PATH = self._orig_db_path
        self._tmpdir.cleanup()

    def test_insert_duplicate_groups_handles_multi_chunk_batches(self):
        total_groups = 1105
        with database.db_session() as conn:
            conn.executemany(
                "INSERT INTO media_files (path, folder, filename, ext, media_type, size, mtime, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (str(self.media_dir / f"f_{i}.jpg"), str(self.media_dir), f"f_{i}.jpg", ".jpg", "photo", 1000 + i, 100.0 + i, "active")
                    for i in range(total_groups * 2)
                ],
            )
            file_ids = [r[0] for r in conn.execute("SELECT id FROM media_files ORDER BY id").fetchall()]
            specs = [
                (
                    f"sig-{i}",
                    2,
                    2000 + i,
                    1000,
                    str(self.media_dir),
                    ".jpg",
                    1.0,
                    [(file_ids[2 * i], 1.0), (file_ids[2 * i + 1], 0.95)],
                )
                for i in range(total_groups)
            ]
            dedup._insert_duplicate_groups(conn, "exact", specs)

            grp_count = conn.execute("SELECT COUNT(*) FROM duplicate_groups WHERE approach = 'exact'").fetchone()[0]
            mem_count = conn.execute("SELECT COUNT(*) FROM duplicate_group_members").fetchone()[0]
            sample = conn.execute(
                """
                SELECT gm.file_id, gm.similarity
                FROM duplicate_groups g
                JOIN duplicate_group_members gm ON gm.group_id = g.id
                WHERE g.signature = 'sig-1104'
                ORDER BY gm.file_id
                """
            ).fetchall()

        self.assertEqual(grp_count, total_groups)
        self.assertEqual(mem_count, total_groups * 2)
        self.assertEqual([(r["file_id"], r["similarity"]) for r in sample], [(file_ids[-2], 1.0), (file_ids[-1], 0.95)])

    def test_exact_visual_and_burst_dedup_end_to_end(self):
        dup_a = self.media_dir / "IMG_100.jpg"
        dup_b = self.media_dir / "IMG_100 (1).jpg"
        burst_1 = self.media_dir / "SHOT_01.jpg"
        burst_2 = self.media_dir / "SHOT_02.jpg"
        singleton = self.media_dir / "LONELY.jpg"

        img_same = Image.new("RGB", (64, 64), (20, 120, 220))
        img_same.save(dup_a, format="JPEG")
        img_same.save(dup_b, format="JPEG")
        Image.new("RGB", (64, 64), (220, 80, 20)).save(burst_1, format="JPEG")
        Image.new("RGB", (64, 64), (80, 220, 40)).save(burst_2, format="JPEG")
        Image.new("RGB", (64, 64), (40, 40, 40)).save(singleton, format="JPEG")

        entries = [
            (str(dup_a), str(self.media_dir), "IMG_100.jpg", ".jpg", "photo", dup_a.stat().st_size, 1000.0, "active"),
            (str(dup_b), str(self.media_dir), "IMG_100 (1).jpg", ".jpg", "photo", dup_b.stat().st_size, 1000.5, "active"),
            (str(burst_1), str(self.media_dir), "SHOT_01.jpg", ".jpg", "photo", burst_1.stat().st_size, 1001.0, "active"),
            (str(burst_2), str(self.media_dir), "SHOT_02.jpg", ".jpg", "photo", burst_2.stat().st_size, 1002.5, "active"),
            (str(singleton), str(self.media_dir), "LONELY.jpg", ".jpg", "photo", singleton.stat().st_size, 5000.0, "active"),
        ]
        with database.db_session() as conn:
            conn.executemany(
                "INSERT INTO media_files (path, folder, filename, ext, media_type, size, mtime, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                entries,
            )

        dedup.run_exact_dedup()
        self.assertEqual(dedup.dedup_progress.phase, "completed")
        dedup.run_visual_dedup(max_distance=5)
        self.assertEqual(dedup.dedup_progress.phase, "completed")
        dedup.run_burst_dedup(window_seconds=3.0)
        self.assertEqual(dedup.dedup_progress.phase, "completed")

        with database.db_session() as conn:
            exact_cnt = conn.execute("SELECT COUNT(*) FROM duplicate_groups WHERE approach = 'exact'").fetchone()[0]
            visual_cnt = conn.execute("SELECT COUNT(*) FROM duplicate_groups WHERE approach = 'visual'").fetchone()[0]
            burst_groups = conn.execute(
                "SELECT id, file_count FROM duplicate_groups WHERE approach = 'burst' ORDER BY id"
            ).fetchall()
            burst_members = [
                {
                    r["filename"]
                    for r in conn.execute(
                        "SELECT m.filename FROM duplicate_group_members gm JOIN media_files m ON m.id = gm.file_id WHERE gm.group_id = ?",
                        (g["id"],),
                    ).fetchall()
                }
                for g in burst_groups
            ]

        self.assertEqual(exact_cnt, 1)
        self.assertGreaterEqual(visual_cnt, 1)
        self.assertEqual(len(burst_groups), 2)
        self.assertIn({"IMG_100.jpg", "IMG_100 (1).jpg"}, burst_members)
        self.assertIn({"SHOT_01.jpg", "SHOT_02.jpg"}, burst_members)

    def test_visual_dedup_vectorized_bucket_clusters_high_bit_and_near_duplicates(self):
        base_ph = 0xF000_0000_0000_0000
        base_dh = 0x8000_0000_0000_0000
        entries = []
        # 24 distinct representatives sharing the same low 16-bit band so the n >= 16 NumPy path runs
        for i in range(24):
            # Items 0 and 1 share exact hashes; item 2 is within Hamming=2 of item 0;
            # items 3..23 differ in upper bits by > max_distance so they remain singletons.
            if i in (0, 1):
                ph_val = base_ph
                dh_val = base_dh
            elif i == 2:
                ph_val = base_ph ^ (0x3 << 16)
                dh_val = base_dh ^ 0x1
            else:
                # Spread each bit of i across a full 0xff byte so every pair (i != j) differs by >= 8 bits
                spread = sum((0xFF << (16 + b * 8)) for b in range(5) if (i >> b) & 1)
                ph_val = spread
                dh_val = spread
            entries.append((
                str(self.media_dir / f"v_{i}.jpg"),
                str(self.media_dir),
                f"v_{i}.jpg",
                ".jpg",
                "photo",
                2000 + i,
                1000.0 + i,
                f"{ph_val:016x}",
                f"{dh_val:016x}",
                "active",
            ))

        with database.db_session() as conn:
            conn.executemany(
                "INSERT INTO media_files (path, folder, filename, ext, media_type, size, mtime, phash, dhash, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                entries,
            )

        dedup.run_visual_dedup(max_distance=5)
        self.assertEqual(dedup.dedup_progress.phase, "completed")

        with database.db_session() as conn:
            groups = conn.execute("SELECT id FROM duplicate_groups WHERE approach = 'visual'").fetchall()
            self.assertEqual(len(groups), 1)
            members = {
                r["filename"]
                for r in conn.execute(
                    "SELECT m.filename FROM duplicate_group_members gm JOIN media_files m ON m.id = gm.file_id WHERE gm.group_id = ?",
                    (groups[0]["id"],),
                ).fetchall()
            }
        self.assertEqual(members, {"v_0.jpg", "v_1.jpg", "v_2.jpg"})


if __name__ == "__main__":
    unittest.main()
