"""One-shot specialist handoff on an authorized, persistent Linux sandbox."""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import socket
import sqlite3
import struct
import time


class Blocked(Exception):
    """A fail-closed transition with a non-sensitive diagnostic."""


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def text(value):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 2000


def authorized(policy, request, actor, now):
    """Policy is provisioned outside the checkout by the sandbox authority."""
    source, target = (policy["agents"][request[key]] for key in ("sender", "recipient"))
    decision = policy["decisions"][request["authority"]]
    capability = request["competency"]
    if not (
        policy["enabled"] is True and policy["environment"] == "git-pilot" and policy["paid_execution"] is False
        and decision["approved"] is True and decision["revoked"] is False
        and isinstance(decision["not_before"], int) and isinstance(decision["expires"], int)
        and decision["not_before"] <= now < decision["expires"]
        and decision["actor_id"] == actor and decision["request"] == request
        and request["sender"] != request["recipient"]
        and [request["sender"], request["recipient"], capability] in policy["routes"]
        and request["scope"] == "read-only"
        and request["issue"] == 157
        and re.fullmatch(r"[0-9a-f]{40}", request["revision"])
        and all(text(request[k]) for k in ("mission", "task", "next_action", "authority"))
        and isinstance(request["criteria"], list) and 0 < len(request["criteria"]) <= 10
        and all(map(text, request["criteria"]))
        and isinstance(request["depends_on"], list) and len(request["depends_on"]) <= 10
        and all(re.fullmatch(r"[0-9a-f]{64}", key) for key in request["depends_on"])
        and "prepare" in source["permissions"] and "review" in target["permissions"]
        and capability in target["competencies"]
        and isinstance(target["uid"], int) and target["uid"] > 0
        and all(
            p["enabled"] is True and p["contract"]["authorized"] is True
            and text(p["contract"]["version"])
            and re.fullmatch(r"[0-9a-f]{64}", p["contract"]["sha256"])
            and p["contract"]["not_before"] <= now < p["contract"]["expires"]
            for p in (source, target)
        )
    ):
        raise Blocked("authorization or applicability rejected")
    return target


@contextmanager
def transaction(db):
    with sqlite3.connect(db, timeout=10) as conn:
        conn.execute("BEGIN IMMEDIATE")
        yield conn


def find(journal, key):
    try:
        return journal[key]
    except KeyError:
        raise Blocked("transfer absent") from None


@contextmanager
def edit(store):
    original, version = store.read()
    if (not isinstance(original, dict) or original.get("schema") != 1
            or not isinstance(original.get("transfers"), dict)
            or not all(isinstance(item, dict) and item.get("id") == key
                       and isinstance(item.get("events"), list)
                       for key, item in original["transfers"].items())):
        raise Blocked("integridade do journal inválida. Reconciliar com o histórico Git preservado.")
    journal = json.loads(encode(original))
    yield journal["transfers"]
    if journal != original and not store.cas(version, journal):
        raise Blocked("journal changed concurrently; reconcile persisted state")


def append_event(transfer, state, actor, evidence):
    transfer["events"].append({"state": state, "actor": actor, "evidence": evidence,
                              "at": datetime.now(timezone.utc).isoformat()})


def record(transfer, state, actor, evidence, *, owner=None, outcome=None):
    append_event(transfer, state, actor, evidence)
    transfer.update(state=state, owner=owner or transfer["owner"], outcome=outcome)


def reserve(store, binding, profile, run, *, label_event=None):
    req = binding["request"]
    stage = digest([req[k] for k in ("repository", "issue", "mission", "task", "revision")])
    key = digest([stage, req["sender"], req["recipient"]])
    with edit(store) as journal:
        existing = next((item for item in journal.values() if item["stage"] == stage), None)
        if existing:
            if existing["id"] != key or existing["binding"] != binding:
                raise Blocked("conflicting handoff for task revision")
            if label_event is not None and not any(
                event["state"] == "label_observed" for event in existing["events"]
            ):
                append_event(existing, "label_observed", req["sender"], label_event)
            return key
        for dependency in req["depends_on"]:
            previous = find(journal, dependency)
            prior = previous["binding"]["request"]
            if (prior["repository"], prior["issue"], prior["revision"]) != (
                req["repository"], req["issue"], req["revision"]
            ) or previous["state"] != "completed" or previous["outcome"]["status"] != "concluded":
                raise Blocked("dependency pending or divergent")
        if "max_active" in profile:
            count = sum(item["recipient"] == req["recipient"]
                        and item["state"] not in ("completed", "returned", "changes_required")
                        for item in journal.values())
            if not 0 <= count < profile["max_active"]:
                raise Blocked("recipient capacity unavailable")
        journal[key] = {"id": key, "stage": stage, "recipient": req["recipient"],
                        "binding": binding, "owner": req["sender"], "events": [],
                        "publication": None}
        if label_event is not None:
            append_event(journal[key], "label_observed", req["sender"], label_event)
        record(journal[key], "prepared", req["sender"], run)
    return key


