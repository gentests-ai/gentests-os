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
    Blocked, FINAL_RESULTS, Specialist, advance, append_event, authorized, edit, encode, find, reserve,
)

CONFIG_DIR = Path("/etc/gt-handoff-157")
REPOSITORY = "gentests-ai/gentests-os"
QA_LABEL = "gt47-agent:AGT-QA"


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


def label_authority(event, policy, actor):
    route = policy["label_route"]
    issue = event.get("issue", {})
    sender = event.get("sender", {})
    if not (
        event.get("action") == "labeled"
        and event.get("repository", {}).get("full_name") == REPOSITORY
        and issue.get("number") == 157 and issue.get("state") == "open"
        and "pull_request" not in issue
        and event.get("label", {}).get("name") == QA_LABEL
        and type(sender.get("id")) is int and str(sender["id"]) == actor
    ):
        raise Blocked("evento de label rejeitado antes do despacho")
    authority = route["authority"]
    request = policy["decisions"][authority]["request"]
    if (request["sender"], request["recipient"]) != ("AGT-ENG", "AGT-QA"):
        raise Blocked("rota de label divergente")
    return authority, request["revision"]


def hosted_policy():
    raw = os.environ.get("GT_HANDOFF_INBOX_POLICY", "")
    if not raw or len(raw.encode()) > 48000:
        raise Blocked("política autorizada da caixa de entrada ausente ou inválida")
    return json.loads(raw)


def configuration(load_policy=read_policy):
    policy = load_policy()
    ref = os.environ["GT_REF"]
    sha = os.environ["GT_SHA"]
    actor = os.environ["GT_ACTOR_ID"]
    run_id = os.environ["GT_RUN_ID"]
    if not (
        os.environ["GT_REPOSITORY"] == REPOSITORY and policy["repository"] == REPOSITORY
        and policy["ref"] == ref
        and policy["workflow_ref"] == os.environ["GT_WORKFLOW_REF"]
        and os.environ["GT_TRIGGERING_ACTOR"] == os.environ["GT_ACTOR"]
        and re.fullmatch(r"[0-9a-f]{40}", sha) and re.fullmatch(r"[0-9]+", run_id)
        and subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip() == sha
    ):
        raise Blocked("workflow identity or revision rejected")
    event_name = os.environ["GT_EVENT"]
    authority = None
    label_event = None
    run = f"https://github.com/{REPOSITORY}/actions/runs/{run_id}"
    if event_name == "issues":
        if policy["label_route"]["controller_sha"] != sha:
            raise Blocked("revisão do workflow de label divergente")
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        authority, sha = label_authority(event, policy, actor)
        label_event = {"label": QA_LABEL, "login": os.environ["GT_ACTOR"],
                       "account_id": actor, "issue": 157, "revision": sha, "run": run}
    elif event_name != "workflow_dispatch":
        raise Blocked("evento do workflow não autorizado")
    return policy, sha, actor, run, authority, label_event


def dispatch(store, policy, sha, actor, run, authority, *, inbox_token=None,
             expected_inbox=None, load_policy=read_policy, label_event=None):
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
    key = reserve(store, binding, profile, run, label_event=label_event)
    if expected_inbox is not None:
        with edit(store) as journal:
            inbox = find(journal, key).get("inbox_publication")
            if key != expected_inbox or not re.fullmatch(
                rf"https://github.com/{REPOSITORY}/issues/158#issuecomment-[1-9][0-9]*", inbox or ""
            ):
                raise Blocked("entrega da #158 ausente ou divergente no journal")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"handoff_id={key}\n")
    def recheck():
        updated = load_policy()
        if (updated["ref"], updated["workflow_ref"], updated["repository"]) != (
            policy["ref"], policy["workflow_ref"], policy["repository"]
        ) or updated["agents"][request["sender"]] != policy["agents"][request["sender"]]:
            raise Blocked("sandbox policy binding changed")
        if (inbox_token is not None or expected_inbox is not None) and (
            updated.get("label_route") != policy["label_route"]
        ):
            raise Blocked("configuração da rota de label alterada")
        if authorized(updated, request, actor, time.time()) != profile:
            raise Blocked("recipient configuration changed")

    if inbox_token is not None:
        recheck()
        print(publish(store, key, inbox_token, destination=158))
        return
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


