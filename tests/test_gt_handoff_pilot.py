import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from unittest.mock import patch

from scripts.gt_handoff_actions import HandoffStore, publish
from scripts import gt_handoff_recipient as recipient
from scripts.gt_handoff_pilot import Blocked, advance, authorized, digest, edit, find, reserve


class GitJournal:
    def __init__(self):
        self.lock = threading.Lock()
        self.saved = {"schema": 1, "transfers": {}}

    def read(self):
        with self.lock:
            return self.saved, digest(self.saved)

    def cas(self, version, value):
        with self.lock:
            if digest(self.saved) != version:
                return False
            self.saved = value
            return True


class Endpoint:
    profile = {"uid": 1234}

    def __init__(self):
        self.calls = []
        self.receipts = {}
        self.entered = threading.Event()
        self.release = None
        self.timeout = None
        self.decision = "accepted"
        self.verdict = "approved"
        self.delivery_mode = "matching"

    def exchange(self, operation, phase, key, binding):
        if operation == "submit":
            self.calls.append(phase)
            self.receipts[phase] = {
                "id": key, "phase": phase, "actor": binding["request"]["recipient"],
                "binding_sha256": digest(binding), "status": {
                    "receive": "received", "decide": self.decision, "start": "started",
                    "review": "completed",
                }[phase],
            }
            if phase == "decide":
                self.receipts[phase].update(reason="AUSENTE", next_action="Reapresentar evidência.")
            if phase == "review":
                self.receipts[phase].update(
                    verdict=self.verdict, next_action="Registrar parecer.",
                    delivery={"sha256": "c" * 64} if self.delivery_mode == "divergent" else binding["delivery"],
                    checks=[{"criterion": "evidence", "finding": "fixture",
                             "result": "pass" if self.verdict == "approved" else "fail"}],
                )
                if self.delivery_mode == "missing":
                    del self.receipts[phase]["delivery"]
            if phase == "receive" and self.release is not None:
                self.entered.set()
                self.release.wait(5)
            if phase == self.timeout:
                raise TimeoutError
        return self.receipts[phase]


class HandoffTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.store = GitJournal()
        self.request = dict(repository="synthetic/repo", issue=157, mission="pilot", task="one",
                            revision="a" * 40, sender="ENG", recipient="QA", authority="decision",
                            scope="read-only", competency="review", next_action="review",
                            criteria=["evidence"], depends_on=[])
        contract = dict(authorized=True, version="1", sha256="a" * 64, not_before=0, expires=200)
        profile = dict(enabled=True, contract=contract, uid=1234, competencies=["review"],
                       permissions=["prepare", "review"])
        self.decision = dict(approved=True, revoked=False, not_before=0, expires=200,
                             actor_id="4", request=self.request)
        self.policy = dict(enabled=True, environment="git-pilot", paid_execution=False, routes=[["ENG", "QA", "review"]],
                           decisions={"decision": self.decision}, agents={"ENG": profile, "QA": profile})
        self.binding = dict(request=self.request, delivery={"sha256": "b" * 64})
        self.endpoint = Endpoint()

    def permit(self):
        return authorized(self.policy, self.request, "4", 100)

    def prepare(self):
        return reserve(self.store, self.binding, self.permit(), "run-1")

    def run_transfer(self, key):
        return advance(self.store, key, self.endpoint, self.permit, "run-1",
                       deadline=time.monotonic() + 3)

    def state(self, key):
        with edit(self.store) as journal:
            return find(journal, key)

    def test_happy_path_and_duplicate(self):
        key = self.prepare()
        self.assertEqual(self.state(key)["owner"], "ENG")
        result = self.run_transfer(key)
        self.assertEqual(result["owner"], "QA")
        self.assertEqual(result["outcome"]["status"], "concluded")
        self.assertEqual([x["state"] for x in result["events"] if not x["state"].endswith("_reserved")],
                         ["prepared", "dispatched", "received", "accepted", "started", "delivered", "completed"])
        self.assertEqual(self.prepare(), key)
        self.assertEqual(result, self.run_transfer(key))
        self.assertEqual(self.endpoint.calls, ["receive", "decide", "start", "review"])
        with self.assertRaises(Blocked):
            reserve(self.store, dict(self.binding, delivery={"sha256": "c" * 64}), self.permit(), "run-2")

    def test_return_preserves_ownership(self):
        self.endpoint.decision = "returned"
        result = self.run_transfer(self.prepare())
        self.assertEqual((result["owner"], result["state"]), ("ENG", "returned"))
        self.assertEqual(result["outcome"]["reason"], "AUSENTE")
        self.assertEqual(self.endpoint.calls, ["receive", "decide"])

    def test_second_specialty(self):
        self.request.update(sender="PRODUCT", recipient="UX")
        self.policy["agents"].update(PRODUCT=self.policy["agents"]["ENG"],
                                     UX=dict(self.policy["agents"]["QA"], competencies=["design"]))
        self.request["competency"] = "design"
        self.policy["routes"].append(["PRODUCT", "UX", "design"])
        self.assertEqual(self.run_transfer(self.prepare())["owner"], "UX")

    def test_timeout_and_reopen_reconcile_without_resubmitting(self):
        for phase, owner in (("receive", "ENG"), ("decide", "ENG"), ("review", "QA")):
            with self.subTest(phase=phase):
                self.request["task"] = phase
                self.endpoint = Endpoint()
                self.endpoint.timeout = phase
                key = self.prepare()
                with self.assertRaises(Blocked):
                    self.run_transfer(key)
                self.assertEqual(self.state(key)["owner"], owner)
                reopened = GitJournal()
                reopened.saved, _ = self.store.read()
                self.store = reopened
                self.assertEqual(self.run_transfer(key)["outcome"]["status"], "concluded")
                self.assertEqual(self.endpoint.calls.count(phase), 1)

    def test_concurrent_reconciliation(self):
        self.endpoint.release = threading.Event()
        key = self.prepare()
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.run_transfer, key)
            self.assertTrue(self.endpoint.entered.wait(2))
            second = pool.submit(self.run_transfer, self.prepare())
            try:
                self.assertEqual(second.result(timeout=2)["state"], "completed")
            finally:
                self.endpoint.release.set()
            self.assertEqual(first.result(timeout=2), second.result(timeout=2))
        self.assertEqual(self.endpoint.calls, ["receive", "decide", "start", "review"])

    def test_authorization_rejects_identity_scope_revocation_expiry_and_disabled(self):
        with self.assertRaises(Blocked):
            authorized(self.policy, self.request, "5", 100)
        with self.assertRaises(Blocked):
            authorized(self.policy, self.request, "4", 200)
        with self.assertRaises(Blocked):
            authorized(self.policy, {**self.request, "scope": "write"}, "4", 100)
        self.decision["revoked"] = True
        with self.assertRaises(Blocked):
            self.prepare()
        self.decision["revoked"] = False
        self.policy["enabled"] = False
        with self.assertRaises(Blocked):
            self.prepare()
        self.assertEqual(self.endpoint.calls, [])

    def test_result_classification(self):
        self.endpoint.verdict = "changes_required"
        result = self.run_transfer(self.prepare())
        self.assertEqual(result["outcome"]["status"], "changes_required")
        self.assertEqual(result["state"], "changes_required")

    def test_unverified_evidence_is_publishable_without_completion(self):
        for mode in ("missing", "divergent"):
            with self.subTest(mode=mode):
                self.request["task"] = mode
                self.endpoint = Endpoint()
                self.endpoint.delivery_mode = mode
                key = self.prepare()
                result = self.run_transfer(key)
                self.assertEqual(result["outcome"]["status"], "unverified")
                self.assertEqual(result["state"], "unverified")
                self.assertEqual(result["owner"], "QA")
                self.assertNotIn("completed", [event["state"] for event in result["events"]])
                self.assertEqual(self.run_transfer(key), result)
                self.assertEqual(self.endpoint.calls.count("review"), 1)
                def post(method, url, token, payload):
                    self.assertEqual(method, "POST")
                    self.assertIn('"status": "unverified"', payload["body"])
                    return {"id": 123}
                self.assertTrue(publish(self.store, key, "synthetic", post).endswith("issuecomment-123"))

    def test_incomplete_journal_blocks_without_writes(self):
        for saved in ({"schema": 1}, {"schema": 1, "transfers": []}):
            with self.subTest(saved=saved):
                self.store.saved = saved
                with patch.object(self.store, "cas") as write:
                    with self.assertRaisesRegex(Blocked, "integridade do journal.*Reconciliar"):
                        self.prepare()
                    write.assert_not_called()
                self.assertEqual(self.store.saved, saved)
        self.assertEqual(self.endpoint.calls, [])

    @patch("scripts.gt_handoff_actions.time.sleep")
    def test_journal_read_recovers_and_limits_transient_failures(self, sleep):
        store = HandoffStore("synthetic")
        expected = {"schema": 1, "transfers": {}}, "git-sha"
        with patch.object(store, "get", side_effect=[TimeoutError, expected]) as read:
            self.assertEqual(store.read(), expected)
            self.assertEqual(read.call_count, 2)
        with patch.object(store, "get", side_effect=TimeoutError) as read:
            with self.assertRaisesRegex(Blocked, "três tentativas.*reconciliar"):
                store.read()
            self.assertEqual(read.call_count, 3)
        with patch.object(store, "get", side_effect=ValueError("malformed")) as read:
            with self.assertRaises(ValueError):
                store.read()
            read.assert_called_once()
        self.assertEqual(sleep.call_count, 3)

    def test_recipient_persists_explicit_decision_and_fences_review(self):
        key = self.prepare()
        db = self.directory / "recipient.sqlite"
        recipient.initialize(db)
        config = {"agent": "QA", "binding_sha256": digest(self.binding),
                  "handlers": {"receive": "receive", "decide": "decide"}}
        calls = []

        def invoke(handler, message):
            calls.append(handler)
            return {"status": {"receive": "received", "decide": "accepted"}[handler]}

        def send(phase, operation="submit"):
            return recipient.respond(db, config, dict(id=key, phase=phase,
                                     operation=operation, binding=self.binding), invoke)

        with self.assertRaises(Blocked):
            send("review")
        self.assertEqual(send("receive")["status"], "received")
        self.assertEqual(send("decide")["status"], "accepted")
        recipient.initialize(db)
        self.assertEqual(send("decide", "lookup")["status"], "accepted")
        self.assertEqual(send("decide")["status"], "accepted")
        self.assertEqual(calls, ["receive", "decide"])

    def test_publication_definite_failure_and_ambiguous_recovery(self):
        key = self.prepare()
        self.run_transfer(key)
        comments = []

        def denied(method, url, token, payload=None):
            raise HTTPError(url, 403, "denied", None, None)

        def recover(method, url, token, payload=None):
            if method == "POST":
                comments.append(dict(id=313, body=payload["body"], user={"login": "github-actions[bot]"}))
                raise TimeoutError
            return comments

        with self.assertRaises(Blocked):
            publish(self.store, key, "synthetic", denied)
        with self.assertRaises(TimeoutError):
            publish(self.store, key, "synthetic", recover)
        self.assertTrue(publish(self.store, key, "synthetic", recover).endswith("issuecomment-313"))
        self.assertTrue(publish(self.store, key, "synthetic", recover).endswith("issuecomment-313"))
        self.assertEqual(len(comments), 1)
        self.assertEqual(self.endpoint.calls.count("review"), 1)
