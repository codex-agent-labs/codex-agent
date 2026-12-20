"""Late collection of a single SDK worker under the serial and early schedules.

Use the actual workflow displays, original observer, ZIP, receipt and shard
checks. GitHub responses, host products and elected plan state are fixtures.
"""

from pathlib import Path
import re
import unittest
from unittest.mock import patch

from ci.tests import test_sdk_worker_collection as fixture
from ci.tests.test_product_resume_capture import archive
from products.inventory import write_canonical_json
from products.registry import phase_instance_dependencies
from sdk_campaign_original_locator import fresh_sdk_worker_route


products = fixture.adapter
WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/product-validation.yml"
FAMILIES = {"csharp-binary": "sdk-csharp-binary", "ios-package": "sdk-ios-package"}


def display(job):
    body = WORKFLOW.read_text().split(f"\n  {job}:\n", 1)[1]
    body = re.split(r"^  [\w-]+:", body, maxsplit=1, flags=re.MULTILINE)[0]
    return "product-validation / " + re.search(r"^    name: (.+)$", body, re.MULTILINE)[1].strip("'\"")


class EarlyOriginalTest(unittest.TestCase):
    setUp = fixture.SdkWorkerCollectionTest.setUp
    names = fixture.SdkWorkerCollectionTest.names
    state = fixture.SdkWorkerCollectionTest.state
    shard = fixture.SdkWorkerCollectionTest.shard
    official_api = fixture.SdkWorkerCollectionTest.official_api

    def test_only_shared_prefix_dependencies(self):
        for family in FAMILIES:
            instance, = products.SDK_FAMILY_INSTANCES[family]
            sdk = {dep for dep in phase_instance_dependencies(instance) if dep.product == "sdk"}
            self.assertEqual({products.PhaseInstanceId("sdk", "sdk-ios", "binary", "ios")}
                             if family == "ios-package" else set(), sdk)

    def test_unexpanded_skip_never_shadows_the_one_success(self):
        for family, job in FAMILIES.items():
            for early in (True, False):
                with self.subTest(family=family, early=early):
                    self.collect(family, display(job + ("-early" if early else "")),
                                 display(job + ("" if early else "-early")))

    def test_original_verification_survives_early_execution(self):
        for family, job in FAMILIES.items():
            for fault in ("old-literal", "wrong-key", "wrong-attempt", "window", "tamper",
                          "workflow", "carried", "new-failure"):
                with self.subTest(family=family, fault=fault):
                    self.collect(family, display(job + "-early"), display(job), fault)

    def collect(self, family, active, skipped, fault=None):
        instance, = products.SDK_FAMILY_INSTANCES[family]
        wrong = {"wrong-key": "key", "wrong-attempt": "producer"}.get(fault)
        _, ready, _, expected, files = self.shard(
            instance.phase, component=instance.component, target=instance.target, wrong=wrong)
        destination = self.repository / f"build/collected-{self.counter}"
        name, artifact = fresh_sdk_worker_route(instance, dict(ready, producer=self.producer))
        self.assertEqual(name, active.replace("${{ matrix.target }}", instance.target))
        selected = {instance: ready}
        state = self.state(selected)
        if fault in ("carried", "new-failure"):
            write_canonical_json(self.discovery / "producer.json", self.producer)
            state.producer = dict(self.producer, runAttempt=3)
        env = dict(self.environment, GITHUB_RUN_ATTEMPT=str(state.producer["runAttempt"]))
        with products.verification_session(), patch.object(products, "_verified_product_state", return_value=state), \
                self.official_api(selected, {instance: archive(files)}) as (query, listing, download):
            api, pages = query.side_effect, listing.side_effect

            def observe(url, token):
                if url.endswith("/attempts/3"):
                    return dict(api(url[:-1] + "2", token), run_attempt=3, run_started_at="2026-09-08T11:00:00Z")
                data = api(url, token)
                if "/actions/artifacts/" in url and fault == "window":
                    return dict(data, created_at="2026-09-08T10:11:00Z")
                return data

            def listed(url, field, token):
                rows = pages(url.replace("/attempts/3/", "/attempts/2/"), field, token)
                if field != "jobs":
                    return rows
                resume, worker = rows
                if "/attempts/3/" in url:
                    worker = dict(worker, id=990, run_attempt=3,
                                  conclusion="failure" if fault == "new-failure" else "success")
                inactive = dict(worker, id=992, name=name if fault == "old-literal" else skipped,
                                conclusion="skipped", steps=[], runner_id=0)
                # The intervening serial state may finish after the early upload.
                prior = dict(worker, id=993, name="product-validation / sdk-collect-" + (
                    "6" if family == "csharp-binary" else "4"),
                    started_at="2026-09-08T10:12:00Z", completed_at="2026-09-08T10:13:00Z")
                return [resume, inactive, worker, prior]

            query.side_effect, listing.side_effect = observe, listed
            if fault == "tamper":
                fetch = download.side_effect

                def corrupt(item, token, destination, **kwargs):
                    fetch(item, token, destination, **kwargs)
                    raw = destination.read_bytes()
                    destination.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])

                download.side_effect = corrupt

            def collect():
                return products.collect_runtime_workers(
                    self.plan_path, self.discovery, self.discovery, destination,
                    trusted_workflow_sha="e" * 40 if fault == "workflow" else fixture.PIN,
                    repository_root=self.repository, environ=env, token="synthetic-token", sdk_family=family)

            if fault == "workflow":
                with self.assertRaisesRegex(ValueError, "workflow"):
                    collect()
                download.assert_not_called()
                return
            row, = collect()["rows"]
            if fault in (None, "carried"):
                self.assertEqual("success", row["result"], row["reason"])
                self.assertEqual((name, artifact), (row["jobName"], row["artifactName"]))
                verified = products.verify_phase_shard(destination / row["shardDirectory"], instance)
                self.assertEqual(expected["receiptBytes"], verified["receiptBytes"])
                self.assertEqual(self.producer, verified["receipt"]["producer"])
                if fault == "carried":
                    self.assertEqual(2, row["originalObservation"][0]["run"]["run_attempt"])
                    original = products._require_collected_sdk_original(
                        destination / row["shardDirectory"], verified, {"producer": state.producer}, fixture.PIN)
                    self.assertEqual(self.producer, original)
            else:
                self.assertEqual("failure", row["result"])
                self.assertIsNone(row["shardDirectory"])
                if fault == "old-literal":
                    self.assertIn("missing or ambiguous", row["reason"])
                    download.assert_not_called()
                if fault == "window":
                    self.assertIn("window", row["reason"])
                if fault == "tamper":
                    self.assertIn("caller-bound identity", row["reason"])
                if fault in ("wrong-key", "wrong-attempt"):
                    self.assertIn("elected plan and producer", row["reason"])
                if fault == "new-failure":
                    download.assert_not_called()
