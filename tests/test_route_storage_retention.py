"""Offline regression tests for bounded Russian route storage."""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import fetch_contacts as routes

NOW = datetime(2026, 12, 6, tzinfo=timezone.utc)

class RouteStorageTests(unittest.TestCase):
    def test_expiry_duplicate_and_empty_collection(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            def event(key, days):
                return {"event_id": key, "event_at": (NOW - timedelta(days=days)).isoformat(), "confidence": "confirmed"}
            recent = event("recent", 1)
            path.write_text("\n".join(json.dumps(x) for x in [event("expired", 15), recent, recent]) + "\n")
            with patch.object(routes, "RUSSIAN_PORTCALL_HISTORY_PATH", path):
                routes.append_russian_route_events([], now=NOW)
                self.assertEqual([json.loads(x) for x in path.read_text().splitlines()], [recent])
                routes.append_russian_route_events([], now=NOW + timedelta(days=15))
                self.assertEqual(path.read_bytes(), b"")

    def test_history_byte_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            events = [{"event_id": str(i), "event_at": (NOW-timedelta(minutes=i)).isoformat(), "payload": "x"*200} for i in range(10)]
            with patch.object(routes, "RUSSIAN_PORTCALL_HISTORY_PATH", path), patch.object(routes, "RUSSIAN_PORTCALL_HISTORY_MAX_BYTES", 400):
                routes.append_russian_route_events(events, now=NOW)
            self.assertLessEqual(path.stat().st_size, 400)
            self.assertEqual(json.loads(path.read_text().splitlines()[0])["event_id"], "0")

    def test_protect_active_evidence_under_pressure(self):
        active = {"updated_at": NOW.isoformat(), "recent_confirmed_until": (NOW+timedelta(days=3)).isoformat(), "confirmed_port_hits": ["RUULU"]}
        neutral = {"updated_at": NOW.isoformat(), "name": "x"*1000}
        state = {"vessels": {"imo:1234567": active, "imo:7654321": neutral}}
        result = routes.bound_russian_route_state(state, NOW, max_bytes=300)
        self.assertEqual(result["vessels"], {"imo:1234567": active})
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode())+1, 300)
        with self.assertRaises(ValueError):
            routes.bound_russian_route_state(state, NOW, max_bytes=1)

if __name__ == "__main__":
    unittest.main()
