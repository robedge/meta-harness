"""Every call Muxxy's services make to an AI model (AGENTS.md).

A feature says what it wants: the work the call is for, the job, the model, the prompts and the shape of the
answer. This module does everything else, the same way for every call: it refuses work that named nobody to pay,
checks the spend limits, finds the HTTP Gateway, signs and sends the call under the payer's keys with the job's
fallbacks, retries, reads the answer, records what it cost, and fails with one error that says what to do.

Twelve features each did all of that by hand, and each did only the parts its author remembered: three checked
a spend limit, and one named no payer, which refused every Muxxy Health summary for a day (2026-12-05).

    answer = await ai.ask(work.current(), "report", model, system, prompt, SCHEMA, max_tokens=400)
    answer.data, answer.model, answer.usd

A spoken conversation is one call that stays open (`converse`). The same holds for it: who pays, the limits, the
payer's keys, its cost.

    async with ai.converse(work.current(), model, system=instructions, tools=tools) as talk:
        async for frame in talk:
            ...
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx

from meta_harness import environment, errors, prompts, remote, retrying, spend, user_keys
from meta_harness.local_clis import tools as local_tools
from meta_harness.work import Work

STRUCTURED = "/v1/structured"
# The longest one model call may take. A call that plans or splits a large issue says so with `timeout`.
SECONDS = 60.0
# The gateway's socket for a spoken conversation, and the job a conversation is made and counted as.
SPOKEN, TALK = "/v1/speech-to-speech", "talk"
# How long a conversation that is being ended waits for the gateway's last report of what it cost.
LAST_REPORT_SECONDS = 5.0
# What a close of the gateway's socket means as the status its HTTP routes answer with, which is how a failure
# is told apart everywhere else (outside.classify). Any other close is the gateway or the provider failing.
CLOSES = {4400: 400, 4401: 401, 4403: 403, 4408: 408, 4429: 429}


class AiError(errors.OutsideError):
    """A model call failed: the gateway or the provider did not answer, refused, or the model did not finish.
    `sent` says whether the call reached the gateway, so a caller that counts tries counts only those."""

    def __init__(
        self, what: str, do: str = "Try again.", sent: bool = True, finish: str = "", status: int | None = None
    ) -> None:
        self.sent = sent
        # The gateway's status and its own reason, when it answered with a failure.
        self.status, self.detail = status, ""
        # Why the model stopped, when it answered without finishing: "length" for an answer cut at its limit.
        self.finish = finish
        super().__init__(what, do)


class NoModel(errors.SettingError):
    """The job has no model, or the gateway is not set: nothing can be asked until an admin sets it."""

    sent = False


class NoPayer(errors.Fault):
    """The work named nobody to pay for the call, not even the deployment, so it was not made."""

    sent = False


@dataclass(frozen=True)
class Answer:
    """What a model call gave back."""

    data: dict[str, Any]
    # The model that was asked, as engine:model.
    model: str
    # What the call cost, as the gateway said it.
    usd: str
    # The gateway's whole answer, for a caller that reads more of it: its token counts, its request id.
    raw: dict[str, Any]


def then(err: errors.MuxxyError, again: str) -> str:
    """A failed call's text with the feature's own next step in place of "Try again": what to press, or where to
    write it by hand. An error that names a setting or a limit keeps its own."""
    return f"{err.what} {again}" if isinstance(err, AiError) else str(err)


def _gateway() -> tuple[str, str]:
    url, key = environment.GATEWAY_URL().rstrip("/"), environment.GATEWAY_API_KEY()
    if not (url and key):
        raise NoModel(
            "This service has no HTTP Gateway set, so it cannot call a model.",
            "A sysadmin sets GATEWAY_URL and GATEWAY_API_KEY in the service's environment and restarts it.",
        )
    return url, key


def _checked(work: Work, job: str) -> None:
    """Refuses a call no one pays for, and one over a spend limit."""
    if not (work.named or work.payer_named):
        raise NoPayer(
            f"A {job} model call named nobody to pay for it, so Muxxy did not make it.",
            "This is a fault in Muxxy. Send this message to a sysadmin.",
        )
    spend.allow(work, job)


async def ask(
    work: Work,
    job: str,
    model: str,
    system: str | prompts.Prompt,
    prompt: str | prompts.Prompt,
    schema: dict[str, Any],
    *,
    max_tokens: int,
    timeout: float = SECONDS,
    transport: httpx.AsyncBaseTransport | None = None,
    repeat: bool = False,
    policy: retrying.Policy | None = None,
    extra: dict[str, Any] | None = None,
    purpose: str | None = None,
) -> Answer:
    """One structured answer from a model.

    work: who the call is for and whose keys pay. job: the job in AI models it is made for, which names the
    payer's profile for it and the limit it counts against. model: engine:model. policy: how it retries, when
    not as the gateway's row in remote.SYSTEMS says. repeat: the call is harmless to
    send again after an answer that may have been acted on. extra: more fields of the gateway's request.
    purpose: what the spend limits count the call as, when a feature has a limit of its own; the job otherwise.
    system and prompt: text, or a prompt from config/prompts (prompts.render), whose name and digest the call's
    cost record keeps, so a change in what a call costs or answers can be traced to the prompt's text.

    Raises:
        NoPayer: The work named nobody to pay.
        spend.OverLimit: A spend limit is reached.
        NoModel: The job has no model, or the gateway is not set.
        AiError: The gateway could not be reached or refused, or the model did not finish.
    """
    engine, _, name = model.partition(":")
    if not name or engine == "none":
        raise NoModel(f"The {job} job has no model to ask.", "A sysadmin picks one under Configuration, AI models.")
    _checked(work, purpose or job)
    if local_tools.is_local(engine):
        return await _ask_tool(work, purpose or job, model, system, prompt, schema, timeout)
    url, key = _gateway()
    body = {
        "engine": engine,
        "model": name,
        "system_prompt": _text(system),
        "prompt": _text(prompt),
        "response_schema": schema,
        "max_response_tokens": max_tokens,
        **(extra or {}),
    }
    headers = {**remote.bearer(key), user_keys.JOB_HEADER: job, user_keys.WORKFLOW_HEADER: spend.workflow(job)}
    try:
        with work.run():
            async with remote.connect(
                "gateway",
                url,
                transport=transport,
                timeout=timeout,
                repeat=retrying.always if repeat else None,
                policy=policy,
            ) as gateway:
                result = await gateway.post(STRUCTURED, json=body, headers=headers)
    except remote.Unreachable as err:
        raise AiError("The HTTP Gateway did not answer, so the model was not asked.") from err
    except remote.Refused as err:
        raise _refused(err) from err
    cost = str(result.get("usd_cost") or "0") if isinstance(result, dict) else "0"
    spend.record(
        work,
        purpose or job,
        cost,
        model,
        [use for p in (system, prompt) if isinstance(p, prompts.Prompt) for use in p.uses],
    )
    data = result.get("data") if isinstance(result, dict) else None
    if not isinstance(result, dict) or result.get("finish_reason") != "complete" or not isinstance(data, dict):
        finish = result.get("finish_reason") if isinstance(result, dict) else "no answer"
        raise AiError(f"The model did not finish ({finish}).", finish=str(finish or ""))
    return Answer(data=data, model=model, usd=cost, raw=result)


async def _ask_tool(
    work: Work,
    purpose: str,
    model: str,
    system: str | prompts.Prompt,
    prompt: str | prompts.Prompt,
    schema: dict[str, Any],
    timeout: float,
) -> Answer:
    """ask's answer from a coding tool installed on this machine (local_clis/), for a model whose engine is one.
    The tool is signed in as the person at the machine and their own plan pays, so the call is recorded with no
    cost: the figure a tool prints is what the tokens would have cost by the token, not a charge.

    Raises:
        NoModel: The deployment uses no installed tools, or the tool is not ready.
        AiError: The tool did not answer with what was asked.
    """
    from meta_harness.local_clis import ask as tool_ask

    engine, _, name = model.partition(":")
    try:
        with work.run():
            result = await asyncio.to_thread(tool_ask.ask, engine, name, system, prompt, schema, timeout)
    except tool_ask.Failed as err:
        raise AiError(err.what, err.do or "Try again.") from err
    except (tool_ask.NotReady, local_tools.ToolsOff, local_tools.NoSuchTool) as err:
        # Nothing can be asked until the tool is set up, as when a job has no model.
        raise NoModel(err.what, err.do) from err
    cost = "0"
    used = [use for p in (system, prompt) if isinstance(p, prompts.Prompt) for use in p.uses]
    spend.record(work, purpose, cost, model, used)
    # What a caller reads of the gateway's answer: an answer that passed its schema is a finished one.
    raw = {"data": result["data"], "usd_cost": cost, "finish_reason": "complete", "model": model}
    return Answer(data=result["data"], model=model, usd=cost, raw=raw)


def _text(given: str | prompts.Prompt) -> str:
    return given.text if isinstance(given, prompts.Prompt) else given


def _code(body: str) -> str:
    """The gateway's own error code in its failed answer, such as `provider_error`; empty when it holds none."""
    try:
        found = json.loads(body)
    except ValueError:
        return ""
    code = found.get("error") if isinstance(found, dict) else None
    return code if isinstance(code, str) and code.isidentifier() else ""


