"""The coding tools a person has installed and signed in to on this machine: Claude Code, Codex and Cursor.

In local mode (docs/technical-design.md, "Local mode") these tools do the work a sandbox and the HTTP Gateway do
in the cloud. A run's agent is one of them, started in the run's workspace (`run_service/local_run.py`), and
`ai.ask` sends a small call to one (`ask.py`). Each is signed in as the person at the machine, so Muxxy holds no
provider key for them.

- `tools.py`: what `config/local_tools.json` says of each tool, and whether this deployment may use them.
- `detect.py`: whether each tool is installed, new enough and signed in. No check calls a model.
- `models.py`: the models each signed-in tool offers.
- `session.py`: one agent session in a folder, as the run events Muxxy records.
- `own_tools.py`: Muxxy's own tools (a review's verdict, a plan's drafts), read from what the agent writes.
- `ask.py`: one structured answer, for `ai.ask`.
"""
