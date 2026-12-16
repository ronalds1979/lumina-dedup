## 2026-11-22 - Unbounded Request Payloads Leading to O(N^2) Memory DoS & Unintended Removal Mode Fallback
**Vulnerability:** FastAPI Pydantic request models in `backend/app/main.py` accepted unbounded `semantic_limit`, `max_distance`, `burst_seconds`, `semantic_threshold`, `CopilotRequest.message`, `ScanRequest.paths`, and unvalidated `ExecuteRemovalRequest.mode` strings.
**Learning:** `run_semantic_dedup` computes an `O(N^2)` cosine similarity matrix (`vecs @ vecs.T`) and issues one Gemini embedding call per file, so an unbounded `semantic_limit` causes both memory exhaustion and API cost abuse; likewise, `execute_safe_removal` used `if mode == "trash": ... else:` which silently quarantined files on any unknown mode string.
**Prevention:** Always define explicit Pydantic `Field(...)` bounds (including `allow_inf_nan=False` on floats) and `Literal[...]` enums on FastAPI request schemas.

## 2026-11-23 - UNC/SMB Credential Leakage & Unvalidated Scan Roots
**Vulnerability:** `POST /api/scan` (`backend/app/main.py`) and `run_scan` (`backend/app/scanner.py`) passed raw paths directly to `os.path.isdir()` and `Path.resolve()`, allowing Windows UNC paths (`\\host\share`), symlink/reparse roots, drive roots, OS directories, and `.lumina_data` / `.lumina_quarantine` to be scanned and indexed.
**Learning:** On Windows, calling `os.path.isdir()` or `os.lstat()` on a UNC path initiates an outbound SMB connection (leaking Net-NTLMv2 credentials), and `IGNORED_DIRS` inside `_walk_media()` only filters child subdirectories rather than the scan root itself.
**Prevention:** Validate scan roots before any `stat`/`resolve` call via `validate_scan_root()` to reject UNC/device prefixes, symlinks/reparse points, the OS system drive root (`C:\` / `/`), and protected system or application directories, while allowing secondary/external media drive roots (such as `D:\`) and skipping protected directories during traversal.

## 2026-11-24 - Missing Host Header Validation Enabling DNS Rebinding
**Vulnerability:** `security_middleware` in `backend/app/main.py` validated `Origin` and `Sec-Fetch-Site` on `/api/*`, but did not validate the `Host` header, allowing an attacker origin that DNS-rebinds to `127.0.0.1:8000` to perform same-origin `GET` requests (omitting `Origin`, sending `Sec-Fetch-Site: same-origin`) and exfiltrate private media and library metadata.
**Learning:** On an unauthenticated `127.0.0.1` server, `Origin` and `Sec-Fetch-Site` checks alone do not stop DNS rebinding because same-origin `GET` requests bypass both checks.
**Prevention:** Enforce a strict local `Host` header allowlist (`localhost`, `127.0.0.1`, `[::1]`, rejecting missing or duplicate `Host` headers) across all routes at the outermost middleware layer.

## 2026-11-26 - Unbounded Clustering Query in Semantic Dedup & Nested NTFS Junction Traversal
**Vulnerability:** `run_semantic_dedup` bounded its initial embedding candidate query with `LIMIT ?`, but its second clustering `SELECT ... WHERE embedding IS NOT NULL` omitted `LIMIT ?`, loading all historically embedded rows into an `O(N^2)` matrix; additionally, `_walk_media` used `DirEntry.is_dir(follow_symlinks=False)` which returns `True` for NTFS directory junctions on Windows.
**Learning:** Bounding only the incremental work queue leaves downstream aggregation queries vulnerable once state accumulates in SQLite, and Python's `follow_symlinks=False` on `DirEntry.is_dir` does not block NTFS junctions unless `os.path.isjunction` / `FILE_ATTRIBUTE_REPARSE_POINT` is checked.
**Prevention:** Apply explicit `LIMIT ?` and vector byte-length checks directly to similarity-clustering queries, and check `_is_reparse_dir()` on every traversed subdirectory.

## 2026-11-27 - os.path.islink() Bypass via NTFS Junctions in Safety & Media Endpoints
**Vulnerability:** `safety.py` (`execute_safe_removal`, `restore_quarantined_files`) and `main.py` (`/api/media/{file_id}/thumb`, `/api/media/{file_id}/raw`) used `os.path.islink()` alone without checking NTFS junctions/reparse points across the path lineage or blocking UNC paths before `os.path.exists()`.
**Learning:** `os.path.islink()` returns `False` for Windows NTFS directory junctions and parent-folder reparse points, allowing quarantined/restored or served paths to traverse outside intended directories if a path or ancestor folder is replaced by a junction.
**Prevention:** Use a unified `is_unsafe_local_path()` guard checking UNC/device prefixes first and walking the full path lineage for `islink`, `isjunction`, and `FILE_ATTRIBUTE_REPARSE_POINT`.


## 2026-11-29 - NTFS Junction Exfiltration in Gemini/Dedup Pipelines & Mixed-Slash UNC Scan Roots
**Vulnerability:** `gemini_ai.py` (`_encode_image_b64`, `_encode_image_bytes`) checked `os.path.islink()` alone before sending local file bytes to the external Gemini API, `dedup.py` hashed paths without `is_unsafe_local_path()`, and `validate_scan_root()` checked raw `startswith(("\\\\", "//"))` and leaf `os.lstat()` without normalizing slashes or walking ancestor junctions.
**Learning:** On Windows, mixed-slash UNC paths (`/\host\share`) normalize to SMB shares inside `os.lstat()`, parent-folder NTFS junctions bypass leaf `os.lstat()` checks on child directories, and `os.path.islink()` misses NTFS junctions when reading files for external AI API calls.
**Prevention:** Normalize slashes before UNC/device prefix checks, walk full ancestor lineages in `validate_scan_root()`, and gate all file reads in `gemini_ai.py` and `dedup.py` with `is_unsafe_local_path()`.


## 2026-11-29 - Pre-Validation os.path.exists() UNC Leak in Restore & Media Extension Gap
**Vulnerability:** `restore_quarantined_files()` (`safety.py`) called `os.path.exists(qpath)` before `is_unsafe_local_path(qpath)`, and `/api/media/{file_id}/raw` and `/thumb` (`main.py`) checked `os.path.exists()` without verifying `ALL_MEDIA_EXTENSIONS`, `os.path.isfile()`, or `is_unsafe_local_path()` on cached thumbnails.
**Learning:** Calling `os.path.exists()` before `is_unsafe_local_path()` triggers outbound Windows SMB connections on UNC paths and follows junctions/symlinks, while serving raw paths without an extension allowlist exposes non-media files if DB rows are tampered with.
**Prevention:** Always run `is_unsafe_local_path()` before `os.path.isfile()`, enforce `ALL_MEDIA_EXTENSIONS` in `_resolve_safe_media_path()`, and check `is_unsafe_local_path()` on cached thumbnail paths.

## 2026-12-14 - .env Unicode Line-Separator Injection, Env-Var Interpolation & Symlink Writes
**Vulnerability:** `save_gemini_api_key()` (`backend/app/config.py`) only rejected `\r`, `\n`, `\0` while reading `.env` with `.splitlines()` (which splits on Unicode line breaks like `\u2028`/`\u2029`), `load_dotenv()` defaulted to `interpolate=True` (expanding `${VAR}` from `os.environ` into `/api/settings` masked previews), and `.env` writes did not reject symlinks.
**Learning:** Unquoted `.env` serialization with `str.splitlines()` lets Unicode line separators inject arbitrary `KEY=VALUE` entries on the next write, and `python-dotenv` variable expansion leaks host environment characters when user-supplied values contain `${VAR}`.
**Prevention:** Enforce a strict ASCII token allowlist (`_SAFE_API_KEY_RE`) on saved keys, pass `interpolate=False` to `load_dotenv()`, split `.env` lines only on `\n`, and reject symlinked `ENV_PATH` before writing.

## 2026-12-15 - Missing Cache-Control: no-store on /api Endpoints & Relative-to-UNC Abspath Leak
**Vulnerability:** `security_middleware()` (`backend/app/main.py`) did not set `Cache-Control: private, no-store` on `/api/*` responses (leaving `/api/settings`, `/api/export/csv`, and `/api/media/{id}/raw` cacheable), and `is_unsafe_local_path()` (`backend/app/safety.py`) only checked UNC prefixes before `os.path.abspath()`.
**Learning:** Without a default `Cache-Control: private, no-store` header, sensitive local metadata/settings/exports can be persisted in browser caches, and resolving a relative path via `os.path.abspath()` under a UNC CWD produces a UNC path that triggers outbound SMB `os.lstat()` calls.
**Prevention:** Apply `response.headers.setdefault("Cache-Control", "private, no-store")` for `/api/*` (preserving explicit thumbnail caching) and re-check UNC/device prefixes after `os.path.abspath()` in `is_unsafe_local_path()`.

## 2026-12-16 - Quarantine Destination Symlink/Junction Escape & Dangling Symlink Collision
**Vulnerability:** `_safe_relative_dest()` (`backend/app/safety.py`) checked `dest.resolve().is_relative_to(batch_dir.resolve())` without validating `batch_dir` or `dest` through `is_unsafe_local_path()`, and used `dest.exists()` instead of `os.path.lexists(dest)` before moving files into quarantine.
**Learning:** When `batch_dir` or an ancestor directory is a symlink or NTFS junction, both `batch_dir.resolve()` and `dest.resolve()` resolve through the same reparse target so `is_relative_to()` still returns `True`, while `dest.exists()` misses dangling symlinks at the destination path.
**Prevention:** Gate both `batch_dir` and `dest` with `is_unsafe_local_path()` before and after directory creation in `_safe_relative_dest()`, and use `os.path.lexists()` for collision detection.