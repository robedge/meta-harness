"""Harness profiles, tier candidates, and the ai-api-unified router the route activity calls.

The router's tiers live in config/models.json under `router`, as the design's
principle 1 asks: code names no model and no harness profile. Each tier
candidate is a harness-profile-and-model pair,

    harness:<harness profile>/<engine>:<model>

which the ai-api-unified router reads as engine `harness` and returns as it
is (ai-api-unified 3.30.0, AiRouteClassifier). This module splits it, and
looks the harness profile up in config/harness_profiles.json.

The worker calls validate() at startup, so a candidate naming an unknown
harness profile or a malformed pair stops the worker instead of failing a
task (principle 4). The worker builds one AiRouteClassifier and every route
activity shares it.

With MH_CONFIG_SOURCE=db, as the cloud deployment sets it, the tiers and the
profiles are instead the active versions an operator edits in the console
(meta_harness.config), seeded from those files. Every route activity reads the
active version, so a saved edit applies to the next task routed, and a
running task keeps what it started with.

Environment: AI_MODELS_CONFIG (the models.json path), AI_MODELS_ENV (one of
its `environments`), HARNESS_PROFILES (default config/harness_profiles.json),
HARNESS_IMAGE (the image a harness profile with no image of its own runs),
MH_CONFIG_SOURCE (file, the default, or db).
"""

import json
from functools import cache, lru_cache
from pathlib import Path
from typing import Any

from ai_api_unified import AIFactory, AiRouteClassifier
from ai_api_unified.routing.router_config import load_router_config

from meta_harness.run_service.paths import REPO_ROOT
from meta_harness.run_service.shared import Candidate
from meta_harness import errors
from meta_harness import environment

PROFILES_PATH = Path(environment.HARNESS_PROFILES() or REPO_ROOT / "config" / "harness_profiles.json")
DEFAULT_IMAGE = environment.HARNESS_IMAGE()
HARNESS_ENGINE = "harness"
# Engines a harness pair may not name, each with the engine that replaces it. Every harness turn sends
# tools with a reasoning level, and OpenAI's Chat Completions (the `openai` engine) refuses that pair for
# its reasoning models; its Responses API (`openai-responses`) takes it, over the same models.
REPLACED_ENGINES = {"openai": "openai-responses"}


def replaced_engine_reason(label: str, engine: str) -> str | None:
    """Why a harness pair naming this engine cannot run, or None when it can."""
    if engine not in REPLACED_ENGINES:
        return None
    return (
        f"{label} names engine {engine}, which sends a harness's tool calls with a reasoning level through "
        f"Chat Completions, and OpenAI refuses them there: name {REPLACED_ENGINES[engine]}"
    )


def replace_engine(pair: str) -> str:
    """A harness pair with a replaced engine swapped for its replacement; any other pair as it is."""
    head, slash, inner = pair.partition("/")
    engine, colon, model = inner.partition(":")
    if not (slash and colon) or engine not in REPLACED_ENGINES:
        return pair
    return f"{head}/{REPLACED_ENGINES[engine]}:{model}"


class CandidateError(errors.SettingError, ValueError):
    """A tier candidate or pin that names no harness profile, or is not a harness pair."""


def _from_database() -> bool:
    from meta_harness.config import store

    return store.from_database()


def profiles() -> dict[str, dict[str, Any]]:
    """The harness profiles: the active configuration version, or config/harness_profiles.json."""
    if _from_database():
        from meta_harness.config import store

        return dict(store.active_document("profiles")[1]["profiles"])
    return _file_profiles()


@cache
def _file_profiles() -> dict[str, dict[str, Any]]:
    from meta_harness.local_clis import defaults

    loaded = json.loads(PROFILES_PATH.read_text(encoding="utf-8"))
    return dict(defaults.with_profiles(loaded)["profiles"])


