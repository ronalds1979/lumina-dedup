import unittest
from pydantic import ValidationError

from app.main import (
    AutoSelectRequest,
    CopilotRequest,
    DecisionRequest,
    DedupRunRequest,
    ExecuteRemovalRequest,
    RestoreRequest,
    ScanRequest,
    SettingsRequest,
)
from app.config import BASE_DIR, DATA_DIR, DEFAULT_QUARANTINE_DIR
from app.scanner import validate_scan_root


class TestRequestModelSecurityBounds(unittest.TestCase):
    def test_dedup_run_request_enforces_bounds(self):
        valid = DedupRunRequest(approach="semantic", semantic_limit=200, semantic_threshold=0.92)
        self.assertEqual(valid.semantic_limit, 200)

        with self.assertRaises(ValidationError):
            DedupRunRequest(approach="semantic", semantic_limit=100000)
        with self.assertRaises(ValidationError):
            DedupRunRequest(approach="visual", max_distance=64)
        with self.assertRaises(ValidationError):
            DedupRunRequest(approach="burst", burst_seconds=float("inf"))
        with self.assertRaises(ValidationError):
            DedupRunRequest(approach="semantic", semantic_threshold=0.1)
        with self.assertRaises(ValidationError):
            DedupRunRequest(approach="invalid")

    def test_execute_removal_rejects_invalid_mode(self):
        self.assertEqual(ExecuteRemovalRequest(mode="quarantine").mode, "quarantine")
        self.assertEqual(ExecuteRemovalRequest(mode="trash").mode, "trash")
        with self.assertRaises(ValidationError):
            ExecuteRemovalRequest(mode="delete_all")
        with self.assertRaises(ValidationError):
            ExecuteRemovalRequest(file_ids=list(range(1, 10002)))
        with self.assertRaises(ValidationError):
            RestoreRequest(file_ids=list(range(1, 10002)))
        with self.assertRaises(ValidationError):
            AutoSelectRequest(rule="unknown_destructive_rule")
        with self.assertRaises(ValidationError):
            AutoSelectRequest(rule="keep_largest", approach="invalid")
        self.assertEqual(AutoSelectRequest(rule="keep_cleanest_path").rule, "keep_cleanest_path")

    def test_copilot_and_settings_and_scan_bounds(self):
        with self.assertRaises(ValidationError):
            CopilotRequest(message="")
        with self.assertRaises(ValidationError):
            CopilotRequest(message="a" * 4001)
        with self.assertRaises(ValidationError):
            ScanRequest(paths=[])
        with self.assertRaises(ValidationError):
            ScanRequest(paths=["C:\\tmp"] * 51)
        with self.assertRaises(ValidationError):
            SettingsRequest(gemini_api_key="x" * 257)
        with self.assertRaises(ValidationError):
            DecisionRequest(file_id=0, decision="keep")


class TestScanRootValidation(unittest.TestCase):
    def test_validate_scan_root_blocks_unc_protected_and_reparse_roots(self):
        import os
        import tempfile
        from pathlib import Path
        from unittest.mock import patch

        for unsafe in (r"\\attacker.example\share", "//attacker.example/share", r"\\.\C:\Windows"):
            with self.assertRaises(ValueError):
                validate_scan_root(unsafe)

        for protected in (str(BASE_DIR), str(DATA_DIR), str(DEFAULT_QUARANTINE_DIR)):
            with self.assertRaises(ValueError):
                validate_scan_root(protected)

        with tempfile.TemporaryDirectory() as tmpdir:
            self.assertEqual(validate_scan_root(tmpdir), str(Path(tmpdir).resolve()))
            sys_root = Path(os.environ.get("SystemRoot", "/")).resolve().anchor
            if sys_root:
                with self.assertRaises(ValueError):
                    validate_scan_root(sys_root)

            reparse_stat = type("S", (), {"st_mode": 0o040755, "st_file_attributes": 0x400})()
            with patch("app.scanner.os.lstat", return_value=reparse_stat):
                with self.assertRaises(ValueError):
                    validate_scan_root(tmpdir)

    def test_validate_scan_root_allows_secondary_media_drive_roots(self):
        import os
        from pathlib import Path
        from unittest.mock import patch

        if os.name == "nt":
            normal_dir_stat = type("S", (), {"st_mode": 0o040755, "st_file_attributes": 0x10})()
            with (
                patch.dict(os.environ, {"SystemDrive": "C:", "SystemRoot": r"C:\Windows"}, clear=False),
                patch("app.scanner.os.path.islink", return_value=False),
                patch("app.scanner.os.lstat", return_value=normal_dir_stat),
                patch.object(Path, "resolve", autospec=True, side_effect=lambda self, *a, **kw: Path("D:\\") if str(self).upper().startswith("D:") else Path(os.fspath(self))),
                patch.object(Path, "is_dir", return_value=True),
            ):
                self.assertEqual(validate_scan_root("D:\\"), "D:\\")
                self.assertEqual(validate_scan_root("D:"), "D:\\")
                with self.assertRaises(ValueError):
                    validate_scan_root("C:\\")

    def test_safe_relative_dest_handles_windows_drive_roots_and_subfolders(self):
        import tempfile
        from pathlib import Path
        from app.safety import _safe_relative_dest

        with tempfile.TemporaryDirectory() as tmpdir:
            batch_dir = Path(tmpdir) / "batch_1"
            dest_root_file = _safe_relative_dest(r"D:\IMG_0001.JPG", batch_dir)
            self.assertTrue(dest_root_file.resolve().is_relative_to(batch_dir.resolve()))
            dest_sub_file = _safe_relative_dest(r"D:\Photos\2026\IMG_0002.JPG", batch_dir)
            self.assertTrue(dest_sub_file.resolve().is_relative_to(batch_dir.resolve()))


