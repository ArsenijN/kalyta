"""Loading LM Studio's model with a small context and giving the memory back."""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any

import httpx
import pytest

from kalyta.config import ConfigError, Settings
from kalyta.local_model import (
    IDLE,
    LocalModel,
    ModelRefusedError,
    complete,
    completion,
    unload,
    unload_loop,
)

BODY = completion("x", "?", {}, "small")


class Studio:
    """A stand-in for LM Studio's model management."""

    def __init__(self, *loaded: str, old: bool = False) -> None:
        self.loaded = list(loaded)
        self.old = old
        self.calls: list[tuple[str, Any]] = []
        self.now = 1000.0
        self.model = LocalModel(
            "http://pc.test",
            "small",
            context=8192,
            transport=httpx.MockTransport(self.answer),
            clock=lambda: self.now,
        )

    async def answer(self, request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0)
        path = request.url.path
        body = json.loads(request.content or "null")
        if path == "/v1/chat/completions":
            return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})
        if self.old:
            return httpx.Response(404, text="no such page")
        if path == "/api/v1/models":
            instances = [{"id": i} for i in self.loaded]
            listed = [{"key": "small", "loaded_instances": instances}]
            return httpx.Response(200, json={"models": listed})
        self.calls.append((path.rsplit("/", 1)[1], body))
        if path.endswith("/load"):
            self.loaded.append("small")
            return httpx.Response(200, json={"instance_id": "small", "status": "loaded"})
        self.loaded.remove(body["instance_id"])
        return httpx.Response(200, json=body)


def test_loaded_small_once_and_unloaded_when_idle() -> None:
    pc = Studio()

    async def go() -> None:
        await asyncio.gather(complete(pc.model, BODY), complete(pc.model, BODY))
        assert pc.calls == [("load", {"model": "small", "context_length": 8192})]
        pc.now += IDLE - 1
        await unload(pc.model, idle_for=IDLE)
        assert pc.loaded == ["small"]
        pc.now += 1
        await unload(pc.model, idle_for=IDLE)
        assert pc.loaded == []
        await complete(pc.model, BODY)  # and again when needed
        assert pc.loaded == ["small"]

    asyncio.run(go())


def test_the_owners_own_model_is_left_alone() -> None:
    pc = Studio("mine")

    async def go() -> None:
        await complete(pc.model, BODY)
        await unload(pc.model)

    asyncio.run(go())
    assert pc.calls == [] and pc.loaded == ["mine"]


def test_not_ours_any_more_once_the_owner_replaced_it() -> None:
    pc = Studio()

    async def go() -> None:
        await complete(pc.model, BODY)
        pc.loaded = ["mine"]
        await complete(pc.model, BODY)
        await unload(pc.model)

    asyncio.run(go())
    assert pc.loaded == ["mine"]


def test_unloaded_when_the_service_stops() -> None:
    pc = Studio()

    async def go() -> None:
        loop = asyncio.create_task(unload_loop(pc.model))
        await complete(pc.model, BODY)
        loop.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await loop

    asyncio.run(go())
    assert pc.loaded == []


def test_another_server_loads_by_itself() -> None:
    pc = Studio(old=True)
    asyncio.run(complete(pc.model, BODY))
    assert pc.calls == []


def test_a_model_that_is_not_there() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"models": []})
        return httpx.Response(404, json={"error": {"message": "Model small not found"}})

    llm = LocalModel("http://pc.test", "small", "", 8192, httpx.MockTransport(answer))
    with pytest.raises(ModelRefusedError, match="not found"):
        asyncio.run(complete(llm, BODY))


def test_context_setting() -> None:
    env = {"LMSTUDIO_URL": "http://pc.test"}
    for text, context in (("", 8192), ("0", 0), ("16384", 16384)):
        llm = Settings.from_env({**env, "LMSTUDIO_CONTEXT": text}).local_model()
        assert llm is not None and llm.context == context
    for wrong in ("-1", "many", "100"):
        with pytest.raises(ConfigError, match="LMSTUDIO_CONTEXT"):
            Settings.from_env({**env, "LMSTUDIO_CONTEXT": wrong})
