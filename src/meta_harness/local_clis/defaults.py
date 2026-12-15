"""What a deployment that uses the installed tools starts with: its harness profiles and its models.

Both are config files (config/local_profiles.json, config/local_models.json), so code names no model and no
profile. They are a starting point only: the profiles join the deployment's own, and the models document is
the first version of the `ai_models` kind, which the person then edits on the AI models page like any other.
Every tool is named in every job, whichever are installed: a run or a call moves past a tool that is not
ready, as it moves past a model the payer has no key for.
"""

import json
from typing import Any

from meta_harness.local_clis import tools
from meta_harness.run_service.paths import REPO_ROOT

PROFILES_PATH = REPO_ROOT / "config" / "local_profiles.json"
MODELS_PATH = REPO_ROOT / "config" / "local_models.json"


def profiles() -> dict[str, dict[str, Any]]:
    """The profiles for runs on an installed tool; none when this deployment does not use the tools."""
    if not tools.enabled():
        return {}
    return dict(json.loads(PROFILES_PATH.read_text(encoding="utf-8"))["profiles"])


def with_profiles(document: dict[str, Any]) -> dict[str, Any]:
    """A profiles document with the local profiles added. One the document already names stays as it is."""
    return {**document, "profiles": {**profiles(), **(document.get("profiles") or {})}}


def models(derived: dict[str, Any]) -> dict[str, Any]:
    """The first models document of a deployment that uses the installed tools: the derived one (tier names,
    descriptions and thinking levels kept) with every model taken from config/local_models.json. A tier or a
    job the file leaves out keeps what it had."""
    held = json.loads(MODELS_PATH.read_text(encoding="utf-8"))
    router = dict(derived.get("router") or {})
    router["classifier"] = held["classifier"]
    router["tiers"] = [
        {**tier, "models": list(held["tiers"].get(tier.get("name"), tier.get("models") or []))}
        for tier in router.get("tiers") or []
    ]
    jobs = {key: dict(job) for key, job in (derived.get("jobs") or {}).items()}
    for key, job in held["jobs"].items():
        jobs[key] = {**jobs.get(key, {}), **job}
    return {**derived, "router": router, "jobs": jobs}