class TestHostHeaderSecurity(unittest.TestCase):
    def test_blocks_dns_rebinding_hosts_and_allows_local_hosts(self):
        from fastapi.testclient import TestClient
        from app.main import app

        with TestClient(app, base_url="http://127.0.0.1:8000") as client:
            for valid_host in ("127.0.0.1:8000", "localhost:8000", "[::1]:8000", "localhost:5173"):
                resp = client.get("/api/health", headers={"Host": valid_host})
                self.assertEqual(resp.status_code, 200, f"Expected 200 for {valid_host}")

            for evil_host in (
                "rebind.attacker.example:8000",
                "localhost.attacker.example:8000",
                "evil@127.0.0.1:8000",
                "",
            ):
                resp = client.get("/api/health", headers={"Host": evil_host})
                self.assertEqual(resp.status_code, 403, f"Expected 403 for {evil_host}")

    def test_blocks_mixed_case_cross_site_and_unvalidated_same_site(self):
        from fastapi.testclient import TestClient
        from app.main import app

        with TestClient(app, base_url="http://127.0.0.1:8000") as client:
            for headers in (
                {"Sec-Fetch-Site": "Cross-Site"},
                {"Sec-Fetch-Site": "same-site"},
                {"Sec-Fetch-Site": "Same-Site"},
                {"Origin": "http://localhost:5173", "Sec-Fetch-Site": "Cross-Site"},
            ):
                resp = client.get("/api/health", headers=headers)
                self.assertEqual(resp.status_code, 403, f"Expected 403 for {headers}")

            for headers in (
                {"Sec-Fetch-Site": "same-origin"},
                {"Origin": "http://localhost:5173", "Sec-Fetch-Site": "same-site"},
            ):
                resp = client.get("/api/health", headers=headers)
                self.assertEqual(resp.status_code, 200, f"Expected 200 for {headers}")


