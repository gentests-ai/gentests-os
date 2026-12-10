"""GitHub Actions entry point for the isolated handoff pilot."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener

from scripts.gt47_t08_executor_https import _RejectRedirects
from scripts.gt47_t06_groq_runner import GitHubStore
from scripts.gt_handoff_pilot import (
    Blocked, FINAL_RESULTS, Specialist, advance, authorized, edit, encode, find, reserve,
)

CONFIG_DIR = Path("/etc/gt-handoff-157")
REPOSITORY = "gentests-ai/gentests-os"
API = f"https://api.github.com/repos/{REPOSITORY}/issues/157/comments"


class HandoffStore(GitHubStore):
    commit_message = "GT handoff #157 journal"
    request_timeout = 5
    transient_read_statuses = (408, 500, 502, 503, 504)

    def __init__(self, token):
        super().__init__(token)
        self.branch = "gt-handoff-157-state"

    def read(self):
        for delay in (0.25, 0.5, None):
            try:
                return self.get("gt-handoff-157.json")
            except HTTPError as error:
                if error.code not in self.transient_read_statuses:
                    raise
            except (TimeoutError, ConnectionError, URLError):
                pass
            if delay is not None:
                time.sleep(delay)
        raise Blocked("leitura do journal indisponível após três tentativas. "
                      "Restabelecer acesso e reconciliar com o histórico Git antes de retomar.")

    def cas(self, version, state):
        if not version:
            raise Blocked("missing Git journal version")
        return self.put("gt-handoff-157.json", state, version)


def snapshot(path, sha, limit):
    if not re.fullmatch(r"[a-zA-Z0-9_.\-/]+", path) or any(
        part in ("", ".", "..") for part in path.split("/")
    ):
        raise Blocked("invalid snapshot path")
    data = subprocess.check_output(["git", "show", f"{sha}:{path}"], stderr=subprocess.DEVNULL)
    if len(data) > limit:
        raise Blocked("snapshot exceeds pilot limit")
    return hashlib.sha256(data).hexdigest()


def read_policy():
    # The dedicated runner may read this policy but must not be able to edit it.
    with (CONFIG_DIR / "policy.json").open("rb") as stream:
        info = os.fstat(stream.fileno())
        if info.st_uid != 0 or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise Blocked("policy file is not controlled by sandbox authority")
        raw = stream.read(65537)
        if len(raw) > 65536:
            raise Blocked("sandbox policy too large")
        return json.loads(raw)


def configuration():
    policy = read_policy()
    ref = os.environ["GT_REF"]
    sha = os.environ["GT_SHA"]
    actor = os.environ["GT_ACTOR_ID"]
    run_id = os.environ["GT_RUN_ID"]
    if not (
        os.environ["GT_REPOSITORY"] == REPOSITORY and policy["repository"] == REPOSITORY
        and os.environ["GT_EVENT"] == "workflow_dispatch" and policy["ref"] == ref
        and policy["workflow_ref"] == os.environ["GT_WORKFLOW_REF"]
        and os.environ["GT_TRIGGERING_ACTOR"] == os.environ["GT_ACTOR"]
        and re.fullmatch(r"[0-9a-f]{40}", sha) and re.fullmatch(r"[0-9]+", run_id)
        and subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip() == sha
    ):
        raise Blocked("workflow identity or revision rejected")
    return policy, sha, actor, f"https://github.com/{REPOSITORY}/actions/runs/{run_id}"


def dispatch(store, policy, sha, actor, run, authority):
    request = policy["decisions"][authority]["request"]
    if (request["repository"], request["revision"], request["authority"]) != (
        REPOSITORY, sha, authority
    ):
        raise Blocked("decision binding rejected")
    profile = authorized(policy, request, actor, time.time())
    contracts = {}
    for agent in (request["sender"], request["recipient"]):
        contract = policy["agents"][agent]["contract"]
        if snapshot(contract["path"], sha, 50000) != contract["sha256"]:
            raise Blocked("contract snapshot mismatch")
        contracts[agent] = {k: contract[k] for k in ("path", "version", "sha256")}
    path = request["artifact"]
    delivery = {"sha256": snapshot(path, sha, 50000), "revision": sha, "path": path,
                "url": f"https://github.com/{REPOSITORY}/blob/{sha}/{path}"}
    binding = {"request": request, "delivery": delivery, "contracts": contracts}
    key = reserve(store, binding, profile, run)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"handoff_id={key}\n")
    def recheck():
        updated = read_policy()
        if (updated["ref"], updated["workflow_ref"], updated["repository"]) != (
            policy["ref"], policy["workflow_ref"], policy["repository"]
        ) or updated["agents"][request["sender"]] != policy["agents"][request["sender"]]:
            raise Blocked("sandbox policy binding changed")
        if authorized(updated, request, actor, time.time()) != profile:
            raise Blocked("recipient configuration changed")

    advance(store, key, Specialist(profile), recheck, run, deadline=time.monotonic() + 90)


def github_call(method, url, token, payload=None):
    request = Request(url, method=method,
                      headers={"Authorization": f"Bearer {token}",
                               "Accept": "application/vnd.github+json",
                               "Content-Type": "application/json",
                               "X-GitHub-Api-Version": "2022-11-28"},
                      data=None if payload is None else encode(payload).encode())
    with build_opener(_RejectRedirects()).open(request, timeout=10) as response:
        return json.loads(response.read(4_000_001))


def publish(store, key, token, call=github_call):
    """Recover an ambiguous comment creation by searching for the exact bot record."""
    with edit(store) as journal:
        transfer = find(journal, key)
        if transfer["state"] not in FINAL_RESULTS:
            raise Blocked("terminal result pending")
        previous = transfer["publication"]
        if previous and previous != "reserved":
            return previous
        marker = f"<!-- gt-handoff-157:{key} -->"
        fields = ("id", "state", "owner", "binding", "events", "outcome")
        body = marker + "\n### Registro do handoff\n\n" + "\n".join(
            "    " + line for line in json.dumps(
                {k: transfer[k] for k in fields}, ensure_ascii=True, indent=2).splitlines())
        if len(body) > 60000:
            raise Blocked("publication exceeds issue comment limit")
        if not previous:
            transfer["publication"] = "reserved"

    if previous == "reserved":
        for page in range(1, 21):
            comments = call("GET", f"{API}?per_page=100&page={page}", token)
            match = next((comment for comment in comments
                          if comment.get("user", {}).get("login") == "github-actions[bot]"
                          and comment.get("body") == body), None)
            if match:
                break
            if len(comments) < 100:
                raise Blocked("publication uncertain; preserve reservation")
        else:
            raise Blocked("publication reconciliation exceeds page budget")
    else:
        try:
            match = call("POST", API, token, {"body": body})
        except HTTPError as error:
            if error.code in (401, 403, 404, 422, 429):
                with edit(store) as journal:
                    pending = find(journal, key)
                    if pending["publication"] == "reserved":
                        pending["publication"] = None
            raise Blocked("result persisted; issue publication failed") from None

    if not isinstance(match.get("id"), int) or match["id"] <= 0:
        raise Blocked("publication receipt invalid")
    url = f"https://github.com/{REPOSITORY}/issues/157#issuecomment-{match['id']}"
    with edit(store) as journal:
        find(journal, key)["publication"] = url
    return url


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("dispatch", "publish"))
    parser.add_argument("reference")
    args = parser.parse_args()
    try:
        policy, sha, actor, run = configuration()
        store = HandoffStore(os.environ["GH_TOKEN"])
        if args.mode == "dispatch":
            dispatch(store, policy, sha, actor, run, args.reference)
        else:
            if actor not in policy["publishers"] or not re.fullmatch(r"[0-9a-f]{64}", args.reference):
                raise Blocked("publisher or handoff identity rejected")
            with edit(store) as journal:
                transfer = find(journal, args.reference)
                if transfer["binding"]["request"]["revision"] != sha:
                    raise Blocked("publication revision mismatch")
            print(publish(store, args.reference, os.environ["GH_TOKEN"]))
    except Blocked as exc:
        raise SystemExit(str(exc)) from None
    except (KeyError, TypeError, ValueError, OSError, HTTPError, subprocess.SubprocessError):
        raise SystemExit("sandbox configuration, storage or endpoint unavailable; reconcile state") from None


if __name__ == "__main__":
    main()
