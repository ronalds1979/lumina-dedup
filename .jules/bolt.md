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
