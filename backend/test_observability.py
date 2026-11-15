"""Windowed route metadata without request text or real upstream connections."""
import json
import math
import os
from concurrent.futures import ThreadPoolExecutor
import unittest
from unittest.mock import patch

from backend.observability import ObservationSettings, ObservationStore, load_settings


def observation(**changes):
    return {
        "kind": "business", "mode": "managed", "outcome": "completed",
        "stream": False, "policy": "hermes-auto", "config_revision": 4,
        "rubric_version": "v1", "requested_model": "hermes-auto", "selected_model": "sol",
        "upstream_model": "hermes-sol", "decision_tier": "REASONING", "source": "fallback",
        "classification_simulated": False, "external_classifier_called": True,
        "classification_attempts": [
            {"source": "jev", "simulated": False, "status": "failed", "latency_ms": 10, "error_code": "authentication"},
            {"source": "luna", "simulated": False, "status": "success", "latency_ms": 25, "error_code": None},
        ],
        "failure_code": "authentication", "latency_ms": 50, "http_status": 200, **changes,
    }


class ObservationTests(unittest.TestCase):
    def setUp(self):
        self.now = 1_800_000_000.0
        self.store = ObservationStore(ObservationSettings(retention_seconds=60, max_records=3), clock=lambda: self.now)

    def test_safe_metadata_reproduces_fallback_without_sensitive_fields(self):
        private = "synthetic-private-text"
        value = observation(api_key=private, identity=private, input=private, images=[private],
                            trace=[{"detail": private}], failure_reason=private, exception=private)
        value["classification_attempts"][0].update(message=private, request={"api_key": private})
        request_id = self.store.record(value)
        self.assertRegex(request_id, r"^[0-9a-f-]{36}$")
        snapshot = self.store.snapshot()
        self.assertNotIn(private, json.dumps(snapshot))
        record = snapshot["records"][0]
        self.assertEqual((record["source"], record["decision_tier"], record["selected_model"]),
                         ("fallback", "REASONING", "sol"))
        self.assertEqual(record["failure_code"], "authentication")
        self.assertEqual(record["outcome"], "completed")
        self.assertEqual(snapshot["storage"], "memory")
        self.assertEqual(snapshot["stats"]["classifiers"]["jev"]["real"]["error_codes"], {"authentication": 1})

    def test_mutating_input_or_snapshot_cannot_modify_history(self):
        value = observation()
        self.store.record(value)
        value["classification_attempts"][0]["source"] = "private"
        first = self.store.snapshot()
        first["records"][0]["classification_attempts"][0]["source"] = "private"
        first["stats"]["outcomes"]["completed"] = 999
        second = self.store.snapshot()
        self.assertEqual(second["records"][0]["classification_attempts"][0]["source"], "jev")
        self.assertEqual(second["stats"]["outcomes"]["completed"], 1)

    def test_count_limit_pagination_and_statistics_use_entire_retained_window(self):
        ids = []
        for latency in (10, 20, 30, 40):
            ids.append(self.store.record(observation(latency_ms=latency)))
            self.now += 1
        first = self.store.snapshot(limit=2)
        self.assertEqual([item["request_id"] for item in first["records"]], ids[-1:-3:-1])
        self.assertEqual(first["next_before"], ids[2])
        second = self.store.snapshot(limit=2, before=first["next_before"])
        self.assertEqual([item["request_id"] for item in second["records"]], [ids[1]])
        self.assertIsNone(second["next_before"])
        self.assertEqual(second["stats"]["total"], 3)
        self.assertEqual(second["stats"]["avg_latency_ms"], 30)
        self.assertEqual(second["stats"]["p95_latency_ms"], 40)
        self.assertTrue(self.store.snapshot(before=ids[0])["cursor_expired"])

    def test_age_eviction_applies_on_read_even_without_new_records(self):
        request_id = self.store.record(observation())
        self.now += 59
        self.assertEqual(self.store.snapshot()["retained_count"], 1)
        self.now += 1
        expired = self.store.snapshot(before=request_id)
        self.assertEqual(expired["retained_count"], 0)
        self.assertEqual(expired["stats"]["total"], 0)
        self.assertIsNone(expired["stats"]["avg_latency_ms"])
        self.assertIsNone(expired["window_start"])
        self.assertTrue(expired["cursor_expired"])

    def test_clock_rollback_does_not_resurrect_or_reorder_records(self):
        first = self.store.record(observation())
        self.now -= 20
        second = self.store.record(observation())
        records = self.store.snapshot()["records"]
        self.assertEqual([item["request_id"] for item in records], [second, first])
        self.assertEqual(records[0]["created_at"], records[1]["created_at"])
        self.now += 80
        self.assertEqual(self.store.snapshot()["records"], [])

    def test_real_and_simulated_attempts_are_not_combined_as_health(self):
        self.store.record(observation())
        self.store.record(observation(kind="preview", classification_simulated=True,
            external_classifier_called=False, classification_attempts=[
                {"source": "jev", "simulated": True, "status": "success", "latency_ms": 1},
            ]))
        stats = self.store.snapshot()["stats"]
        self.assertEqual(stats["by_kind"], {"business": 1, "preview": 1, "connection_test": 0})
        self.assertEqual(stats["classifiers"]["jev"]["real"]["success"], 0)
        self.assertEqual(stats["classifiers"]["jev"]["real"]["failed"], 1)
        self.assertEqual(stats["classifiers"]["jev"]["simulated"]["success"], 1)
        self.assertEqual(stats["classifiers"]["luna"]["real"]["avg_latency_ms"], 25)
        self.assertIsNone(stats["classifiers"]["luna"]["simulated"]["avg_latency_ms"])

    def test_malformed_metadata_is_omitted_or_normalized_without_echo(self):
        private = "synthetic-private-error-message"
        self.store.record(observation(source={"secret": private}, decision_tier=[private],
            failure_code=private, error_code={"secret": private}, config_revision=True,
            http_status=False, latency_ms=float("nan"), requested_model="bad\nvalue",
            rubric_version="\ud800", classification_attempts=[
                {"source": "jev", "simulated": False, "status": "failed", "latency_ms": float("inf"), "error_code": private},
                {"source": "luna", "simulated": "false", "status": "success", "latency_ms": 2},
            ]))
        snapshot = self.store.snapshot()
        record = snapshot["records"][0]
        self.assertNotIn(private, json.dumps(snapshot, allow_nan=False))
        self.assertEqual(record["error_code"], "unknown_error")
        self.assertEqual(record["failure_code"], "unknown_error")
        for field in ("source", "decision_tier", "config_revision", "http_status", "latency_ms", "requested_model", "rubric_version"):
            self.assertIsNone(record[field])
        self.assertEqual(len(record["classification_attempts"]), 1)
        self.assertEqual(snapshot["stats"]["sources"]["unknown"], 1)

    def test_repeated_server_id_is_one_observation(self):
        request_id = self.store.new_id()
        self.store.record(observation(request_id=request_id))
        self.now += 1
        self.store.record(observation(request_id=request_id, outcome="cancelled", http_status=499))
        snapshot = self.store.snapshot()
        self.assertEqual(snapshot["retained_count"], 1)
        self.assertEqual(snapshot["stats"]["outcomes"]["cancelled"], 1)
        self.assertEqual(snapshot["stats"]["outcomes"]["completed"], 0)

    def test_record_failures_never_mask_business_response(self):
        self.assertIsNone(self.store.record(None))
        self.assertIsNone(self.store.record({"kind": "private", "outcome": "completed"}))
        with patch.object(self.store, "_time", side_effect=RuntimeError("private-clock-error")):
            self.assertIsNone(self.store.record(observation()))
        self.assertEqual(self.store.snapshot()["records"], [])

    def test_parallel_writers_keep_count_and_unique_ids(self):
        store = ObservationStore(ObservationSettings(max_records=40), clock=lambda: self.now)
        with ThreadPoolExecutor(max_workers=8) as pool:
            ids = list(pool.map(lambda _: store.record(observation()), range(100)))
        self.assertEqual(len(set(ids)), 100)
        snapshot = store.snapshot(limit=100)
        self.assertEqual(snapshot["retained_count"], 40)
        self.assertEqual(len({item["request_id"] for item in snapshot["records"]}), 40)
        self.assertEqual(snapshot["stats"]["total"], 40)

    def test_settings_are_independent_process_environment_and_errors_are_safe(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(load_settings(), ObservationSettings())
        with patch.dict(os.environ, {"AUTO_LLM_OBSERVABILITY_RETENTION_SECONDS": "10",
                                    "AUTO_LLM_OBSERVABILITY_MAX_RECORDS": "25"}, clear=True):
            self.assertEqual(load_settings(), ObservationSettings(10, 25))
        for value in ("0", "-1", "1.5", "synthetic-private-config"):
            with self.subTest(value=value), patch.dict(os.environ, {"AUTO_LLM_OBSERVABILITY_MAX_RECORDS": value}, clear=True):
                with self.assertRaises(RuntimeError) as raised:
                    load_settings()
                self.assertNotIn(value, str(raised.exception))
        for value in (0, -1, True, 1.5):
            with self.assertRaises(ValueError):
                ObservationSettings(max_records=value)

    def test_numeric_statistics_remain_json_safe_with_large_finite_values(self):
        for _ in range(3):
            self.store.record(observation(latency_ms=1e308))
        stats = self.store.snapshot()["stats"]
        self.assertTrue(math.isfinite(stats["avg_latency_ms"]))
        json.dumps(stats, allow_nan=False)
        for limit in (0, 201, True, 1.5):
            with self.assertRaises(ValueError):
                self.store.snapshot(limit=limit)


if __name__ == "__main__":
    unittest.main()
