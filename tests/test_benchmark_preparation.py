"""Offline preparation scaling and frozen-evidence compatibility regressions."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from classification_bench import benchmark as B
from classification_bench.adapter_runtime import OfflineRuntime, registry
from classification_bench.evidence import put_artifact
from classification_bench.manifest import canonical_bytes, digest


class MutatingPreparationAdapter(B.SyntheticAdapter):
    """An extension whose plan edits must not receive a stale cached digest."""

    def __init__(self, config):
        super().__init__(config)
        self.plan_hashes = []

    def prepare(self, plan, request, prompt):
        # Return to the original state on alternating calls. A final hash alone
        # would miss this, while earlier manifests need the intermediate hash.
        plan["task"]["name"] = "changed" if len(self.plan_hashes) % 2 == 0 else "fictional"
        self.plan_hashes.append(digest(canonical_bytes(plan)))
        return super().prepare(plan, request, prompt)


class PreparationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="benchmark-preparation-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.task = {"name": "fictional", "input_keys": ["text"],
                     "fields": [{"name": "kind", "labels": ["a", "b"]}]}
        self.experiment = {
            "configs": [{"id": "c", "model": "synthetic-only", "settings": {
                "adapter": "synthetic", "response_mode": "first_label"}}],
            "prompts": [{"id": "p", "text": "Classify."}],
            "repeats": 1, "batch_size": 1}
        self.config = {"schema_version": 1, "task": str(self.root / "task.json"),
                       "experiment": str(self.root / "experiment.json"),
                       "inputs": str(self.root / "inputs.json"),
                       "database": str(self.root / "state.sqlite"),
                       "artifacts": str(self.root / "artifacts"),
                       "scope": "synthetic:preparation", "cap": 100,
                       "currency": "SYN", "scale": 1, "max_concurrency": 1,
                       "provider_limits": {"synthetic": 1}, "authorization_file": None,
                       "on_budget_exhausted": "pause"}
        self.config_path = self.root / "config.json"
        self.write_fixture(2)

    def write_fixture(self, records):
        inputs = {"records": [{"id": f"r{i}", "input": {
            "text": f"Fictional item {i}: " + "alpha " * 50}} for i in range(records)]}
        for name, value in (("task", self.task), ("experiment", self.experiment),
                            ("inputs", inputs), ("config", self.config)):
            (self.root / f"{name}.json").write_text(json.dumps(value))

    def assert_read_only_preview(self):
        self.assertFalse(Path(self.config["database"]).exists())
        self.assertFalse(Path(self.config["artifacts"]).exists())

    def test_full_plan_serializations_are_constant_at_realistic_sizes(self):
        self.experiment["prompts"] = [{"id": f"p{i}", "text": f"Classify {i}."}
                                      for i in range(3)]
        self.experiment["repeats"] = 3
        for records in (60, 200):
            with self.subTest(requests=records * 9):
                self.write_fixture(records)
                plan_serializations = []

                def counted(value):
                    encoded = canonical_bytes(value)
                    if isinstance(value, dict) and set(value) == {
                            "schema_version", "task", "experiment", "requests"}:
                        plan_serializations.append(digest(encoded))
                    return encoded

                with patch.object(B, "canonical_bytes", counted):
                    _, plan, _, materials, _ = B._load(self.config_path)
                self.assertEqual(len(materials), records * 9)
                self.assertEqual(len(plan_serializations), 2)
                self.assertEqual(plan_serializations, [digest(canonical_bytes(plan))] * 2)
                expected_sha = digest(canonical_bytes(plan))
                self.assertTrue(all(json.loads(m["manifest"])["plan_sha256"] == expected_sha
                                    for m in materials))
                self.assert_read_only_preview()

    def test_supplied_adapter_keeps_per_request_hashing_even_for_builtin_type(self):
        supplied = B.SyntheticAdapter(self.experiment["configs"][0])
        mutating = MutatingPreparationAdapter(self.experiment["configs"][0])
        # Deliberately use the exact built-in type with an instance override.
        supplied.prepare = mutating.prepare
        result = B.preview(self.config_path, adapter=supplied)
        self.assertEqual(result["request_count"], 2)
        mutating.plan_hashes.clear()
        _, plan, _, materials, _ = B._load(self.config_path, adapter=supplied)
        self.assertTrue(all(m["adapter"] is supplied for m in materials))
        self.assertEqual([json.loads(m["manifest"])["plan_sha256"] for m in materials],
                         mutating.plan_hashes[-2:])
        self.assertEqual(plan["task"]["name"], "fictional")
        self.assert_read_only_preview()

    def test_builtin_fast_path_keeps_every_manifest_and_request_byte(self):
        from tests.test_adapters import bound_config
        from tests.test_decision_adapters import fixture as decision_fixture
        from tests.test_subscription_adapters import config as subscription_config

        cases = [(self.experiment["configs"][0], "SYN", 1),
                 ({"id": "unsupported", "model": "unavailable", "settings": {}}, "SYN", 1),
                 (bound_config(), "USD", 1_000_000),
                 (subscription_config("codex"), "REQ", 1)]
        cases.extend((decision_fixture(kind)[0], "USD", 1_000_000)
                     for kind in ("liquid_decide", "solar_decide", "qwen_decision",
                                  "clef_decide", "clef_flash_decide"))
        for cfg, currency, scale in cases:
            with self.subTest(adapter=cfg["settings"].get("adapter")):
                self.experiment["configs"] = [cfg]
                self.config.update(currency=currency, scale=scale,
                                   authorization_file=None if currency == "SYN" else str(self.root / "authorization.json"))
                self.write_fixture(2)
                cached = B._load(self.config_path)
                self.assertTrue(B._read_only_preparation(
                    {cfg["id"]: cached[3][0]["runtime"]}, {cfg["id"]: cached[3][0]["adapter"]}))
                with patch.object(B, "_read_only_preparation", return_value=False):
                    per_request = B._load(self.config_path)
                self.assertEqual(cached[:3], per_request[:3])
                self.assertEqual(cached[4], per_request[4])
                self.assertEqual([(m["manifest"], m["prepared"], m["request"]) for m in cached[3]],
                                 [(m["manifest"], m["prepared"], m["request"]) for m in per_request[3]])
                self.assert_read_only_preview()

    def test_registered_mutating_extension_keeps_intermediate_plan_digests(self):
        registry.register("preparation-extension", OfflineRuntime(MutatingPreparationAdapter))
        self.addCleanup(registry.unregister, "preparation-extension")
        # The extension factory accepts the usual synthetic controls; only the
        # registry route differs from the built-in pair.
        with patch.object(B, "_runtime", return_value=registry.get("preparation-extension")):
            _, plan, _, materials, _ = B._load(self.config_path)
        current = materials[0]["adapter"]
        self.assertEqual([json.loads(m["manifest"])["plan_sha256"] for m in materials],
                         current.plan_hashes)
        self.assertNotEqual(current.plan_hashes[0], current.plan_hashes[1])
        self.assertEqual(plan["task"]["name"], "fictional")
        self.assert_read_only_preview()

    def test_registry_instance_override_does_not_inherit_builtin_read_only_contract(self):
        supplied = B.SyntheticAdapter(self.experiment["configs"][0])
        mutating = MutatingPreparationAdapter(self.experiment["configs"][0])
        supplied.prepare = mutating.prepare
        runtime = OfflineRuntime(lambda config: supplied)
        with patch.object(B, "_runtime", return_value=runtime):
            _, _, _, materials, _ = B._load(self.config_path)
        self.assertEqual([json.loads(m["manifest"])["plan_sha256"] for m in materials],
                         mutating.plan_hashes)
        self.assertNotEqual(mutating.plan_hashes[0], mutating.plan_hashes[1])
        self.assert_read_only_preview()

    def test_builtin_plan_drift_fails_before_any_admission(self):
        original = B.SyntheticAdapter.prepare

        def changed(adapter, plan, request, prompt):
            prepared = original(adapter, plan, request, prompt)
            plan["task"]["name"] = "drifted"
            return prepared

        with patch.object(B.SyntheticAdapter, "prepare", changed):
            with self.assertRaisesRegex(B.BenchmarkError, "plan changed during read-only preparation"):
                B.run(self.config_path)
        self.assert_read_only_preview()
        self.assertFalse(Path(self.config["database"] + ".runner.lock").exists())

    def test_managed_manifests_keep_logical_plan_and_storage_request_binding(self):
        self.config.update(schema_version=2, aggregate={
            "parent_scope": "synthetic:parent", "allocation_id": "a", "phase": "smoke"})
        self.write_fixture(2)
        _, plan, binding, materials, _ = B._load(self.config_path)
        for request, material in zip(plan["requests"], materials):
            logical = request["request_id"]
            storage = digest(canonical_bytes({"run_sha256": binding, "logical_request_id": logical}))
            manifest = json.loads(material["manifest"])
            self.assertEqual(manifest["plan_sha256"], digest(canonical_bytes(plan)))
            self.assertEqual(manifest["logical_request_id"], logical)
            self.assertEqual(manifest["request_id"], storage)
            self.assertEqual(material["prepared"].request_id, logical)
            self.assertEqual(manifest["request_sha256"], digest(material["prepared"].body))
        self.assert_read_only_preview()

    def test_historical_source_digest_stays_readable_and_resume_remains_strict(self):
        original = OfflineRuntime.source_digests

        def older(runtime, adapter):
            result = original(runtime, adapter)
            result["adapter_source_sha256"] = "a" * 64
            return result

        with patch.object(OfflineRuntime, "source_digests", older):
            self.assertEqual(B.run(self.config_path)["status"], "completed")
        artifacts = Path(self.config["artifacts"])
        saved = {p: p.read_bytes() for p in artifacts.rglob("*") if p.is_file()}
        self.assertEqual(B.status(self.config_path)["states"], {"response_saved": 2})
        operations = B.export_operations(self.config_path)
        self.assertTrue(all(row["adapter_source_sha256"] == "a" * 64 for row in operations))
        self.assertEqual(len(B.export_predictions(self.config_path)["records"]), 2)
        # Make the current hash shard available so the enrollment check, rather
        # than an incidental missing artifact, proves the dispatch rejection.
        for material in B._load(self.config_path)[3]:
            put_artifact(artifacts, material["manifest"], "application/json")
        with patch.object(B.SyntheticAdapter, "dispatch") as dispatch:
            with self.assertRaisesRegex(ValueError, "enrolled evidence changed"):
                B.run(self.config_path)
            dispatch.assert_not_called()
        for path, contents in saved.items():
            self.assertEqual(path.read_bytes(), contents)


if __name__ == "__main__":
    unittest.main()
