"""Notifiers. `dryrun` writes the message to an outbox file. `signal` sends through signal-cli.

Only the owner's configured recipient is ever used. The bot never replies to incoming messages.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import time


def send_many(notifier, messages, meta=None, pause=1.0):
    """Send messages in order; a short pause keeps Signal's ordering stable. Returns one result."""
    res = {"messages": 0}
    for k, m in enumerate(messages):
        if k and pause:
            time.sleep(pause)
        r = notifier.send(m, {**(meta or {}), "part": k + 1, "of": len(messages)})
        res.update({kk: vv for kk, vv in r.items() if kk != "path"})
        res["messages"] += 1
    return res


class DryRunNotifier:
    name = "dryrun"

    def __init__(self, outbox_dir):
        self.outbox = outbox_dir

    def send(self, message, meta=None):
        os.makedirs(self.outbox, exist_ok=True)
        stamp = dt.datetime.now().strftime("%Y%m%dT%H%M%S%f")
        path = os.path.join(self.outbox, f"{stamp}.json")
        with open(path, "w") as f:
            json.dump({"to": "dry-run", "text": message, "meta": meta or {}}, f, ensure_ascii=False)
        return {"sent": False, "path": path}


class SignalNotifier:
    name = "signal"

    def __init__(self, sender, recipient, binary="signal-cli", timeout=60):
        if not sender or not recipient:
            raise ValueError("signal notifier needs sender and recipient in config")
        self.sender, self.recipient, self.binary, self.timeout = sender, recipient, binary, timeout

    def _binary_path(self):
        found = shutil.which(self.binary) or shutil.which(self.binary, path=os.path.expanduser("~/.local/bin"))
        if not found:
            raise RuntimeError(f"{self.binary} not found on PATH or in ~/.local/bin")
        return found

    def receive(self, timeout=10):
        """Fetch pending messages so Signal keeps the account active. Content is discarded, never logged."""
        out = subprocess.run([self._binary_path(), "-a", self.sender, "receive", "--timeout", str(timeout)],
                             capture_output=True, text=True, timeout=timeout + 60)
        if out.returncode != 0:
            raise RuntimeError(f"signal-cli receive failed (exit {out.returncode})")
        return {"received_lines": len(out.stdout.splitlines())}

    def send(self, message, meta=None):
        # Message goes through stdin, so it never shows up in the process list.
        out = subprocess.run([self._binary_path(), "-a", self.sender, "send", "--message-from-stdin", self.recipient],
                             input=message, capture_output=True, text=True, timeout=self.timeout)
        if out.returncode != 0:
            raise RuntimeError(f"signal-cli failed: {out.stderr[:200]}")
        return {"sent": True}


def make_notifier(cfg, outbox_dir):
    kind = (cfg or {}).get("adapter", "dryrun")
    if kind == "dryrun":
        return DryRunNotifier(outbox_dir)
    if kind == "signal":
        return SignalNotifier(cfg.get("sender"), cfg.get("recipient"), cfg.get("binary", "signal-cli"))
    raise ValueError(f"unknown notify adapter: {kind}")
