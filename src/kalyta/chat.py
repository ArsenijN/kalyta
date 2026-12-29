"""The app's conversation with the assistant.

A question goes on being answered when the app is closed, and the answer is
there on return: the model may take a while to load. The conversation lives in
memory only: it is one, and a restart of the service ends it. The records it
was counted from stay, so there is nothing to lose.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from kalyta.assistant import Answer
from kalyta.question import Form

log = logging.getLogger(__name__)

KEEP = 30  # latest questions
FAILED = "Не вдалося відповісти. Спитайте ще раз."


@dataclass(slots=True)
class Turn:
    id: int
    question: str
    answer: Answer | None = None  # None: still being thought about
    error: str | None = None


@dataclass
class Chat:
    turns: list[Turn] = field(default_factory=list)
    _tasks: set[asyncio.Task[None]] = field(default_factory=set)
    _asked: int = 0

    async def ask(
        self,
        question: str,
        answer: Callable[[str, Form | None], Awaitable[Answer]],
        *,
        patience: float = 1.0,
    ) -> Turn:
        """The answer if it takes no longer than that; else it comes later, by itself."""
        self._asked += 1
        turn = Turn(self._asked, question)
        before = next((t.answer.form for t in reversed(self.turns) if t.answer), None)
        self.turns = [*self.turns, turn][-KEEP:]

        async def think() -> None:
            try:
                turn.answer = await answer(question, before)
            except Exception:  # or it would be thinking for ever
                log.exception("a question could not be answered")
                turn.error = FAILED

        task = asyncio.create_task(think())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        await asyncio.wait({task}, timeout=patience)
        return turn

    async def clear(self) -> None:
        self.turns = []
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