def _failed(status: int, code: str, detail: str, told: bool = True) -> AiError:
    """The error for a failure the gateway told. Its text names the gateway's code after its status, so
    outside.classify tells a provider's failure from the gateway's own, then its reason unless `told` is False
    for a caller that words the reason itself. `status` and `detail` are the gateway's."""
    named = f" ({code})" if code else ""
    reason = f": {detail.rstrip('. ')}" if told and detail and detail != code else ""
    failed = AiError(f"The HTTP Gateway answered {status}{named}{reason}.", status=status)
    failed.detail = detail
    return failed


def _refused(err: remote.Refused, told: bool = True) -> AiError:
    """The error for an answer the gateway gave with a failure."""
    return _failed(err.status, _code(err.body), err.detail, told)


def _lost() -> AiError:
    """The error for a conversation whose socket was lost."""
    return AiError("The HTTP Gateway stopped answering, so the conversation ended.", "Start it again.")


# The gateway's route for speech to text.
HEARD, SPEECH = "/v1/transcriptions", "speech"
# The most texts one call embeds: the gateway refuses more.
EMBED_MOST = 256


async def embed(
    work: Work, job: str, model: str, texts: list[str], *, transport: httpx.AsyncBaseTransport | None = None
) -> list[list[float]]:
    """One vector for each text, in the texts' order. Embedding the same texts again is harmless, so a call
    whose answer was lost is sent again.

    Raises:
        NoPayer, spend.OverLimit, NoModel: As `ask`.
        AiError: The gateway could not be reached or refused, or gave another number of vectors than texts.
    """
    engine, _, name = model.partition(":")
    if not texts:
        return []
    if not name or engine == "none":
        raise NoModel(
            f"The {job} job has no model to turn text into numbers.",
            "A sysadmin picks one under Configuration, AI models.",
        )
    _checked(work, job)
    url, key = _gateway()
    found: list[list[float]] = []
    try:
        with work.run():
            async with remote.connect("gateway", url, transport=transport, repeat=retrying.always) as gateway:
                for start in range(0, len(texts), EMBED_MOST):
                    batch = texts[start : start + EMBED_MOST]
                    result = await gateway.post(
                        "/v1/embeddings",
                        json={"engine": engine, "model": name, "inputs": batch},
                        headers={**remote.bearer(key), user_keys.WORKFLOW_HEADER: spend.workflow(job)},
                    )
                    result = result if isinstance(result, dict) else {}
                    spend.record(work, job, str(result.get("usd_cost") or "0"), model)
                    vectors = sorted(result.get("vectors") or [], key=lambda v: v["index"])
                    if len(vectors) != len(batch):
                        raise AiError(f"The HTTP Gateway returned {len(vectors)} vectors for {len(batch)} texts.")
                    found += [list(v["embedding"]) for v in vectors]
    except remote.Unreachable as err:
        raise AiError("The HTTP Gateway did not answer, so nothing was embedded.") from err
    except remote.Refused as err:
        raise _refused(err) from err
    return found