def candidate(engine: str, model: str) -> Candidate:
    """A router candidate (engine `harness`, model `<profile>/<engine>:<model>`) as a Candidate.

    Raises:
        CandidateError: The engine is not `harness`, the pair is malformed, or
            the harness profile is unknown.
    """
    label = f"{engine}:{model}"
    if engine != HARNESS_ENGINE:
        raise CandidateError(f"{label} is not a harness candidate: write harness:<profile>/<engine>:<model>")
    profile_name, slash, inner = model.partition("/")
    inner_engine, colon, inner_model = inner.partition(":")
    if not (slash and colon and profile_name and inner_engine and inner_model):
        raise CandidateError(f"{label} is malformed: write harness:<profile>/<engine>:<model>")
    known = profiles()
    if profile_name not in known:
        raise CandidateError(f"{label} names harness profile {profile_name}, which is not among the harness profiles")
    profile = {"name": profile_name, **known[profile_name]}
    profile["image"] = profile.get("image") or DEFAULT_IMAGE
    return Candidate(label=label, profile_name=profile_name, engine=inner_engine, model=inner_model, profile=profile)


# A harness profile's `runner` when its runs are on a coding tool installed on this machine, with no sandbox
# (run_service/local_run.py). A profile that names none runs pi in a per-run sandbox.
LOCAL_RUNNER = "local"


def runner_error(pair: Candidate) -> str | None:
    """Why a pair's profile and engine cannot run together, or None when they can: an installed tool's engine
    goes with a local profile, and the HTTP Gateway's with a sandbox profile."""
    from meta_harness.local_clis import tools

    local_profile = pair.profile.get("runner") == LOCAL_RUNNER
    if tools.is_local(pair.engine) and not local_profile:
        return (
            f"{pair.label} names {pair.engine}, a coding tool installed on this machine, with the sandbox profile "
            f"{pair.profile_name}: pair it with a profile whose runner is {LOCAL_RUNNER}"
        )
    if local_profile and not tools.is_local(pair.engine):
        return (
            f"{pair.label} names the local profile {pair.profile_name} with {pair.engine}, which is not a coding "
            "tool installed on this machine: pair it with a sandbox profile"
        )
    if tools.is_local(pair.engine):
        try:
            tools.of_engine(pair.engine)
        except tools.NoSuchTool as err:
            return f"{pair.label}: {err}"
    return None


OUTPUT_LIMITS_PATH = REPO_ROOT / "config" / "output_limits.json"


def _output_limits() -> dict[str, Any]:
    """config/output_limits.json: a default and a limit per model. It is a file of its own because the
    models.json schema in the gateway library refuses fields it does not know."""
    return dict(json.loads(OUTPUT_LIMITS_PATH.read_text(encoding="utf-8")))


def _limit_errors(limits: dict[str, Any]) -> list[str]:
    """What is wrong with the output limits, naming each setting."""

    def bad(value: Any) -> bool:
        return isinstance(value, bool) or not isinstance(value, int) or value <= 0

    held = limits.get("models")
    models = held if isinstance(held, dict) else {}
    found = [] if isinstance(held, dict) or held is None else ["output_limits.models must be an object"]
    if bad(limits.get("default")):
        found.append("output_limits.default must be a positive integer")
    found.extend(f"output_limits.models.{name} must be a positive integer" for name, v in models.items() if bad(v))
    return found


def output_limit(model: str) -> int:
    """The most output tokens a run may use on this model: its entry in models.json, else the default.

    Raises:
        CandidateError: The limit is missing or not a positive integer.
    """
    limits = _output_limits()
    problems = _limit_errors(limits)
    if problems:
        raise CandidateError("; ".join(problems))
    return int((limits.get("models") or {}).get(model, limits["default"]))


def pinned(pin: str) -> Candidate:
    """A pin, harness:<profile>/<engine>:<model>, as a Candidate."""
    engine, _, model = pin.partition(":")
    return candidate(engine.strip(), model.strip())


def pinned_all(pin: str) -> list[Candidate]:
    """A pin of one pair or several, separated by commas, as Candidates in the order tried."""
    return [pinned(part) for part in pin.split(",") if part.strip()]


def router(models: dict[str, list[str]] | None = None) -> AiRouteClassifier:
    """The classify-only ai-api-unified router: over the active tiers version, or models.json's `router`.
    models: a user's own candidates for a tier, by tier name, in place of the sysadmin's (overrides.py). They
    apply where the tiers are read from the database, which is every deployment with users."""
    if _from_database():
        from meta_harness import overrides
        from meta_harness.config import store

        # The router is the models document's (config/ai_models.py), which every job's models are read from.
        version, held = store.active_document("ai_models")
        document = held.get("router") or {}
        if models:
            document = overrides.tiers(document, {"models": models})
        return _versioned_router(version, json.dumps(document, sort_keys=True))
    return _file_router()