class TestNestedJunctionAndSemanticLimitSecurity(unittest.TestCase):
    def test_walk_media_skips_nested_reparse_directories(self):
        import os
        import tempfile
        from unittest.mock import patch
        from app.scanner import _walk_media

        with tempfile.TemporaryDirectory() as tmpdir:
            safe_sub = os.path.join(tmpdir, "safe")
            junction_sub = os.path.join(tmpdir, "junction_escape")
            os.makedirs(safe_sub)
            os.makedirs(junction_sub)
            with open(os.path.join(safe_sub, "keep.jpg"), "wb") as f:
                f.write(b"ok")
            with open(os.path.join(junction_sub, "secret.jpg"), "wb") as f:
                f.write(b"secret")

            with patch("app.scanner._is_reparse_dir", side_effect=lambda p: os.path.abspath(p) == os.path.abspath(junction_sub)):
                found = [entry.name for entry, _ in _walk_media(tmpdir)]
            self.assertEqual(found, ["keep.jpg"])

    def test_semantic_dedup_clustering_query_enforces_limit(self):
        import inspect
        from app import gemini_ai

        src = inspect.getsource(gemini_ai.run_semantic_dedup)
        self.assertGreaterEqual(src.count("LIMIT ?"), 2)

    def test_is_unsafe_local_path_blocks_unc_and_reparse_lineage(self):
        import os
        import tempfile
        from unittest.mock import patch
        from app.safety import is_unsafe_local_path

        for unc in (r"\\attacker.example\share\photo.jpg", "//attacker.example/share/photo.jpg", r"\\.\C:\photo.jpg"):
            with patch("app.safety.os.lstat", side_effect=AssertionError("lstat must not run on UNC/device paths")):
                self.assertTrue(is_unsafe_local_path(unc))

        with tempfile.TemporaryDirectory() as tmpdir:
            nested = os.path.join(tmpdir, "sub", "photo.jpg")
            os.makedirs(os.path.dirname(nested))
            with open(nested, "wb") as f:
                f.write(b"ok")
            self.assertFalse(is_unsafe_local_path(nested))

            reparse_stat = type("S", (), {"st_file_attributes": 0x400})()
            normal_stat = type("S", (), {"st_file_attributes": 0x10})()
            sub_abs = os.path.abspath(os.path.dirname(nested))
            with patch("app.safety.stat.FILE_ATTRIBUTE_REPARSE_POINT", 0x400, create=True), patch(
                "app.safety.os.lstat",
                side_effect=lambda p: reparse_stat if os.path.abspath(p) == sub_abs else normal_stat,
            ):
                self.assertTrue(is_unsafe_local_path(nested))

    def test_background_jobs_do_not_leak_internal_exception_strings(self):
        import tempfile
        from unittest.mock import patch
        from app import dedup, scanner

        with tempfile.TemporaryDirectory() as tmpdir, patch(
            "app.scanner.db_session", side_effect=RuntimeError("sqlite3 secret C:\\internal\\schema.db")
        ):
            scanner.run_scan([tmpdir], extract_exif=False)
            self.assertEqual(scanner.scan_progress.phase, "error")
            self.assertNotIn("schema.db", scanner.scan_progress.error or "")
            self.assertNotIn("schema.db", scanner.scan_progress.message or "")

        with patch("app.dedup.db_session", side_effect=RuntimeError("internal db path leak")):
            dedup.run_exact_dedup()
            self.assertEqual(dedup.dedup_progress.phase, "error")
            self.assertNotIn("internal db path leak", dedup.dedup_progress.error or "")

    def test_scan_root_and_gemini_dedup_block_mixed_unc_and_junction_paths(self):
        import os
        import tempfile
        from unittest.mock import patch
        from app import dedup, gemini_ai

        for mixed_unc in (r"/\attacker.example\share", r"\/attacker.example\share", r"\??\C:\Windows"):
            with patch("app.scanner.os.lstat", side_effect=AssertionError("lstat must not run on mixed UNC/device paths")):
                with self.assertRaises(ValueError):
                    validate_scan_root(mixed_unc)

        with tempfile.TemporaryDirectory() as tmpdir:
            parent_junction = os.path.join(tmpdir, "junction_parent")
            child_scan_dir = os.path.join(parent_junction, "photos")
            os.makedirs(child_scan_dir)
            reparse_stat = type("S", (), {"st_mode": 0o040755, "st_file_attributes": 0x400})()
            normal_stat = type("S", (), {"st_mode": 0o040755, "st_file_attributes": 0x10})()
            with patch("app.scanner.stat.FILE_ATTRIBUTE_REPARSE_POINT", 0x400, create=True), patch(
                "app.scanner.os.lstat",
                side_effect=lambda p: reparse_stat if os.path.abspath(p) == os.path.abspath(parent_junction) else normal_stat,
            ):
                with self.assertRaises(ValueError):
                    validate_scan_root(child_scan_dir)

        for unc_media in (r"\\attacker.example\share\secret.jpg", "//attacker.example/share/secret.jpg"):
            self.assertIsNone(gemini_ai._encode_image_b64(unc_media))
            self.assertIsNone(gemini_ai._encode_image_bytes(unc_media))
            self.assertIsNone(dedup._compute_partial_hash(unc_media, 1024))
            self.assertIsNone(dedup._compute_sha256(unc_media))
            self.assertEqual(dedup._compute_visual_hashes(unc_media, ".jpg"), (None, None, None, None))

    def test_restore_blocks_unc_before_isfile_and_media_resolver_enforces_extensions(self):
        import os
        import tempfile
        from contextlib import contextmanager
        from fastapi import HTTPException
        from unittest.mock import patch
        from app.main import _resolve_safe_media_path
        from app.safety import restore_quarantined_files

        class _FakeConn:
            def execute(self, *_args, **_kwargs):
                class _R:
                    def fetchall(self_inner):
                        return [{"id": 1, "path": r"D:\Photos\a.jpg", "quarantine_path": r"\\attacker.example\share\a.jpg", "size": 10}]
                return _R()

        @contextmanager
        def _fake_db():
            yield _FakeConn()

        with patch("app.safety.db_session", _fake_db), patch(
            "app.safety.os.path.isfile", side_effect=AssertionError("isfile must not run on UNC quarantine_path")
        ):
            res = restore_quarantined_files(file_ids=[1])
            self.assertEqual(res["restored"], 0)
            self.assertIn("unsafe", res["errors"][0]["error"])

        with tempfile.TemporaryDirectory() as tmpdir:
            html_file = os.path.join(tmpdir, "evil.html")
            jpg_file = os.path.join(tmpdir, "valid.jpg")
            with open(html_file, "wb") as f:
                f.write(b"<h1>x</h1>")
            with open(jpg_file, "wb") as f:
                f.write(b"\xff\xd8\xff")
            with self.assertRaises(HTTPException):
                _resolve_safe_media_path({"path": html_file, "quarantine_path": None, "status": "active"})
            self.assertEqual(
                _resolve_safe_media_path({"path": jpg_file, "quarantine_path": None, "status": "active"}),
                jpg_file,
            )

    def test_config_blocks_env_line_injection_interpolation_and_symlink_writes(self):
        import os
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from app import config

        prev_key = os.environ.get("GEMINI_API_KEY")
        prev_secret = os.environ.get("TEST_SECRET_HOST_VAR")
        try:
            for bad_key in (
                "AIzaTest\u2028HTTPS_PROXY=http://evil",
                "AIzaTest\nOTHER=1",
                "AIzaTest\rOTHER=1",
                "AIzaTest\x00OTHER=1",
                "${TEST_SECRET_HOST_VAR}",
                "bad key with spaces",
            ):
                with self.assertRaises(ValueError):
                    config.save_gemini_api_key(bad_key)

            with tempfile.TemporaryDirectory() as tmpdir:
                env_file = Path(tmpdir) / ".env"
                env_file.write_text("GEMINI_API_KEY=${TEST_SECRET_HOST_VAR}\n", encoding="utf-8")
                os.environ["TEST_SECRET_HOST_VAR"] = "host-secret-value"
                with patch.object(config, "ENV_PATH", env_file):
                    self.assertEqual(config.get_gemini_api_key(), "${TEST_SECRET_HOST_VAR}")

                    # Valid key writes cleanly and preserves unrelated lines
                    env_file.write_text("OTHER_VAR=1\u2028SAFE\n", encoding="utf-8")
                    config.save_gemini_api_key("AIzaSyValid-Key_123.4")
                    written = env_file.read_text(encoding="utf-8")
                    self.assertIn("OTHER_VAR=1\u2028SAFE", written)
                    self.assertIn("GEMINI_API_KEY=AIzaSyValid-Key_123.4", written)

                    with patch.object(Path, "is_symlink", return_value=True):
                        with self.assertRaises(ValueError):
                            config.save_gemini_api_key("AIzaSyValid-Key_123.4")
        finally:
            if prev_key is None:
                os.environ.pop("GEMINI_API_KEY", None)
            else:
                os.environ["GEMINI_API_KEY"] = prev_key
            if prev_secret is None:
                os.environ.pop("TEST_SECRET_HOST_VAR", None)
            else:
                os.environ["TEST_SECRET_HOST_VAR"] = prev_secret

    def test_api_responses_set_no_store_and_is_unsafe_blocks_post_abspath_unc(self):
        from unittest.mock import patch
        from fastapi.testclient import TestClient
        from app.main import app
        from app.safety import is_unsafe_local_path

        with TestClient(app, base_url="http://127.0.0.1:8000") as client:
            settings_res = client.get("/api/settings", headers={"Host": "127.0.0.1:8000"})
            self.assertEqual(settings_res.status_code, 200)
            self.assertEqual(settings_res.headers.get("cache-control"), "private, no-store")

            csv_res = client.get("/api/export/csv?scope=groups&approach=all", headers={"Host": "127.0.0.1:8000"})
            self.assertEqual(csv_res.status_code, 200)
            self.assertEqual(csv_res.headers.get("cache-control"), "private, no-store")

        with patch("app.safety.os.path.abspath", return_value=r"\\attacker.example\share\photo.jpg"), patch(
            "app.safety.os.lstat", side_effect=AssertionError("os.lstat should not run on UNC paths")
        ):
            self.assertTrue(is_unsafe_local_path("relative_photo.jpg"))

    def test_safe_relative_dest_blocks_unc_and_reparse_quarantine_dirs(self):
        import os
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from app.safety import _safe_relative_dest

        with self.assertRaises(ValueError):
            _safe_relative_dest(r"D:\Photos\a.jpg", Path(r"\\attacker.example\share\batch_1"))

        with tempfile.TemporaryDirectory() as tmpdir:
            batch_dir = Path(tmpdir) / "batch_1"
            reparse_stat = type("S", (), {"st_mode": 0o040755, "st_file_attributes": 0x400})()
            normal_stat = type("S", (), {"st_mode": 0o040755, "st_file_attributes": 0x10})()
            with patch("app.safety.stat.FILE_ATTRIBUTE_REPARSE_POINT", 0x400, create=True), patch(
                "app.safety.os.lstat",
                side_effect=lambda p: reparse_stat if os.path.abspath(p) == os.path.abspath(str(batch_dir)) else normal_stat,
            ):
                with self.assertRaises(ValueError):
                    _safe_relative_dest(r"D:\Photos\a.jpg", batch_dir)

    def test_validate_scan_root_blocks_post_abspath_unc_and_scanner_skips_file_reparse(self):
        import os
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from app.scanner import _extract_image_meta, _walk_media, validate_scan_root

        with patch("app.scanner.os.path.abspath", return_value=r"\\attacker.example\share\photos"), patch(
            "app.scanner.os.lstat", side_effect=AssertionError("os.lstat should not run on UNC paths")
        ):
            with self.assertRaises(ValueError):
                validate_scan_root("relative_photos")

        with tempfile.TemporaryDirectory() as tmpdir:
            img = Path(tmpdir) / "photo.jpg"
            img.write_bytes(b"fake")
            reparse_stat = type("S", (), {"st_mode": 0o100644, "st_file_attributes": 0x400})()
            normal_stat = type("S", (), {"st_mode": 0o040755, "st_file_attributes": 0x10})()
            with patch("app.scanner.stat.FILE_ATTRIBUTE_REPARSE_POINT", 0x400, create=True), patch(
                "app.scanner.os.lstat",
                side_effect=lambda p: reparse_stat if os.path.abspath(p) == os.path.abspath(str(img)) else normal_stat,
            ):
                self.assertEqual(list(_walk_media(tmpdir)), [])
                self.assertEqual(_extract_image_meta(str(img)), (None, None, None, None))

    def test_gemini_client_and_copilot_enforce_timeout_token_and_id_bounds(self):
        from contextlib import contextmanager
        from types import SimpleNamespace
        from unittest.mock import patch
        from app import gemini_ai

        with (
            patch("app.gemini_ai.get_gemini_api_key", return_value="AIzaSyDummyKey_12345"),
            patch("app.gemini_ai.genai.Client") as mock_client_cls,
        ):
            gemini_ai._get_client()
            mock_client_cls.assert_called_once()
            _, client_kwargs = mock_client_cls.call_args
            self.assertEqual(client_kwargs["http_options"].timeout, gemini_ai.GEMINI_HTTP_TIMEOUT_MS)

        for bad_id in ("bad\nid", "bad id with spaces", "../escape"):
            with self.assertRaises(ValueError):
                gemini_ai.validate_interaction_id(bad_id)

        class _FakeConn:
            def execute(self, sql, *_args):
                class _R:
                    def fetchone(self_inner):
                        return {"total_files": 0, "total_bytes": 0, "photos": 0, "videos": 0}

                    def fetchall(self_inner):
                        return []

                return _R()

        @contextmanager
        def _fake_db():
            yield _FakeConn()

        captured = {}

        class _FakeClient:
            class _Interactions:
                def create(self, **kwargs):
                    captured.update(kwargs)
                    return SimpleNamespace(id="int_123", output_text="ok")

            interactions = _Interactions()

        with (
            patch("app.gemini_ai._get_client", return_value=_FakeClient()),
            patch("app.gemini_ai.db_session", _fake_db),
        ):
            res = gemini_ai.copilot_chat("Help clean duplicates", previous_interaction_id="int_prev-1")
            self.assertEqual(res["interaction_id"], "int_123")
            self.assertEqual(captured["previous_interaction_id"], "int_prev-1")
            self.assertEqual(captured["timeout"], gemini_ai.GEMINI_INTERACTION_TIMEOUT_SECONDS)
            self.assertEqual(captured["generation_config"]["max_output_tokens"], 2048)


if __name__ == "__main__":
    unittest.main()