async def hear(work: Work, audio: bytes, mime_type: str, *, transport: httpx.AsyncBaseTransport | None = None) -> str:
    """What was said in a recording, as text, from the first of the payer's providers that answers. Sent once:
    the gateway has already tried each provider, and a second try is paid for again.

    Raises:
        NoPayer, spend.OverLimit, NoModel: As `ask`.
        AiError: The gateway could not be reached, or refused: `status` and `detail` are its answer.
    """
    import base64

    _checked(work, SPEECH)
    url, key = _gateway()
    body = {"audio_base64": base64.b64encode(audio).decode("ascii"), "mime_type": mime_type}
    try:
        with work.run():
            async with remote.connect("gateway", url, remote.bearer(key), transport=transport) as gateway:
                result = await gateway.post(
                    HEARD, json=body, headers={user_keys.WORKFLOW_HEADER: spend.workflow(SPEECH)}
                )
    except remote.Unreachable as err:
        raise AiError("The HTTP Gateway did not answer, so nothing was written.") from err
    except remote.Refused as err:
        raise _refused(err, told=False) from err
    result = result if isinstance(result, dict) else {}
    spend.record(work, SPEECH, str(result.get("usd_cost") or "0"), str(result.get("engine") or ""))
    return str(result.get("text") or "").strip()


