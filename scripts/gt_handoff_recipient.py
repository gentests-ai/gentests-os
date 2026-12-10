"""Serve one configured specialist over an authenticated Unix socket."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import socket
import stat
import struct
import subprocess
import tempfile

from scripts.gt_handoff_pilot import Blocked, digest, encode, transaction

PREVIOUS = {"receive": None, "decide": ("receive", "received"),
            "start": ("decide", "accepted"), "review": ("start", "started")}
STATUS = {"receive": {"received"}, "decide": {"accepted", "returned"},
          "start": {"started"}, "review": {"completed"}}


def initialize(db):
    with transaction(db) as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS receipts (
            id TEXT, phase TEXT, binding_sha TEXT NOT NULL, response TEXT,
            PRIMARY KEY (id, phase))""")


def respond(db, config, message, invoke):
    key, phase, operation, binding = (message[k] for k in ("id", "phase", "operation", "binding"))
    req = binding["request"]
    binding_sha = digest(binding)
    stage = digest([req[k] for k in ("repository", "issue", "mission", "task", "revision")])
    if (
        phase not in PREVIOUS or operation not in ("lookup", "submit")
        or key != digest([stage, req["sender"], req["recipient"]])
        or req["recipient"] != config["agent"]
        or config["binding_sha256"] != binding_sha
    ):
        raise Blocked("recipient binding rejected")
    envelope = {"id": key, "binding_sha256": binding_sha, "actor": config["agent"], "phase": phase}
    with transaction(db) as conn:
        row = conn.execute("SELECT binding_sha, response FROM receipts WHERE id=? AND phase=?",
                           (key, phase)).fetchone()
        if row:
            if row[0] != binding_sha:
                raise Blocked("receipt binding conflict")
            if row[1] is not None:
                return json.loads(row[1])
        if row or operation == "lookup":
            return dict(envelope, status="pending")
        if phase != "receive":
            previous, status = PREVIOUS[phase]
            prior = conn.execute(
                "SELECT response FROM receipts WHERE id=? AND phase=? AND binding_sha=?",
                (key, previous, binding_sha),
            ).fetchone()
            if not prior or not prior[0] or json.loads(prior[0])["status"] != status:
                raise Blocked("previous receipt unavailable")
        conn.execute("INSERT INTO receipts VALUES (?,?,?,NULL)", (key, phase, binding_sha))

    response = invoke(config["handlers"][phase], message)
    if not isinstance(response, dict) or response.get("status") not in STATUS[phase]:
        raise Blocked("specialist did not issue a decision")
    receipt = {**response, **envelope}
    encoded = encode(receipt)
    if len(encoded.encode()) >= 32768:
        raise Blocked("specialist response exceeds limit")
    with transaction(db) as conn:
        conn.execute("UPDATE receipts SET response=? WHERE id=? AND phase=?", (encoded, key, phase))
    return receipt


def invoke(command, message):
    if not isinstance(command, list) or not command or not Path(command[0]).is_absolute():
        raise Blocked("recipient handler must be a fixed absolute command")
    with tempfile.TemporaryFile() as output:
        subprocess.run(command, input=encode(message).encode(), stdout=output,
                       stderr=subprocess.DEVNULL, timeout=8, check=True, env={})
        output.seek(0)
        return json.loads(output.read(32769))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    args = parser.parse_args()
    with args.config.open("rb") as stream:
        info = os.fstat(stream.fileno())
        if info.st_uid != 0 or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise SystemExit("recipient configuration must be controlled by the sandbox authority")
        config = json.load(stream)
    if not re.fullmatch(r"[0-9a-f]{64}", config["binding_sha256"]):
        raise SystemExit("recipient requires a pinned binding")
    if os.geteuid() in (0, config["runner_uid"]):
        raise SystemExit("recipient requires an isolated service UID")
    initialize(config["db"])
    with closing(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)) as listener:
        os.umask(0o007)
        listener.bind(config["socket"])
        listener.listen(4)
        while True:
            channel, _ = listener.accept()
            with channel:
                try:
                    _, uid, _ = struct.unpack("3i", channel.getsockopt(
                        socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
                    if uid != config["runner_uid"]:
                        continue
                    channel.settimeout(2)
                    with channel.makefile("rb") as stream:
                        raw = stream.readline(32769)
                    if len(raw) > 32768 or not raw.endswith(b"\n"):
                        continue
                    reply = respond(config["db"], config, json.loads(raw), invoke)
                    channel.sendall(encode(reply).encode() + b"\n")
                except (Blocked, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
                    # The durable reservation is the recovery record. Details stay off the wire.
                    continue


if __name__ == "__main__":
    main()
