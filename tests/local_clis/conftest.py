"""Stand-ins for the installed tools: each test gets a folder of fake programs and nothing else on the PATH
the tools are looked for on."""

import json
import os
import sys
from collections.abc import Callable
from functools import cache
from pathlib import Path

import pytest

from meta_harness.local_clis import detect, models

FAKE = Path(__file__).with_name("fake_tool.py")


class Fakes:
    """The fake programs of one test: which are installed, and what a session of theirs prints."""

    def __init__(self, folder: Path, setenv: Callable[[str, str], None]) -> None:
        self.folder, self.setenv = folder, setenv
        self.bin = folder / "bin"
        self.bin.mkdir()
        self.args = folder / "args.json"
        setenv("FAKE_ARGS", str(self.args))

    def install(self, *names: str) -> None:
        for name in names:
            path = self.bin / name
            path.write_text(f'#!/bin/sh\nFAKE_NAME={name} exec {sys.executable} {FAKE} "$@"\n')
            path.chmod(0o755)
        detect.forget()

    def prints(self, lines: list[dict]) -> None:
        path = self.folder / "lines.jsonl"
        path.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
        self.setenv("FAKE_LINES", str(path))

    def sent(self) -> dict:
        return json.loads(self.args.read_text())


@pytest.fixture
def fakes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fakes:
    made = Fakes(tmp_path, monkeypatch.setenv)
    monkeypatch.setenv("MH_LOCAL_TOOLS", "on")
    monkeypatch.setattr(detect, "search_path", cache(lambda: f"{made.bin}{os.pathsep}/usr/bin{os.pathsep}/bin"))
    detect.forget()
    models._kept.clear()
    yield made
    detect.forget()
    models._kept.clear()
