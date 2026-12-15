#!/usr/bin/env python3
"""A stand-in for Claude Code, Codex and Cursor in tests: it calls no model.

It reads which tool it plays and what to do from the environment: FAKE_NAME (claude, codex, cursor-agent),
FAKE_VERSION, FAKE_SIGNED_IN (yes or no), FAKE_LINES (a file whose lines a session prints),
FAKE_ARGS (a file the session's arguments and input are written to), FAKE_WRITES (a file a session creates in
its folder) and FAKE_HANGS (set: the session never ends by itself).
"""

import json
import os
import sys
import time
from pathlib import Path


def main() -> int:
    name, args = os.environ.get("FAKE_NAME", ""), sys.argv[1:]
    signed_in = os.environ.get("FAKE_SIGNED_IN", "yes") == "yes"
    if args == ["--version"]:
        print(os.environ.get("FAKE_VERSION", "2099.1.1"))
        return 0
    if args[:2] == ["auth", "status"]:
        print(json.dumps({"loggedIn": signed_in}))
        return 0
    if args[:2] == ["login", "status"]:
        return 0 if signed_in else 1
    if args[:1] == ["status"]:
        print(json.dumps({"isAuthenticated": signed_in}))
        return 0
    if args == ["models"]:
        print("Available models\nfast - Fast\nsmart - Smart (current, default)")
        return 0
    if args[:1] == ["app-server"]:
        for line in sys.stdin:
            asked = json.loads(line)
            if asked.get("method") == "initialize":
                print(json.dumps({"id": asked["id"], "result": {}}), flush=True)
            elif asked.get("method") == "model/list":
                data = [{"model": "big", "displayName": "Big", "isDefault": True}, {"model": "small"}]
                print(json.dumps({"id": asked["id"], "result": {"data": data, "nextCursor": None}}), flush=True)
        return 0
    # A session.
    sent = "" if sys.stdin.isatty() or name == "cursor-agent" else sys.stdin.read()
    if os.environ.get("FAKE_ARGS"):
        Path(os.environ["FAKE_ARGS"]).write_text(json.dumps({"args": args, "stdin": sent, "cwd": os.getcwd()}))
    if os.environ.get("FAKE_WRITES"):
        Path(os.environ["FAKE_WRITES"]).write_text("written by the fake tool\n")
    if os.environ.get("FAKE_LINES"):
        for line in Path(os.environ["FAKE_LINES"]).read_text().splitlines():
            print(line, flush=True)
    if os.environ.get("FAKE_HANGS"):
        time.sleep(600)
    return int(os.environ.get("FAKE_EXIT", "0"))


if __name__ == "__main__":
    sys.exit(main())
