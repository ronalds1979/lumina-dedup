# Bolt's Journal — Critical Performance Learnings

## 2026-11-23 - Batch Paginated Group Member Lookups in SQLite
**Learning:** `GET /api/groups` (`backend/app/main.py`) ran an N+1 SQLite JOIN per group (50–100 separate queries per page) while also opening a fresh SQLite connection with 5 PRAGMAs per request.
**Action:** Batch-fetch paginated child records with a single `WHERE gm.group_id IN (...)` query grouped in Python (`members_by_group`) rather than looping per parent row.
## 2026-11-29 - Single-lstat Reparse/Symlink Lineage Validation on Windows
**Learning:** `is_unsafe_local_path()` (invoked on every file hash and thumbnail request across 285K+ media files) and `_is_reparse_dir()` previously executed 3 separate Windows syscalls per directory segment (`os.path.islink` + `os.path.isjunction` + `os.lstat`), costing ~2.01 ms per call (~9.5 minutes across 285K files).
**Action:** Inspect `stat.S_ISLNK(lst.st_mode)` and `lst.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT` from a single `os.lstat()` per path segment instead of calling `islink()` and `isjunction()` separately.

## 2026-11-30 - 750ms Task Polling Fanned Out Into Full-Table Aggregates
**Learning:** `pollTasks` in `frontend/src/App.tsx` called `refreshSidebar()` on every 750ms tick while any job ran, firing `/api/stats` (COUNT DISTINCT folder + SUMs), `/api/folders` (GROUP BY folder) and `/api/extensions` — full scans of 285K+ `media_files` rows competing with the scanner's batched writes on the same SQLite file.
**Action:** Keep progress polling cheap (status endpoints only) and throttle aggregate refreshes during running jobs; always do one full refresh on completion transitions.

## 2026-12-14 - Single-Column Indexes Forced Table Lookups & Temp B-Trees on 244k+ Row Aggregations
**Learning:** `media_files` (244k rows) only had single-column indexes (`idx_media_status`, `idx_media_folder`, `idx_media_ext`, `idx_media_size`), forcing SQLite to dereference every active table row and allocate temp B-trees for `GROUP BY folder`, `GROUP BY ext, media_type`, and `ORDER BY size DESC, filename ASC` in `/api/stats`, `/api/folders`, `/api/extensions`, and `/api/files`. Likewise, `duplicate_group_members` had no index on `decision`, forcing `/api/stats` (`WHERE decision = 'remove'`) and `/api/safety/execute` to probe all 244k active files via `idx_members_file`.
**Action:** Add composite/covering indexes leading with the equality predicate (`status`, `approach`, `decision`) covering the grouped/sorted/summed columns in `init_db()` (`database.py`).

## 2026-12-14 - Incremental Re-Scans Re-Opened All Images & Upserted 13 Indexes
**Learning:** `media_files` maintains 13 secondary indexes (`idx_media_*`), yet `run_scan()` (`backend/app/scanner.py`) unconditionally ran `_extract_image_meta()` (Pillow open + EXIF read across 8 threads) and `INSERT ... ON CONFLICT(path) DO UPDATE` for every discovered file even on incremental re-scans of unchanged folders.
**Action:** Preload `(size, mtime, width is not None)` for active `media_files` rows once at the start of `run_scan()` inside the `try:` block and skip queueing unchanged files for EXIF reads or SQLite upserts while keeping progress counters and `scan_roots` totals exact.

## 2026-12-15 - Group Exact Dedup Partial/SHA-256 Collisions In-Memory Instead of Full-Table Subqueries
**Learning:** `run_exact_dedup()` (`backend/app/dedup.py`) fetched size-colliding candidates once, then ran two additional full-table SQLite `GROUP BY ... HAVING COUNT(*) > 1` subquery scans with temp B-trees across all 244k+ `media_files` rows (`~2,917 ms` for `(size, partial_hash)` and `~496 ms` for `sha256`).
**Action:** Include `folder, ext` in Step 1's candidate query, keep `candidates` updated in memory as `partial_hash` and `sha256` complete, and group `(size, partial_hash)` and `sha256` collisions (sorted by `(sha256, path)`) in Python via `defaultdict(list)`, cutting Steps 2 & 3 from `~3,413 ms` to `~87 ms` (~39× faster) with identical deterministic output.

## 2026-12-16 - Pre-Unite Identical Perceptual Hashes & Iterate Band Buckets Directly in `run_visual_dedup()`
**Learning:** In `run_visual_dedup()` (`backend/app/dedup.py`), the outer `for i in range(len(items))` loop allocated a fresh `seen_candidates` set per photo and ran `6*N` dict lookups + `6*N` `bisect_right` calls across all band buckets, while also inserting duplicate `(phash, dhash)` images into every band bucket separately. Checking integer `(ph_i ^ phs[j]).bit_count() <= max_distance` directly across bucket pairs is far cheaper in CPython than hash-set deduplication.
**Action:** Pre-unite identical `(ph_int, dh_int)` pairs via `exact_rep` so only one representative enters `buckets`, then iterate each band bucket's `(pos, j)` pairs directly without `seen_candidates` or `bisect_right` (~2.52× faster on 40k photos: `1319.8 ms` → `523.5 ms` with identical clusters).

## 2026-12-23 - Thread-Local SQLite Connection Reuse Keeps 64 MB Page Cache Warm
**Learning:** `db_session()` (`backend/app/database.py`) opened a fresh `sqlite3.connect()` and executed 5 `PRAGMA` statements (including `PRAGMA journal_mode=WAL;` and `PRAGMA cache_size=-65536;`) on every request, then immediately destroyed the 64 MB page cache on `conn.close()`—even for 50-thumbnail pages and `/api/stats` polls.
**Action:** Reuse an idle thread-local `sqlite3.Connection` keyed by `str(DB_PATH)` in `db_session()` (opening a fresh fallback connection if nested on the same thread, and exposing `close_cached_connections()` for shutdown/test cleanup), cutting 100 thumbnail metadata lookups from `247.5 ms` to `0.7 ms` and 10 `/api/stats` queries from `774.6 ms` to `342.3 ms`.
