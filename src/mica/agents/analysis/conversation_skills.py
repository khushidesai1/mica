"""Playbooks for the conversation model, packaged with the application.

Worker skills under the repository's `skills/` plugin are loaded by the analysis worker's
agent runtime. These are for the control-plane conversation, which has no such loader: a
tool hands the playbook to the model when its topic first comes up in a turn.
"""

from __future__ import annotations

import re
from functools import cache
from pathlib import Path

ROOT = Path(__file__).parent / "skills"
FRONT = re.compile(r"\A---\n(.*?)\n---\n(.*)\Z", re.S)


@cache
def load(name: str) -> dict[str, str]:
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", name):
        raise ValueError("Unknown skill")
    matched = FRONT.match((ROOT / name / "SKILL.md").read_text(encoding="utf-8"))
    if not matched:
        raise ValueError("Skill needs name and description front matter")
    meta = dict(
        (key.strip(), value.strip())
        for key, _, value in (line.partition(":") for line in matched[1].splitlines())
        if key.strip()
    )
    if meta.get("name") != name or not meta.get("description"):
        raise ValueError("Skill needs name and description front matter")
    return {"name": name, "description": meta["description"], "body": matched[2].strip()}
