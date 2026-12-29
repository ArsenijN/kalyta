"""The connection to a model on the owner's own computer (LM Studio).

It is sent descriptions and comments of operations, so the address must be a
machine the owner trusts. Off unless LMSTUDIO_URL is set.

A model that is not loaded yet is loaded here with a small context: LM Studio
would take the largest one that fits, which fills the video memory for nothing.
What was loaded here is unloaded once idle; a model the owner loaded is not touched.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

log = logging.getLogger(__name__)

TIMEOUT = 120.0  # the model may have to be loaded first
CONTEXT = 8192
IDLE = 300.0  # then the memory is given back


class ModelError(RuntimeError):
    """The model did not give a usable answer."""


class ModelAnswerError(ModelError):
    """It answered, but not what was asked for; asking again gives the same."""


class ModelRefusedError(ModelError):
    """The server is there but would not do it, e.g. no model is loaded or named."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(f"the model server answered {status}: {reason}")
        self.status = status
        self.reason = reason


@dataclass(slots=True)
class _Use:
    """What this process is doing with the model."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    running: int = 0  # requests being answered
    ours: str | None = None  # the instance loaded here
    last: float = 0.0


@dataclass(frozen=True, slots=True)
class LocalModel:
    url: str
    model: str = ""
    api_key: str = ""
    context: int = 0  # tokens to load the model with; 0: loading is left to LM Studio
    transport: httpx.AsyncBaseTransport | None = None  # for tests
    clock: Callable[[], float] = time.monotonic
    use: _Use = field(default_factory=_Use, compare=False, repr=False)


def completion(
    name: str, content: str | list[dict[str, Any]], schema: dict[str, Any], model: str
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "messages": [{"role": "user", "content": content}],
        "temperature": 0,
        "max_tokens": 1000,  # some models think before they answer
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": name, "strict": True, "schema": schema},
        },
    }
    return {**body, "model": model} if model else body


async def complete(llm: LocalModel, body: dict[str, Any], *, timeout: float = TIMEOUT) -> Any:
    """The model's answer, parsed; whether it fits the schema is for the caller to check."""
    async with _loaded(llm):
        response = await _request(llm, "POST", "/v1/chat/completions", body, timeout=timeout)
    if response.status_code != 200:
        raise ModelRefusedError(response.status_code, _reason(response))
    try:
        return json.loads(response.json()["choices"][0]["message"]["content"])
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise ModelAnswerError("the model's answer is not what was asked for") from exc


async def unload(llm: LocalModel, *, idle_for: float = 0.0) -> None:
    """Give the memory back, if the model was loaded here and nobody is asking it."""
    use = llm.use
    async with use.lock:
        if use.ours is None or use.running or llm.clock() - use.last < idle_for:
            return
        body = {"instance_id": use.ours}
        response = await _request(llm, "POST", "/api/v1/models/unload", body, timeout=30.0)
        # 404: the owner has unloaded it already.
        if response.status_code not in (200, 404):
            log.warning("the model was not unloaded: %s", _reason(response))
            return
        log.info("the model is unloaded")
        use.ours = None


async def unload_loop(llm: LocalModel, *, every: float = 30.0) -> None:
    """Unload the model when idle, and when the service stops."""
    try:
        while True:
            await asyncio.sleep(every)
            try:
                await unload(llm, idle_for=IDLE)
            except ModelError:  # the computer is off: nothing to unload, it will be known then
                log.debug("the model server is unreachable")
    finally:
        with contextlib.suppress(ModelError):
            await unload(llm)


@contextlib.asynccontextmanager
async def _loaded(llm: LocalModel) -> AsyncIterator[None]:
    use = llm.use
    async with use.lock:  # two questions at once must not load it twice
        if llm.model and llm.context:
            await _load(llm)
        use.running += 1
    try:
        yield
    finally:
        use.running -= 1
        use.last = llm.clock()


async def _load(llm: LocalModel) -> None:
    response = await _request(llm, "GET", "/api/v1/models", timeout=15.0)
    try:
        models = response.json()["models"] if response.status_code == 200 else None
        instances = None
        if models is not None:
            instances = [
                i["id"] for m in models if m["key"] == llm.model for i in m["loaded_instances"]
            ]
    except (ValueError, KeyError, TypeError):
        instances = None
    if instances is None:
        return  # an older LM Studio or another server: it loads models by itself
    if llm.use.ours not in instances:
        llm.use.ours = None
    if instances:
        return
    body = {"model": llm.model, "context_length": llm.context}
    response = await _request(llm, "POST", "/api/v1/models/load", body, timeout=TIMEOUT)
    if response.status_code != 200:
        raise ModelRefusedError(response.status_code, _reason(response))
    with contextlib.suppress(ValueError, KeyError, TypeError):
        llm.use.ours = str(response.json()["instance_id"])
    log.info("the model is loaded with a context of %d", llm.context)


async def _request(
    llm: LocalModel,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    timeout: float,
) -> httpx.Response:
    headers = {"Authorization": f"Bearer {llm.api_key}"} if llm.api_key else {}
    limits = httpx.Timeout(timeout, connect=5.0)
    try:
        async with httpx.AsyncClient(timeout=limits, transport=llm.transport) as http:
            return await http.request(method, llm.url + path, json=body, headers=headers)
    except httpx.HTTPError as exc:
        raise ModelError(f"the model is unreachable: {type(exc).__name__}") from exc


def _reason(response: httpx.Response) -> str:
    try:
        message = response.json()["error"]["message"]
    except (ValueError, KeyError, TypeError):
        return "no details"
    return " ".join(message.split())[:120] if isinstance(message, str) else "no details"
