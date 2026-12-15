"""The models a tier candidate can name, from ai-api-unified's model registry, for the tier form editor.

The registry catalogs models by provider. A harness candidate names an
engine, so each provider maps to the engine a harness reaches it through:
OpenAI's through `openai-responses`, since every harness turn sends tools
with a reasoning level (meta_harness.run_service.routing.REPLACED_ENGINES).
Only completions models with token prices are offered: the gateway refuses
a run grant on a model it cannot price.

Three catalogs come from the one registry, each what a kind of job picks from (`CATALOGS`): the completions
models, the embedding models, and the models that take and give speech.
"""

from collections.abc import Callable
from functools import cache
from typing import Any

from ai_api_unified.pricing.pricing_registry import DICT_MODEL_INFO

# The engine a harness candidate uses for each registry provider.
ENGINE_FOR_PROVIDER = {"anthropic": "claude", "openai": "openai-responses", "google": "google-gemini"}


# The HTTP Gateway's embeddings engine for each registry provider that has one.
EMBEDDING_ENGINE_FOR_PROVIDER = {"openai": "openai", "google": "google-gemini", "voyage": "voyage"}


def _row(engine: str, model: str, info: Any) -> dict[str, Any]:
    """One priced model as a catalog lists it: `<engine>:<model>`, its lifecycle status and its token prices."""
    rates = info.pricing.token_rates
    row = {
        "name": f"{engine}:{model}",
        "engine": engine,
        "model": model,
        "status": info.status.value,
        "input_per_1m": str(rates.input_per_1m),
    }
    if rates.output_per_1m is not None:
        row["output_per_1m"] = str(rates.output_per_1m)
    return row


def _by_name(found: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(found, key=lambda m: (m["engine"], m["model"]))


@cache
def _speech() -> dict[tuple[str, str], str]:
    """The HTTP Gateway's speech-to-speech engine for each model that takes and gives speech, by the registry's
    provider and model. The list is the library's own: the registry prices such a model by the token, as it
    prices a completions model, so its prices cannot tell the two apart. Only providers a user can hold a key
    for are here (user_keys.PROVIDERS), since a conversation runs on the person's own key."""
    from ai_api_unified.speech_to_speech.ai_openai_speech_to_speech import AIOpenAIRealtimeSpeechToSpeech as OpenAI

    return {("openai", model): OpenAI.PROVIDER_ENGINE_TOKEN for model in OpenAI.SUPPORTED_SPEECH_TO_SPEECH_MODELS}


def speech_catalog() -> list[dict[str, Any]]:
    """Every priced model that takes and gives speech, as `<engine>:<model>` with its lifecycle status, by
    engine then name: what the Talk with Muxxy job is picked from."""
    return _by_name(
        [
            _row(engine, model, DICT_MODEL_INFO[(provider, model)])
            for (provider, model), engine in _speech().items()
            if (info := DICT_MODEL_INFO.get((provider, model))) is not None
            and info.pricing is not None
            and info.pricing.token_rates is not None
        ]
    )


def embedding_catalog() -> list[dict[str, Any]]:
    """Every priced embedding model, as `<engine>:<model>` with its lifecycle status, by engine then name: what
    the similar-goals setting is picked from."""
    found = []
    for (provider, model), info in DICT_MODEL_INFO.items():
        engine = EMBEDDING_ENGINE_FOR_PROVIDER.get(provider)
        rates = info.pricing.token_rates if info.pricing is not None else None
        # An embedding model has an input price and no output price; an image model is priced another way.
        embeds = "embed" in model.lower() or provider == "voyage"
        if not engine or rates is None or rates.output_per_1m is not None or not embeds or "/" in model:
            continue
        found.append(_row(engine, model, info))
    return _by_name(found)


def catalog() -> list[dict[str, Any]]:
    """Every priced completions model, as `<engine>:<model>` with its lifecycle status, by engine then name."""
    found = []
    for (provider, model), info in DICT_MODEL_INFO.items():
        engine = ENGINE_FOR_PROVIDER.get(provider)
        rates = info.pricing.token_rates if info.pricing is not None else None
        # No output price: an embedding or image model. A "decisions/" model is a classifier. A model that
        # takes and gives speech answers no completions call, so no run can use it.
        if not engine or rates is None or rates.output_per_1m is None or "/" in model or (provider, model) in _speech():
            continue
        found.append(_row(engine, model, info))
    return _by_name(found)


def local_catalog() -> list[dict[str, Any]]:
    """The models of the coding tools installed and signed in on this machine (local_clis/), as `<engine>:<model>`,
    when this deployment uses them: none otherwise. A tool is paid for by the person's own plan, so its models
    have no token price. Read each time, since a tool can be signed out while the service runs."""
    from meta_harness.local_clis import models as tool_models
    from meta_harness.local_clis import tools

    if not tools.enabled():
        return []
    rows = []
    for tool in tool_models.listed():
        # A tool that is not ready lists none, and keeps the config file's: a saved pair that names it stays one
        # the page knows, and the run or the call says what the tool needs.
        offered = tool["models"] or [
            {**m, "pair": f"{tool['engine']}:{m['id']}"} for m in tools.every()[tool["tool"]].models
        ]
        rows += [
            {
                "name": model["pair"],
                "engine": tool["engine"],
                "model": model["id"],
                "status": "active",
                "input_per_1m": "0",
                "output_per_1m": "0",
                "label": f"{tool['label']}: {model['label']}",
                "local": True,
            }
            for model in offered
        ]
    return rows


def completions() -> list[dict[str, Any]]:
    """Every model a job or a tier can name for a completions call: the priced ones, then the installed tools'."""
    return [*catalog(), *local_catalog()]


# Each catalog a job's models are picked from, by the name a job gives (config/ai_models.py's `Job.catalog`).
CATALOGS: dict[str, Callable[[], list[dict[str, Any]]]] = {
    "completions": completions,
    "embedding": embedding_catalog,
    "speech": speech_catalog,
}
