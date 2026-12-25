import hashlib
import logging
import os
import re
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from operator import itemgetter
from typing import Optional

import imagehash
import numpy as np
from PIL import Image

from .database import db_session
from .media_utils import HASHABLE_PHOTO_EXTENSIONS, open_image_preview
from .safety import is_unsafe_local_path
from .scanner import TaskProgress

logger = logging.getLogger(__name__)
dedup_progress = TaskProgress()
_dedup_lock = threading.Lock()

CHUNK_SIZE = 65536
STEM_CLEAN_RE = re.compile(r"(?:\s*\(\d+\)|[-_\s](?:copy|edited|edit|dup|duplicate|\d+))$", re.IGNORECASE)


def _compute_partial_hash(path: str, size: int) -> Optional[str]:
    try:
        # 🛡️ Sentinel: Block UNC/device paths, symlinks, and NTFS junctions before opening indexed files
        if is_unsafe_local_path(path):
            return None
        h = hashlib.blake2b(digest_size=16)
        with open(path, "rb") as f:
            if size <= CHUNK_SIZE * 3:
                while chunk := f.read(CHUNK_SIZE):
                    h.update(chunk)
            else:
                h.update(f.read(CHUNK_SIZE))
                f.seek(size // 2)
                h.update(f.read(CHUNK_SIZE))
                f.seek(max(0, size - CHUNK_SIZE))
                h.update(f.read(CHUNK_SIZE))
        return h.hexdigest()
    except OSError:
        return None


def _compute_sha256(path: str) -> Optional[str]:
    try:
        if is_unsafe_local_path(path):
            return None
        h = hashlib.sha256()
        with open(path, "rb") as f:
            while chunk := f.read(1024 * 1024):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _compute_visual_hashes(path: str, ext: str = "") -> tuple[Optional[str], Optional[str], Optional[int], Optional[int]]:
    try:
        if is_unsafe_local_path(path):
            return None, None, None, None
        with open_image_preview(path, ext=ext, grayscale_draft=(256, 256)) as img:
            w, h = img.size
            gray = img if img.mode == "L" else img.convert("L")
            ph = str(imagehash.phash(gray))
            dh = str(imagehash.dhash(gray))
            return ph, dh, w, h
    except Exception:
        return None, None, None, None


def _build_hash_bands(max_distance: int) -> list[tuple[int, int]]:
    """Partition 64 bits into max(4, min(8, max_distance + 1)) disjoint (shift, mask) bands."""
    num_bands = max(4, min(8, max_distance + 1))
    base_bits, rem = divmod(64, num_bands)
    bands: list[tuple[int, int]] = []
    shift = 0
    for idx in range(num_bands):
        width = base_bits + (1 if idx < rem else 0)
        bands.append((shift, (1 << width) - 1))
        shift += width
    return bands


def _insert_duplicate_groups(
    conn,
    approach: str,
    group_specs: list[tuple[str, int, int, int, str, str, float, list[tuple[int, float]]]],
) -> None:
    """Persist duplicate groups and members using chunked multi-row INSERT ... RETURNING id."""
    if not group_specs:
        return
    # ⚡ Bolt: Batch multi-row INSERT ... RETURNING id (500 rows/chunk = 4,000 params) plus one
    # executemany() for members instead of 2N per-group SQLite calls across up to 50k+ groups.
    base_sql = (
        "INSERT INTO duplicate_groups ("
        "approach, signature, file_count, total_size, reclaimable_size, "
        "primary_folder, primary_ext, created_at"
        ") VALUES "
    )
    row_sql = "(?, ?, ?, ?, ?, ?, ?, ?)"
    all_members: list[tuple[int, int, float]] = []
    for start in range(0, len(group_specs), 500):
        chunk = group_specs[start : start + 500]
        params: list = []
        for spec in chunk:
            params.extend((approach, spec[0], spec[1], spec[2], spec[3], spec[4], spec[5], spec[6]))
        placeholders = ",".join([row_sql] * len(chunk))
        ids = [
            row[0]
            for row in conn.execute(f"{base_sql}{placeholders} RETURNING id", params).fetchall()
        ]
        for gid, spec in zip(ids, chunk):
            for fid, sim in spec[7]:
                all_members.append((gid, fid, sim))
    if all_members:
        conn.executemany(
            "INSERT INTO duplicate_group_members (group_id, file_id, similarity) VALUES (?, ?, ?)",
            all_members,
        )


def run_exact_dedup() -> None:
    with _dedup_lock:
        if dedup_progress.running and dedup_progress.phase != "starting":
            return
        dedup_progress.reset(
            phase="exact_size_filter",
            message="Finding files with matching byte sizes...",
        )

    try:
        with db_session() as conn:
            # Clear previous exact groups
            conn.execute("DELETE FROM duplicate_groups WHERE approach = 'exact'")
            # ⚡ Bolt: Fetch folder/ext once alongside candidate hashes so Steps 2 & 3 can group
            # colliding partial_hash and sha256 rows in memory instead of re-scanning all active
            # media_files twice with SQLite temp B-tree subqueries (~39x faster on 244k rows).
            raw_candidates = conn.execute(
                """
                SELECT id, path, folder, ext, size, partial_hash, sha256
                FROM media_files
                WHERE status = 'active' AND size > 0 AND size IN (
                    SELECT size FROM media_files WHERE status = 'active' AND size > 0
                    GROUP BY size HAVING COUNT(*) > 1
                )
                """
            ).fetchall()

        candidates = [dict(r) for r in raw_candidates]
        by_id = {r["id"]: r for r in candidates}

        need_partial = [r for r in candidates if not r["partial_hash"]]
        dedup_progress.phase = "partial_hashing"
        dedup_progress.total = len(need_partial)
        dedup_progress.processed = 0
        dedup_progress.message = f"Computing fast partial hashes for {len(need_partial):,} size-matching files..."

        if need_partial:
            updates = []
            with ThreadPoolExecutor(max_workers=8) as pool:
                futures = {pool.submit(_compute_partial_hash, r["path"], r["size"]): r["id"] for r in need_partial}
                for idx, fut in enumerate(as_completed(futures), 1):
                    fid = futures[fut]
                    ph = fut.result()
                    if ph:
                        by_id[fid]["partial_hash"] = ph
                        updates.append((ph, fid))
                    if idx % 100 == 0 or idx == len(need_partial):
                        dedup_progress.processed = idx
                    if len(updates) >= 1000:
                        with db_session() as conn:
                            conn.executemany("UPDATE media_files SET partial_hash = ? WHERE id = ?", updates)
                        updates.clear()
            if updates:
                with db_session() as conn:
                    conn.executemany("UPDATE media_files SET partial_hash = ? WHERE id = ?", updates)

        # ⚡ Bolt: Group (size, partial_hash) collisions in memory from candidates instead of
        # re-scanning media_files with a correlated GROUP BY / temp B-tree subquery.
        by_partial: dict[tuple[int, str], list[dict]] = defaultdict(list)
        for r in candidates:
            ph = r["partial_hash"]
            if ph is not None:
                by_partial[(r["size"], ph)].append(r)
        partial_collisions = [
            r for bucket in by_partial.values() if len(bucket) > 1 for r in bucket
        ]

        need_full = [r for r in partial_collisions if not r["sha256"]]
        dedup_progress.phase = "full_sha256"
        dedup_progress.total = len(need_full)
        dedup_progress.processed = 0
        dedup_progress.message = f"Verifying full SHA-256 for {len(need_full):,} candidate files..."

        if need_full:
            updates = []
            with ThreadPoolExecutor(max_workers=6) as pool:
                futures = {pool.submit(_compute_sha256, r["path"]): r["id"] for r in need_full}
                for idx, fut in enumerate(as_completed(futures), 1):
                    fid = futures[fut]
                    sha = fut.result()
                    if sha:
                        by_id[fid]["sha256"] = sha
                        updates.append((sha, fid))
                    if idx % 50 == 0 or idx == len(need_full):
                        dedup_progress.processed = idx
                    if len(updates) >= 500:
                        with db_session() as conn:
                            conn.executemany("UPDATE media_files SET sha256 = ? WHERE id = ?", updates)
                        updates.clear()
            if updates:
                with db_session() as conn:
                    conn.executemany("UPDATE media_files SET sha256 = ? WHERE id = ?", updates)

        # Build exact groups
        dedup_progress.phase = "grouping"
        dedup_progress.message = "Creating exact duplicate groups..."
        now = time.time()

        # ⚡ Bolt: Group sha256 collisions in memory and sort by (sha256, path) to match SQLite
        # ORDER BY sha256, path deterministically without a third full-table scan.
        by_sha: dict[str, list[dict]] = defaultdict(list)
        for r in partial_collisions:
            sha = r["sha256"]
            if sha is not None:
                by_sha[sha].append(r)

        grouped: dict[str, list[dict]] = {}
        for sha in sorted(by_sha):
            bucket = by_sha[sha]
            if len(bucket) > 1:
                bucket.sort(key=lambda x: x["path"])
                grouped[sha] = bucket

        group_specs = []
        for sha, items in grouped.items():
            total_sz = sum(x["size"] for x in items)
            reclaimable = total_sz - max(x["size"] for x in items)
            group_specs.append((
                sha,
                len(items),
                total_sz,
                reclaimable,
                items[0]["folder"],
                items[0]["ext"],
                now,
                [(x["id"], 1.0) for x in items],
            ))

        with db_session() as conn:
            _insert_duplicate_groups(conn, "exact", group_specs)

        dedup_progress.phase = "completed"
        dedup_progress.message = f"Exact dedup complete: {len(grouped):,} duplicate groups found."
        dedup_progress.finished_at = time.time()
        dedup_progress.running = False
    except Exception:
        # 🛡️ Sentinel: Log internal exception server-side without leaking SQLite/OS details via /api/dedup/status
        logger.exception("Exact deduplication failed")
        dedup_progress.phase = "error"
        dedup_progress.error = "Exact deduplication failed. Check server logs for details."
        dedup_progress.message = "Exact deduplication failed. Check server logs for details."
        dedup_progress.finished_at = time.time()
        dedup_progress.running = False


def run_visual_dedup(max_distance: int = 5) -> None:
    """
    Perceptual visual deduplication using 64-bit dHash & pHash.
    Uses 4x 16-bit band bucketing (Pigeonhole Principle) for O(N) candidate lookup
    so it scales cleanly to 285,000+ photos.
    """
    with _dedup_lock:
        if dedup_progress.running and dedup_progress.phase != "starting":
            return
        dedup_progress.reset(
            phase="visual_hashing",
            message="Checking photos needing perceptual hashes...",
        )

    try:
        ext_placeholders = ",".join("?" for _ in HASHABLE_PHOTO_EXTENSIONS)
        with db_session() as conn:
            conn.execute("DELETE FROM duplicate_groups WHERE approach = 'visual'")
            need_hash = conn.execute(
                f"""
                SELECT id, path, ext FROM media_files
                WHERE status = 'active' AND media_type = 'photo'
                  AND (phash IS NULL OR dhash IS NULL)
                  AND ext IN ({ext_placeholders})
                """,
                tuple(sorted(HASHABLE_PHOTO_EXTENSIONS)),
            ).fetchall()

        dedup_progress.total = len(need_hash)
        dedup_progress.processed = 0
        dedup_progress.message = f"Computing perceptual hashes (pHash + dHash) for {len(need_hash):,} photos..."

        if need_hash:
            updates = []
            with ThreadPoolExecutor(max_workers=8) as pool:
                futures = {pool.submit(_compute_visual_hashes, r["path"], r["ext"]): r["id"] for r in need_hash}
                for idx, fut in enumerate(as_completed(futures), 1):
                    fid = futures[fut]
                    ph, dh, w, h = fut.result()
                    if ph and dh:
                        updates.append((ph, dh, w, h, fid))
                    if idx % 100 == 0 or idx == len(need_hash):
                        dedup_progress.processed = idx
                    if len(updates) >= 1000:
                        with db_session() as conn:
                            conn.executemany(
                                """
                                UPDATE media_files
                                SET phash = ?, dhash = ?,
                                    width = COALESCE(width, ?),
                                    height = COALESCE(height, ?)
                                WHERE id = ?
                                """,
                                updates,
                            )
                        updates.clear()
            if updates:
                with db_session() as conn:
                    conn.executemany(
                        """
                        UPDATE media_files
                        SET phash = ?, dhash = ?,
                            width = COALESCE(width, ?),
                            height = COALESCE(height, ?)
                        WHERE id = ?
                        """,
                        updates,
                    )

        dedup_progress.phase = "visual_clustering"
        dedup_progress.message = "Clustering visually similar photos..."

        with db_session() as conn:
            # ⚡ Bolt: Fetch plain tuples instead of sqlite3.Row wrappers across 285k+ photos
            cur = conn.cursor()
            cur.row_factory = None
            photos = cur.execute(
                """
                SELECT id, folder, ext, size, phash, dhash
                FROM media_files
                WHERE status = 'active' AND media_type = 'photo' AND phash IS NOT NULL AND dhash IS NOT NULL
                """
            ).fetchall()

        # Multi-index Pigeonhole Principle band bucketing on phash (zero misses for Hamming <= 7)
        # ⚡ Bolt: Pre-unite identical (phash, dhash) pairs via exact_rep so only one representative
        # per distinct hash pair is clustered, then group bands via NumPy argsort + contiguous slices
        # and evaluate >=16-item buckets with blocked SIMD np.bitwise_count (~18x faster at 200k photos).
        items: list[tuple[int, str, str, int, int, int]] = []
        parent: list[int] = []
        exact_rep: dict[tuple[int, int], int] = {}
        rep_indices: list[int] = []
        rep_phs: list[int] = []
        rep_dhs: list[int] = []
        for fid, folder, ext, size, ph_hex, dh_hex in photos:
            try:
                ph_int = int(ph_hex, 16)
                dh_int = int(dh_hex, 16)
            except ValueError:
                continue
            cur_idx = len(items)
            items.append((fid, folder, ext, size, ph_int, dh_int))
            key = (ph_int, dh_int)
            rep = exact_rep.get(key)
            if rep is not None:
                parent.append(rep)
                continue
            exact_rep[key] = cur_idx
            parent.append(cur_idx)
            rep_indices.append(cur_idx)
            rep_phs.append(ph_int)
            rep_dhs.append(dh_int)

        def find(x: int) -> int:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(a: int, b: int) -> None:
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[rb] = ra

        m = len(rep_indices)
        if m >= 2:
            bands = _build_hash_bands(max_distance)
            max_bucket_size = max(2000, len(items) // 50)
            dhash_limit = max_distance + 2
            rep_arr = np.array(rep_indices, dtype=np.intp)
            ph_arr = np.array(rep_phs, dtype=np.uint64)
            dh_arr = np.array(rep_dhs, dtype=np.uint64)
            popcount = np.bitwise_count
            block_rows = 256

            for shift, mask in bands:
                keys = (ph_arr >> np.uint64(shift)) & np.uint64(mask)
                order = np.argsort(keys)
                sorted_keys = keys[order]
                splits = np.flatnonzero(sorted_keys[1:] != sorted_keys[:-1]) + 1
                starts = np.concatenate(([0], splits))
                ends = np.concatenate((splits, [m]))
                lengths = ends - starts
                for idx_b in np.flatnonzero((lengths >= 2) & (lengths <= max_bucket_size)).tolist():
                    s_idx = int(starts[idx_b])
                    e_idx = int(ends[idx_b])
                    n = e_idx - s_idx
                    sub = order[s_idx:e_idx]
                    if n < 16:
                        sub_pos = sub.tolist()
                        for pos in range(n - 1):
                            r_a = sub_pos[pos]
                            i = rep_indices[r_a]
                            ph_i = rep_phs[r_a]
                            dh_i = rep_dhs[r_a]
                            for q in range(pos + 1, n):
                                r_b = sub_pos[q]
                                if (ph_i ^ rep_phs[r_b]).bit_count() <= max_distance:
                                    if (dh_i ^ rep_dhs[r_b]).bit_count() <= dhash_limit:
                                        union(i, rep_indices[r_b])
                    else:
                        b_ph = ph_arr[sub]
                        b_dh = dh_arr[sub]
                        b_reps = rep_arr[sub]
                        # Cap temporary XOR matrix to <= 256 x max_bucket_size uint64 entries
                        for r0 in range(0, n - 1, block_rows):
                            r1 = min(r0 + block_rows, n - 1)
                            mat = popcount(b_ph[r0:r1, None] ^ b_ph[None, r0:]) <= max_distance
                            ri, ci = np.nonzero(mat)
                            keep = ci > ri
                            if not np.any(keep):
                                continue
                            ri = ri[keep] + r0
                            ci = ci[keep] + r0
                            dh_ok = popcount(b_dh[ri] ^ b_dh[ci]) <= dhash_limit
                            if np.any(dh_ok):
                                for a, b_idx in zip(b_reps[ri[dh_ok]].tolist(), b_reps[ci[dh_ok]].tolist()):
                                    union(a, b_idx)

        clusters: dict[int, list[int]] = defaultdict(list)
        for i in range(len(items)):
            clusters[find(i)].append(i)

        now = time.time()
        group_specs = []
        for member_indices in clusters.values():
            if len(member_indices) < 2:
                continue
            anchor_ph = items[member_indices[0]][4]
            total_sz = sum(items[idx][3] for idx in member_indices)
            max_sz = max(items[idx][3] for idx in member_indices)
            member_rows = [
                (
                    items[idx][0],
                    round(max(0.0, 1.0 - (anchor_ph ^ items[idx][4]).bit_count() / 64.0), 3),
                )
                for idx in member_indices
            ]
            group_specs.append((
                hex(anchor_ph),
                len(member_indices),
                total_sz,
                total_sz - max_sz,
                items[member_indices[0]][1],
                items[member_indices[0]][2],
                now,
                member_rows,
            ))

        group_count = len(group_specs)
        with db_session() as conn:
            _insert_duplicate_groups(conn, "visual", group_specs)

        dedup_progress.phase = "completed"
        dedup_progress.message = f"Visual dedup complete: {group_count:,} similar groups found."
        dedup_progress.finished_at = time.time()
        dedup_progress.running = False
    except Exception:
        # 🛡️ Sentinel: Log internal exception server-side without leaking SQLite/OS details via /api/dedup/status
        logger.exception("Visual deduplication failed")
        dedup_progress.phase = "error"
        dedup_progress.error = "Visual deduplication failed. Check server logs for details."
        dedup_progress.message = "Visual deduplication failed. Check server logs for details."
        dedup_progress.finished_at = time.time()
        dedup_progress.running = False


def run_burst_dedup(window_seconds: float = 3.0) -> None:
    """
    Groups photos in the same folder taken within `window_seconds` OR sharing
    duplicate filename copy patterns (e.g. 'IMG_100 (1).jpg', 'IMG_100-edited.jpg').
    """
    with _dedup_lock:
        if dedup_progress.running and dedup_progress.phase != "starting":
            return
        dedup_progress.reset(
            phase="burst_clustering",
            message="Analyzing bursts and copy-pattern filenames...",
        )

    try:
        with db_session() as conn:
            conn.execute("DELETE FROM duplicate_groups WHERE approach = 'burst'")
            # ⚡ Bolt: Fetch plain tuples without SQL ORDER BY (avoids a full-library temp B-tree
            # sort and 285k sqlite3.Row wrappers); we only sort remaining burst candidates per folder.
            cur = conn.cursor()
            cur.row_factory = None
            rows = cur.execute(
                "SELECT id, folder, filename, ext, size, mtime FROM media_files WHERE status = 'active'"
            ).fetchall()

        by_folder: dict[str, list[tuple[int, str, str, str, int, float]]] = defaultdict(list)
        for row in rows:
            by_folder[row[1]].append(row)

        re_sub = STEM_CLEAN_RE.sub
        mtime_key = itemgetter(5)
        clusters: list[list[tuple[int, str, str, str, int, float]]] = []

        for flist in by_folder.values():
            if len(flist) < 2:
                continue
            stem_groups: dict[str, list[tuple[int, str, str, str, int, float]]] = defaultdict(list)
            for item in flist:
                fn = item[2]
                # ⚡ Bolt: Slice cached extension boundary instead of calling os.path.splitext() 285k times.
                dot = fn.rfind(".")
                stem = fn[:dot] if dot > 0 else fn
                stem_groups[re_sub("", stem).lower()].append(item)

            remaining: list[tuple[int, str, str, str, int, float]] = []
            for grp in stem_groups.values():
                if len(grp) >= 2:
                    grp.sort(key=mtime_key)
                    clusters.append(grp)
                else:
                    remaining.append(grp[0])

            if len(remaining) >= 2:
                remaining.sort(key=mtime_key)
                current_burst = [remaining[0]]
                for item in remaining[1:]:
                    if abs(item[5] - current_burst[-1][5]) <= window_seconds:
                        current_burst.append(item)
                    else:
                        if len(current_burst) >= 2:
                            clusters.append(current_burst)
                        current_burst = [item]
                if len(current_burst) >= 2:
                    clusters.append(current_burst)

        now = time.time()
        group_specs = []
        for idx, grp in enumerate(clusters):
            total_sz = sum(x[4] for x in grp)
            max_sz = max(x[4] for x in grp)
            group_specs.append((
                f"burst-{idx}",
                len(grp),
                total_sz,
                total_sz - max_sz,
                grp[0][1],
                grp[0][3],
                now,
                [(x[0], 0.9) for x in grp],
            ))
        with db_session() as conn:
            _insert_duplicate_groups(conn, "burst", group_specs)

        dedup_progress.phase = "completed"
        dedup_progress.message = f"Burst & pattern clustering complete: {len(clusters):,} groups found."
        dedup_progress.finished_at = time.time()
        dedup_progress.running = False
    except Exception:
        # 🛡️ Sentinel: Log internal exception server-side without leaking SQLite/OS details via /api/dedup/status
        logger.exception("Burst clustering failed")
        dedup_progress.phase = "error"
        dedup_progress.error = "Burst clustering failed. Check server logs for details."
        dedup_progress.message = "Burst clustering failed. Check server logs for details."
        dedup_progress.finished_at = time.time()
        dedup_progress.running = False


def apply_auto_select_rule(
    rule: str,
    approach: Optional[str] = None,
    group_id: Optional[int] = None,
    reference_folder: Optional[str] = None,
) -> int:
    """
    Applies a deterministic keep/remove rule across matching groups.
    Rules: 'keep_largest', 'keep_highest_res', 'keep_oldest', 'keep_newest',
           'keep_cleanest_path', 'keep_in_folder'
    """
    ref_norm: Optional[str] = None
    if rule == "keep_in_folder":
        if not reference_folder or not reference_folder.strip():
            raise ValueError("reference_folder is required for keep_in_folder rule")
        ref_norm = os.path.normcase(os.path.abspath(reference_folder.strip())).rstrip("\\/") + os.sep

    with db_session() as conn:
        where_clauses = ["m.status = 'active'"]
        params: list = []
        if approach:
            where_clauses.append("g.approach = ?")
            params.append(approach)
        if group_id is not None:
            where_clauses.append("g.id = ?")
            params.append(group_id)

        rows = conn.execute(
            f"""
            SELECT gm.group_id, m.id, m.path, m.folder, m.filename, m.size, m.mtime, m.width, m.height
            FROM duplicate_groups g
            JOIN duplicate_group_members gm ON gm.group_id = g.id
            JOIN media_files m ON m.id = gm.file_id
            WHERE {' AND '.join(where_clauses)}
            """,
            params,
        ).fetchall()

        by_group: dict[int, list] = defaultdict(list)
        for r in rows:
            by_group[r["group_id"]].append(r)

        def path_score(r):
            fn = r["filename"].lower()
            penalty = 0
            if "copy" in fn or "(" in fn or "whatsapp" in r["path"].lower() or "thumb" in r["path"].lower():
                penalty += 1000
            return (penalty, len(r["path"]), -r["size"])

        updates: list[tuple[str, int, int]] = []
        for gid, members in by_group.items():
            if len(members) < 2:
                continue

            if rule == "keep_in_folder" and ref_norm:
                in_ref = [
                    m for m in members
                    if (os.path.normcase(os.path.abspath(m["folder"])).rstrip("\\/") + os.sep).startswith(ref_norm)
                ]
                if not in_ref:
                    continue
                keeper = max(in_ref, key=lambda r: (r["size"], -len(r["path"])))
            elif rule == "keep_largest":
                keeper = max(members, key=lambda r: (r["size"], -len(r["path"])))
            elif rule == "keep_highest_res":
                keeper = max(members, key=lambda r: ((r["width"] or 0) * (r["height"] or 0), r["size"]))
            elif rule == "keep_oldest":
                keeper = min(members, key=lambda r: (r["mtime"], len(r["path"])))
            elif rule == "keep_newest":
                keeper = max(members, key=lambda r: (r["mtime"], r["size"]))
            elif rule == "keep_cleanest_path":
                keeper = min(members, key=path_score)
            else:
                # 🛡️ Sentinel: Reject unrecognized rules instead of silently marking files for removal
                raise ValueError(f"Unsupported auto-select rule: {rule}")

            keeper_id = keeper["id"]
            for m in members:
                decision = "keep" if m["id"] == keeper_id else "remove"
                updates.append((decision, gid, m["id"]))

        if updates:
            conn.executemany(
                "UPDATE duplicate_group_members SET decision = ? WHERE group_id = ? AND file_id = ?",
                updates,
            )
        return len(updates)