class Specialist:
    """Local sandbox transport. Linux authenticates the peer's effective UID."""

    def __init__(self, profile):
        self.profile = profile

    def exchange(self, operation, phase, key, binding):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
            channel.settimeout(10)
            channel.connect(self.profile["socket"])
            _, uid, _ = struct.unpack("3i", channel.getsockopt(
                socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
            if uid != self.profile["uid"] or uid == os.geteuid():
                raise Blocked("specialist identity rejected")
            payload = encode({"operation": operation, "phase": phase, "id": key,
                              "binding": binding}).encode()
            if len(payload) >= 32768:
                raise Blocked("handoff payload exceeds limit")
            channel.sendall(payload + b"\n")
            with channel.makefile("rb") as stream:
                raw = stream.readline(32769)
            if len(raw) > 32768 or not raw.endswith(b"\n"):
                raise Blocked("specialist receipt missing or oversized")
            return json.loads(raw)


FINAL_RESULTS = frozenset(("completed", "returned", "changes_required", "unverified"))


PHASES = {
    "prepared": ("receive", "dispatch_reserved", "received"),
    "received": ("decide", "decision_reserved", "accepted"),
    "accepted": ("start", "start_reserved", "started"),
    "started": ("review", "execution_reserved", "completed"),
}


def advance(store, key, specialist, authorize, run, *, deadline):
    try:
        return _advance(store, key, specialist, authorize, run, deadline)
    except Blocked as exc:
        with edit(store) as journal:
            transfer = find(journal, key)
            if transfer["state"] not in FINAL_RESULTS:
                event = {"state": "blocked", "actor": "runtime", "run": run,
                         "at": datetime.now(timezone.utc).isoformat(),
                         "owner": transfer["owner"], "reason": str(exc),
                         "next_action": "Conciliar recibo e autorização no sandbox."}
                transfer["events"].append(event)
        raise


def _advance(store, key, specialist, authorize, run, deadline):
    """Persist each reservation before sending. Recover only through lookup."""
    while time.monotonic() < deadline:
        with edit(store) as journal:
            transfer = find(journal, key)
            state = transfer["state"]
            if state in FINAL_RESULTS:
                return transfer
            req = transfer["binding"]["request"]
            authorize()
            operation = "lookup"
            if state in PHASES:
                phase, reserved, success = PHASES[state]
                record(transfer, reserved, req["sender"], run)
                operation = "submit"
            else:
                phase, reserved, success = next(v for v in PHASES.values() if v[1] == state)

        try:
            reply = specialist.exchange(operation, phase, key, transfer["binding"])
        except (OSError, ValueError, Blocked):
            raise Blocked("specialist outcome uncertain; reconcile by lookup") from None
        if not isinstance(reply, dict) or (
            reply.get("id"), reply.get("binding_sha256"), reply.get("actor"), reply.get("phase")
        ) != (key, digest(transfer["binding"]), req["recipient"], phase):
            raise Blocked("receipt binding invalid; reconcile by lookup")
        status = reply.get("status")
        if status == "pending":
            time.sleep(0.2)
            continue

        with edit(store) as journal:
            current = find(journal, key)
            if current["state"] != reserved:
                continue
            authorize()
            if current["owner"] != req["sender" if phase in ("receive", "decide") else "recipient"]:
                raise Blocked("owner conflict")
            evidence = {"receipt_sha256": digest(reply), "run": run,
                        "authenticated_uid": specialist.profile["uid"]}
            if phase == "decide" and status == "returned":
                if not all(text(reply.get(k)) for k in ("reason", "next_action")):
                    raise Blocked("return receipt incomplete")
                record(current, "returned", req["recipient"], evidence,
                       outcome={k: reply[k] for k in ("status", "reason", "next_action")})
                continue
            if status != success:
                raise Blocked("receipt transition invalid; reconcile by lookup")
            if phase == "receive":
                record(current, "dispatched", req["sender"], evidence)
                record(current, success, req["recipient"], evidence)
            elif phase == "decide":
                record(current, success, req["recipient"], evidence, owner=req["recipient"])
            elif phase == "start":
                record(current, success, req["recipient"], evidence)
            else:
                finish(current, reply, evidence)
    raise Blocked("response deadline reached; preserve reservation and reconcile")


def finish(current, reply, evidence):
    req = current["binding"]["request"]
    checks = reply.get("checks")
    verified = (reply.get("delivery") == current["binding"]["delivery"]
                and isinstance(checks, list) and len(checks) == len(req["criteria"])
                and all(isinstance(check, dict) and check.get("criterion") == criterion
                        and check.get("result") in ("pass", "fail")
                        and text(check.get("finding"))
                        for criterion, check in zip(req["criteria"], checks)))
    verdict = reply.get("verdict")
    outcome = {"status": "unverified", "next_action": "Reconciliar parecer e evidências."}
    if verified and text(reply.get("next_action")):
        if verdict == "approved" and all(check["result"] == "pass" for check in checks):
            outcome["status"] = "concluded"
        elif verdict == "changes_required" and any(check["result"] == "fail" for check in checks):
            outcome["status"] = "changes_required"
        outcome.update(checks=[{k: check[k] for k in ("criterion", "result", "finding")}
                               for check in checks], next_action=reply["next_action"])
    record(current, "delivered", req["recipient"], evidence)
    state = "completed" if outcome["status"] == "concluded" else outcome["status"]
    record(current, state, req["recipient"], evidence, outcome=outcome)