def _router_document() -> dict[str, Any]:
    """The router's section of the models document: the active version's, or models.json's as written."""
    if _from_database():
        from meta_harness.config import store

        return dict(store.active_document("ai_models")[1].get("router") or {})
    from meta_harness.config.kinds import seed_tiers

    return dict(seed_tiers())


def default_tier() -> str:
    """The router's default tier: the one for ordinary work, and for a task no classifier can place. "" when
    the router names none."""
    return str(_router_document().get("default_tier") or "")


def tier_names() -> list[str]:
    """The router's tiers by name, lowest first, as a route names them (RouteResult.tiers): what tells whether one
    tier is above another before a route is asked. A user's own models change a tier's candidates, never its name
    or its place."""
    tiers = _router_document().get("tiers") or []
    return [str(tier["name"]) for tier in tiers if isinstance(tier, dict) and tier.get("name")]


# The provider whose key a candidate's engine needs, by how the engine's name starts.
ENGINE_PROVIDERS = (
    ("claude", "anthropic"),
    ("anthropic", "anthropic"),
    ("openai", "openai"),
    # The engine is named google-gemini: tested as "gemini" alone, a Google model passed as needing no key.
    ("google", "google"),
    ("gemini", "google"),
    # Jev, the router's classifier, runs on a TypeSafe key.
    ("jev", "typesafe"),
)


def provider_of(engine: str) -> str | None:
    """The provider whose key an engine needs; None for one that needs no user's key."""
    return next((provider for start, provider in ENGINE_PROVIDERS if engine.lower().startswith(start)), None)


def with_a_key(candidates: list[Candidate], providers: list[str] | None, tier: str) -> list[Candidate]:
    """The candidates a run can use with the keys its goal's owner has: those of a provider they have a key
    for. providers None: the deployment's keys pay, and every candidate stays.

    Raises:
        ValueError: None is left, with what to do.
    """
    if providers is None:
        return candidates
    kept = [c for c in candidates if provider_of(c.engine) is None or provider_of(c.engine) in providers]
    if not kept:
        needed = sorted({p for c in candidates if (p := provider_of(c.engine))})
        raise ValueError(
            f"no model for a {tier} task can run with the goal's owner's keys: its models need a key for "
            f"{' or '.join(needed)}. Add one in Settings, under Model keys, or pick other coding models for {tier} "
            "tasks under Planner, spend limits and models"
        )
    return kept


@cache
def _file_router() -> AiRouteClassifier:
    return AIFactory.get_route_classifier()


@lru_cache(maxsize=64)
def _versioned_router(version: int, document: str) -> AiRouteClassifier:
    """One router per tiers version, built once and shared by every route activity that sees that version."""
    return AIFactory.get_route_classifier(router=load_router_config(document))


THINKING_LEVELS = {"off", "minimal", "low", "medium", "high", "max"}


# The services a harness profile may ask for beside its run's sandbox (sandbox.py starts them).
SANDBOX_SERVICES = ("postgres",)


def skills() -> dict[str, dict[str, Any]]:
    """The skills a harness profile may name: the active configuration version, or config/skills/."""
    from meta_harness.config import store

    return dict(store.current_document("skills").get("skills") or {})