def publish(store, key, token, call=None, *, destination=157):
    """Recover an ambiguous comment creation by searching for the exact bot record."""
    if call is None:
        call = github_call
    if destination not in (157, 158):
        raise Blocked("issue de destino inválida")
    inbox = destination == 158
    field = "inbox_publication" if inbox else "publication"
    api = f"https://api.github.com/repos/{REPOSITORY}/issues/{destination}/comments"
    with edit(store) as journal:
        transfer = find(journal, key)
        if not inbox and transfer["state"] not in FINAL_RESULTS:
            raise Blocked("terminal result pending")
        previous = transfer.get(field)
        if previous and previous != "reserved":
            return previous
        if inbox:
            request = transfer["binding"]["request"]
            if (request["repository"], request["issue"], request["sender"], request["recipient"]) != (
                REPOSITORY, 157, "AGT-ENG", "AGT-QA"
            ):
                raise Blocked("destinatário da caixa de entrada divergente")
            preparation = next(event for event in transfer["events"] if event["state"] == "prepared")
            payload = {"id": key, "binding": transfer["binding"], "run": preparation["evidence"]}
            heading = "Entrega de Engenharia para AGT-QA · origem #157"
        else:
            fields = ("id", "state", "owner", "binding", "events", "outcome")
            payload = {k: transfer[k] for k in fields}
            if transfer.get("inbox_publication"):
                payload["inbox_publication"] = transfer["inbox_publication"]
            heading = "Registro do handoff"
        marker = f"<!-- gt-handoff-{destination}:{key} -->"
        body = marker + f"\n### {heading}\n\n" + "\n".join(
            "    " + line for line in json.dumps(payload, ensure_ascii=True, indent=2).splitlines())
        if len(body) > 60000:
            raise Blocked("publication exceeds issue comment limit")
        if not previous:
            transfer[field] = "reserved"

    if previous == "reserved":
        for page in range(1, 21):
            comments = call("GET", f"{api}?per_page=100&page={page}", token)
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
            match = call("POST", api, token, {"body": body})
        except HTTPError as error:
            if error.code in (401, 403, 404, 422, 429):
                with edit(store) as journal:
                    pending = find(journal, key)
                    if pending[field] == "reserved":
                        pending[field] = None
            raise Blocked(f"publicação na #{destination} falhou com HTTP {error.code}; reconciliar journal") from None

    if not isinstance(match.get("id"), int) or match["id"] <= 0:
        raise Blocked("publication receipt invalid")
    if inbox and previous != "reserved":
        persisted = call("GET", f"{api.rsplit('/', 2)[0]}/comments/{match['id']}", token)
        if (persisted.get("id") != match["id"] or persisted.get("body") != body
                or persisted.get("user", {}).get("login") != "github-actions[bot]"):
            raise Blocked("entrega na #158 sem confirmação do GitHub; reconciliar journal")
        match = persisted
    url = f"https://github.com/{REPOSITORY}/issues/{destination}#issuecomment-{match['id']}"
    with edit(store) as journal:
        current = find(journal, key)
        if current.get(field) != url:
            if current.get(field) != "reserved":
                raise Blocked("reserva de publicação divergente; reconciliar journal")
            if inbox:
                publisher = match["user"]
                append_event(current, "inbox_published", publisher["login"], {
                    "url": url, "account_id": publisher.get("id"),
                    "revision": current["binding"]["request"]["revision"],
                })
            current[field] = url
    return url


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("inbox", "dispatch", "publish"))
    parser.add_argument("reference")
    args = parser.parse_args()
    try:
        load_policy = hosted_policy if args.mode == "inbox" else read_policy
        policy, sha, actor, run, label_decision, label_event = configuration(load_policy)
        store = HandoffStore(os.environ["GH_TOKEN"])
        if args.mode == "inbox":
            if not label_decision:
                raise Blocked("caixa de entrada requer evento de label autorizado")
            dispatch(store, policy, sha, actor, run, label_decision,
                     inbox_token=os.environ["GH_TOKEN"], load_policy=load_policy, label_event=label_event)
        elif args.mode == "dispatch":
            dispatch(store, policy, sha, actor, run, label_decision or args.reference,
                     expected_inbox=args.reference if label_decision else None, load_policy=load_policy)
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
