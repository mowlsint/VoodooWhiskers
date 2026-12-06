"""Regression coverage for restoring live data over a source checkout."""
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import runtime_data_store as store


class RuntimeDataRestoreTests(unittest.TestCase):
    def test_restores_live_products_and_preserves_curated_flag_inputs(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ):
            root = Path(directory)
            with patch.object(store, "ROOT", root), patch.object(store, "BRANCH", "runtime-data"):
                self.check_restore(root)

    def check_restore(self, root):
        curated = {
            "data/false_flag_watchlist.csv": "imo,identity_status\n1234567,review\n",
            "data/flag_risk_reference.csv": "iso_code,review_class\nDE,B\n",
        }
        runtime = {
            "data/false_flag_watchlist.csv": "imo\n1234567\n",
            "data/flag_risk_reference.csv": "iso_code\nDE\n",
            "data/current.json": '{"live":true}',
            "public/data/current.json": '{"live":true}',
            "public/downloads/current.json": '{"live":true}',
        }
        git = store.git
        git("init", "--quiet", "-b", "runtime-data")
        git("config", "user.name", "Local test")
        git("config", "user.email", "test@example.invalid")
        for filename, content in runtime.items():
            path = root / filename
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        git("add", "--all")
        git("commit", "--quiet", "-m", "Old runtime snapshot")
        base = git("rev-parse", "HEAD").stdout.decode().strip()
        git("remote", "add", "origin", str(root))
        git("switch", "--quiet", "-c", "main")
        for filename, content in curated.items():
            (root / filename).write_text(content, encoding="utf-8")
        for filename in runtime.keys() - curated.keys():
            (root / filename).write_text('{}', encoding="utf-8")
        git("add", "--all")
        git("commit", "--quiet", "-m", "Current source and seed products")

        store.restore()

        for filename, expected in (runtime | curated).items():
            self.assertEqual((root / filename).read_text(encoding="utf-8"), expected, filename)
        self.assertEqual(os.environ[store.BASE_ENV], base)
        self.assertEqual(git("diff", "--cached", "--name-only").stdout, b"")
        store.ensure_no_unstaged()

    def test_restore_suppresses_deleted_shards_and_redirected_mirrors_only(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ):
            root = Path(directory)
            with patch.object(store, "ROOT", root), patch.object(store, "BRANCH", "runtime-data"):
                git = store.git
                git("init", "--quiet", "-b", "runtime-data")
                git("config", "user.name", "Local test")
                git("config", "user.email", "test@example.invalid")
                def write(name, value):
                    path = root / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(value, encoding="utf-8")
                shard = "data/voi_history_14d/voi-history-2026-11-10-part-001.jsonl"
                mirror = "public/downloads/ais_contacts_latest.json"
                target = "public/data/vessels/ais_contacts_latest.json"
                write("data/voi_history_14d/manifest.json", '{"parts":[]}')
                write(target, '{}')
                write("public/downloads/manifest.json", json.dumps({"products": [{
                    "filename": "ais_contacts_latest.json",
                    "href": "../data/vessels/ais_contacts_latest.json", "size_bytes": 2
                }]}))
                git("add", "--all")
                git("commit", "--quiet", "-m", "Bounded runtime")
                git("remote", "add", "origin", str(root))
                git("switch", "--quiet", "-c", "main")
                write(shard, '{}')
                write(mirror, '{}')
                write("data/new_curated_input.csv", "id,value")
                git("add", "--all")
                git("commit", "--quiet", "-m", "Source contains old mirrors")
                store.restore()
                self.assertFalse((root / shard).exists())
                self.assertFalse((root / mirror).exists())
                self.assertTrue((root / target).exists())
                self.assertTrue((root / "data/new_curated_input.csv").exists())
                self.assertEqual(git("diff", "--cached", "--name-only").stdout, b"")

    def test_publish_removes_expired_shards_absent_from_main(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ):
            root = Path(directory)
            with patch.object(store, "ROOT", root), patch.object(store, "BRANCH", "runtime-data"):
                git = store.git
                git("init", "--quiet", "-b", "main")
                git("config", "user.name", "Local test")
                git("config", "user.email", "test@example.invalid")
                git("commit", "--quiet", "--allow-empty", "-m", "Source without generated data")
                git("remote", "add", "origin", str(root))
                git("switch", "--quiet", "-c", "runtime-data")

                # Seed the three live trees restored by a regular workflow.
                (root / "public/downloads").mkdir(parents=True)
                (root / "public/downloads/manifest.json").write_text("{}")
                expired = "voi-history-2026-11-10-part-001.jsonl"
                retained = "voi-history-2026-11-25-part-001.jsonl"
                shard_dir = root / "public/data/vessels/voi_history_14d"
                shard_dir.mkdir(parents=True)
                manifest = shard_dir / "manifest.json"
                manifest.write_text(json.dumps({"parts": [{"filename": expired}, {"filename": retained}]}))
                (shard_dir / expired).write_text('{"old":true}\n')
                (shard_dir / retained).write_text('{"recent":true}\n')
                (root / "data").mkdir()
                (root / "data/seed.json").write_text("{}")
                git("add", "--all")
                git("commit", "--quiet", "-m", "Seed a rolling runtime snapshot")
                git("switch", "--quiet", "main")

                store.restore()
                (shard_dir / expired).unlink()
                manifest.write_text(json.dumps({"parts": [{"filename": retained}]}))
                git("add", "--", str(shard_dir.relative_to(root)))
                store.ensure_no_unstaged()
                store.publish("Drop expired VOI shard")

                paths = store.tree_entries("runtime-data")
                self.assertNotIn((shard_dir / expired).relative_to(root).as_posix(), paths)
                self.assertIn((shard_dir / retained).relative_to(root).as_posix(), paths)
                self.assertIn("public/downloads/manifest.json", paths)