def profile_errors(name: str, profile: dict[str, Any]) -> list[str]:
    """What is wrong with one harness profile, as the harness server would refuse it at its first run."""
    errors = []
    tools = profile.get("tools")
    if not (isinstance(tools, list) and tools and all(isinstance(t, str) for t in tools)):
        errors.append(f"{name}: tools must be a non-empty list of tool names")
    for key in ("max_turns", "max_minutes"):
        value = profile.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            errors.append(f"{name}: {key} must be a positive number")
    allow = profile.get("bash_allow")
    if allow is not None and not (isinstance(allow, list) and allow and all(isinstance(p, str) and p for p in allow)):
        errors.append(f"{name}: bash_allow must be a non-empty list of program names, or left out")
    resources = profile.get("resources")
    if resources is not None:
        for key in ("cpu", "memory_gb"):
            value = resources.get(key) if isinstance(resources, dict) else None
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                errors.append(f"{name}: resources.{key} must be a positive number")
    if profile.get("runner") not in (None, LOCAL_RUNNER):
        errors.append(f"{name}: runner must be {LOCAL_RUNNER}, or left out for a per-run sandbox")
    services = profile.get("services")
    if services is not None and not (isinstance(services, list) and all(s in SANDBOX_SERVICES for s in services)):
        errors.append(f"{name}: services must be a list of {', '.join(SANDBOX_SERVICES)}, or left out")
    return errors


def validate() -> list[str]:
    """Checks every harness profile and tier candidate, and returns one line per tier for the worker's log.

    Raises:
        CandidateError: A harness profile is malformed, or a tier candidate is not a valid harness pair.
        ValueError: models.json has no router, or it names no default_tier.
            An output limit is missing or not a positive integer (CandidateError).
    """
    errors = [error for name, profile in profiles().items() for error in profile_errors(name, profile)]
    if errors:
        raise CandidateError(f"{PROFILES_PATH.name}: " + "; ".join(errors))
    limit_errors = _limit_errors(_output_limits())
    if limit_errors:
        raise CandidateError("output_limits.json: " + "; ".join(limit_errors))
    lines = []
    config = router().config
    for tier in config.tiers:
        pairs = [candidate(c.engine, c.model) for c in tier.candidates]
        wrong = [error for pair in pairs if (error := runner_error(pair))]
        if wrong:
            raise CandidateError(f"tier {tier.name}: " + "; ".join(wrong))
        names = [pair.label for pair in pairs]
        thinking = getattr(tier, "thinking", None)
        level = getattr(thinking, "value", thinking)
        if level is not None and level not in THINKING_LEVELS:
            raise CandidateError(f"tier {tier.name}: thinking {level} is not one the HTTP Gateway accepts")
        lines.append(f"tier {tier.name}: {', '.join(names)}" + (f", thinking {level}" if level else ""))
    classifier = router().classifier
    lines.append(
        f"classifier: {classifier.model_name if classifier else 'none, so every task takes tier ' + str(config.default_tier)}"
    )
    fallbacks = getattr(config.classifier, "fallbacks", None) or [] if config.classifier else []
    if fallbacks:
        lines.append(
            "classifier fallbacks, in order: " + ", ".join(f"{f.engine}:{f.model or 'its default'}" for f in fallbacks)
        )
    lines.extend(review_policy_lines())
    return lines


TASK_POLICY_PATH = REPO_ROOT / "config" / "task_policy.json"


def task_policy() -> dict[str, Any]:
    """The task policy: the active configuration version, or config/task_policy.json."""
    from meta_harness.config import store

    return store.current_document("task_policy")


def review_policy_lines() -> list[str]:
    """Checks the task policy's review rules, and says which reviewer pairs can run.

    A malformed policy stops the worker. A reviewer pair whose harness profile
    is not in the active profiles is only reported: the review loop skips it,
    and with no reviewer left, a pull request waits for an operator.

    Raises:
        CandidateError: The review rules are malformed.
    """
    from meta_harness.config.kinds import ConfigError, check_task_policy

    try:
        policy = task_policy()
    except (OSError, ValueError, KeyError, TypeError, ConfigError) as err:
        raise CandidateError(f"task_policy: no review rules ({err})") from err
    problems = check_task_policy(policy, stored=True)
    if problems:
        raise CandidateError(f"task_policy: {'; '.join(problems)}")
    reviewers, max_rounds = policy["review"]["reviewers"], policy["review"]["max_rounds"]
    lines = [f"tasks: up to {policy['max_parallel']} at once", f"review: up to {max_rounds} fix rounds"]
    for pair in reviewers:
        try:
            lines.append(f"reviewer {pinned(pair).label}")
        except CandidateError as err:
            lines.append(f"reviewer {pair} cannot run, so the review loop skips it: {err}")
    return lines