class Conversation:
    """One spoken conversation with a model, open on the gateway (`converse`). Sound goes in and comes out as
    bytes, and everything else as the gateway's frames, which its docs/speech-to-speech.md lists. `send` takes
    either, and iterating gives either until the conversation is over.

    What it costs is recorded as it grows, at each of the gateway's reports, so the spend limits count a
    conversation while it runs, and one that is cut off loses only what it cost since its last report. A limit
    reached at a report ends the conversation, and `stopped` then holds the limit's own error.
    """

    def __init__(
        self,
        work: Work,
        model: str,
        system: prompts.Prompt,
        start: dict[str, Any],
        transport: httpx.AsyncBaseTransport | None,
    ) -> None:
        self.work, self.model, self.system = work, model, system
        # The gateway's id for it, once it has started, and what it has cost so far.
        self.id, self.usd = "", Decimal(0)
        # Why Muxxy ended it, when it did: a spend limit that was reached, or totals it could not read.
        self.stopped: errors.MuxxyError | None = None
        self._start, self._transport = start, transport
        self._open = contextlib.AsyncExitStack()
        self._socket: remote.Socket | None = None
        # The gateway's own word on why it failed, which comes just before it closes the socket.
        self._error: dict[str, Any] = {}
        self._over = False

    async def __aenter__(self) -> Conversation:
        """Opens it. Raises as `converse` says."""
        engine, _, name = self.model.partition(":")
        if not name or engine == "none":
            raise NoModel(
                "No model is chosen for talking with Muxxy.", "A sysadmin picks one under Configuration, AI models."
            )
        _checked(self.work, TALK)
        url, key = _gateway()
        try:
            with self.work.run():
                gateway = await self._open.enter_async_context(
                    remote.connect("gateway", url, remote.bearer(key), transport=self._transport)
                )
                self._socket = await self._open.enter_async_context(
                    gateway.socket(
                        SPOKEN, headers={user_keys.JOB_HEADER: TALK, user_keys.WORKFLOW_HEADER: spend.workflow(TALK)}
                    )
                )
            await self.send(
                {
                    "type": "session.start",
                    "engine": engine,
                    "model": name,
                    "system_prompt": self.system.text,
                    **self._start,
                }
            )
        except BaseException as err:
            await self._open.aclose()
            if isinstance(err, remote.Unreachable):
                raise AiError("The HTTP Gateway did not answer, so the conversation did not start.") from err
            if isinstance(err, remote.Refused):
                raise _refused(err) from err
            raise
        return self

    async def __aexit__(self, *exc: object) -> None:
        """Ends it when it is still open, however the caller left, so the last of what it cost is counted,
        and closes the socket."""
        try:
            if not self._over:
                await self.end()
        finally:
            await self._open.aclose()

    async def send(self, frame: bytes | dict[str, Any]) -> None:
        """Sends sound, or one of the gateway's frames: typed text, a tool's result, the end.

        Raises:
            AiError: The gateway stopped answering, or ended the conversation with a failure.
        """
        assert self._socket is not None, "open the conversation in an `async with` first"
        try:
            await self._socket.send(frame if isinstance(frame, bytes) else json.dumps(frame))
        except remote.Unreachable as err:
            raise _lost() from err
        except remote.Refused as err:
            raise self._closed(err) from err

    async def end(self) -> None:
        """Ends it the ordinary way and reads on, for a few seconds at most, to the gateway's last report."""
        with contextlib.suppress(AiError, TimeoutError):
            await self.send({"type": "session.end"})
            async with asyncio.timeout(LAST_REPORT_SECONDS):
                async for _ in self:
                    pass

    def __aiter__(self) -> Conversation:
        return self

    async def __anext__(self) -> bytes | dict[str, Any]:
        """The next of the model's sound or the gateway's frames. Raises as `send`."""
        assert self._socket is not None, "open the conversation in an `async with` first"
        try:
            raw = await self._socket.receive()
        except remote.Unreachable as err:
            self._over = True
            raise _lost() from err
        except remote.Refused as err:
            self._over = True
            raise self._closed(err) from err
        if raw is None:
            self._over = True
            raise StopAsyncIteration
        if isinstance(raw, bytes):
            return raw
        try:
            frame = json.loads(raw)
        except ValueError:
            frame = None
        if not isinstance(frame, dict):
            raise AiError("The HTTP Gateway sent a frame that is not one of its own, so the conversation ended.")
        kind = frame.get("type")
        if kind == "session.started":
            self.id = str(frame.get("session_id") or "")
        elif kind == "usage":
            await self._count(frame, check=True)
        elif kind == "session.ended":
            await self._count(frame.get("usage") or {}, check=False)
        elif kind == "error":
            self._error = frame
        return frame

    async def _count(self, usage: dict[str, Any], check: bool) -> None:
        """Records what the conversation has cost since the last report. `check`: ends it when that reaches a
        spend limit, or when the totals cannot be read, since a call whose limit cannot be checked is not made."""
        total = spend.amount(usage.get("usd_cost"))
        if total > self.usd:
            spend.record(self.work, TALK, total - self.usd, self.model, list(self.system.uses))
            self.usd = total
        if not check or self.stopped is not None:
            return
        try:
            spend.allow(self.work, TALK)
        except (spend.OverLimit, errors.Fault) as err:
            self.stopped = err
            await self.send({"type": "session.end"})

    def _closed(self, err: remote.Refused) -> AiError:
        """The error for a close the gateway gave with a failure, worded from its own `error` frame."""
        status = CLOSES.get(err.status, err.status if 400 <= err.status < 600 else 502)
        code = str(self._error.get("code") or "")
        return _failed(status, code, str(self._error.get("message") or err.detail or ""))


def converse(
    work: Work,
    model: str,
    *,
    system: prompts.Prompt,
    tools: list[dict[str, Any]] | None = None,
    history: list[dict[str, str]] | None = None,
    extra: dict[str, Any] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> Conversation:
    """A spoken conversation with a model, for an `async with`, which opens it and ends it.

    work: who it is for and whose keys pay. model: engine:model, a model that takes and gives speech. system:
    its instructions, a prompt from config/prompts (prompts.render), whose name and digest each record of the
    conversation's cost keeps. tools: what it may call, each `{name, description, input_schema}`; the caller runs a
    call and answers it with a `tool_result` frame. history: what was said before, to go on from, each
    `{role, text}`. extra: more fields of the gateway's `session.start`, such as the voice and the sound's rate.

    Opening it raises:
        NoPayer: The work named nobody to pay.
        spend.OverLimit: A spend limit is reached.
        NoModel: No model is chosen, or the gateway is not set.
        AiError: The gateway could not be reached, or refused.
    """
    start = {"tools": tools or [], "history": history or [], **(extra or {})}
    return Conversation(work, model, system, start, transport)
