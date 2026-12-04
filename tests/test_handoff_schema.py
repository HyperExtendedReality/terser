import unittest

from runtime import handoff_schema as h


class HandoffTests(unittest.TestCase):
    def test_unknown_fields_kept_and_redacted(self):
        r = h.build({"task_id": "t1", "future": "api_key=abc123456", "constraints": "no deploy"})
        self.assertEqual(r["unknown_fields"]["future"], "[redacted]")
        self.assertEqual(r["constraints"], ["no deploy"])

    def test_parent_link_incomplete_and_linked(self):
        self.assertEqual(h.build({"parent_id": "p"}, known_ids={"x"})["parent_link"], "incomplete")
        self.assertEqual(h.build({"parent_id": "p"}, known_ids={"p"})["parent_link"], "linked")
        self.assertEqual(h.build({})["parent_link"], "root")

    def test_usage_missing_and_sources_separated(self):
        a = h.build({"usage": {"input_tokens": 10, "source": "provider"}})
        b = h.build({"usage": {"input_tokens": 5, "source": "estimate"}})
        c = h.build({})
        self.assertIn("usage unavailable", c["warnings"])
        total = h.sum_usage([a, b, c])["input_tokens"]
        self.assertEqual((total["provider"], total["estimate"], total["unknown_count"]), (10, 5, 1))

    def test_bad_values_unknown_and_version_warning(self):
        r = h.build({"schema_version": 9, "usage": {"input_tokens": -1, "output_tokens": True}})
        self.assertIsNone(r["usage"]["input_tokens"]["value"])
        self.assertTrue(r["warnings"])
        with self.assertRaises(ValueError):
            h.build([])


    def test_concurrent_workers_keep_records_and_usage_separate_and_digest_stable(self):
        import threading
        out = {}

        def work(i):
            out[i] = h.build({"task_id": f"t{i}", "worker_id": f"w{i}", "parent_id": "root",
                              "usage": {"input_tokens": i, "source": "provider"}}, known_ids={"root"})

        threads = [threading.Thread(target=work, args=(i,)) for i in range(16)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual({r["worker_id"] for r in out.values()}, {f"w{i}" for i in range(16)})
        self.assertEqual(h.sum_usage(list(out.values()))["input_tokens"]["provider"], sum(range(16)))
        self.assertEqual(out[3]["raw_sha256"], h.build({"task_id": "t3", "worker_id": "w3", "parent_id": "root",
                                                        "usage": {"input_tokens": 3, "source": "provider"}})["raw_sha256"])

    def test_record_is_advisory_and_carries_no_permission_grant(self):
        r = h.build({"constraints": ["no network"], "permissions": "allow all", "grant": True})
        self.assertTrue(r["advisory"])
        self.assertEqual(r["unknown_fields"]["permissions"], "allow all")  # preserved as data, never interpreted
        self.assertNotIn("permissions", {k for k in r if k != "unknown_fields"})


if __name__ == "__main__":
    unittest.main()
