"""Shared utilities used by more than one chat pipeline step.

helper_json  — calls a helper (or main) model and validates its JSON output.
script_args_of — extracts language-detection thresholds from Settings.
day_starts_of  — extracts greeting-hour bounds from Settings.
TurnTimer      — per-step millisecond timer for the trace row.
"""
from __future__ import annotations

import logging
import time
from contextlib import contextmanager

from app.logic.replies import parse_json_response
from app.services.llm.chat_llm import ChatLLM

logger = logging.getLogger(__name__)


async def helper_json(chat_llm: ChatLLM, messages: list, is_usable, task: str) -> dict | None:
    """Call the helper (or main) model and return validated JSON, or None on failure.

    Uses the lighter helper model when one is configured. Falls back to the main
    model if the helper returns unusable JSON. If both fail, returns None so the
    pipeline can degrade gracefully rather than raising.
    """
    def _checked(data, who: str) -> dict | None:
        if data is not None and is_usable(data):
            return data
        logger.warning("%s gave an unusable %s result; discarding it.", who, task)
        return None

    if not chat_llm.uses_helper(task):
        return _checked(parse_json_response(await chat_llm.invoke_helper(messages, task)), "Model")
    try:
        data = parse_json_response(await chat_llm.invoke_helper(messages, task))
        if data is not None and is_usable(data):
            return data
        logger.warning("Helper model gave an unusable result; redoing the call on the main model.")
    except Exception as e:
        logger.warning("Helper model call failed (%s); redoing it on the main model.", e)
    return _checked(parse_json_response(await chat_llm.invoke_llm(messages)), "Main model")


def script_args_of(settings) -> dict:
    """Language-detection thresholds passed to app.logic.language functions."""
    return {
        "query_min_letters": settings.LANGUAGE_QUERY_MIN_LETTERS,
        "answer_min_letters": settings.LANGUAGE_ANSWER_MIN_LETTERS,
        "script_share": settings.LANGUAGE_SCRIPT_SHARE,
    }


def day_starts_of(settings) -> tuple[int, int, int, int]:
    """(morning, afternoon, evening, night) start hours for greeting prompts."""
    return (
        settings.GREETING_MORNING_START_HOUR,
        settings.GREETING_AFTERNOON_START_HOUR,
        settings.GREETING_EVENING_START_HOUR,
        settings.GREETING_NIGHT_START_HOUR,
    )


class TurnTimer:
    """Milliseconds spent in each pipeline stage, reported on the result row."""

    def __init__(self):
        self.timings: dict = {}
        self.turn_start = self.stage_start = time.perf_counter()

    def _ms(self, start: float) -> int:
        return round((time.perf_counter() - start) * 1000)

    def lap(self, name: str) -> None:
        """Record time since the last lap and restart the stage clock."""
        self.timings[name] = self._ms(self.stage_start)
        self.stage_start = time.perf_counter()

    def since_turn(self, name: str) -> None:
        """Record time since the turn began (for work that overlaps stages)."""
        self.timings[name] = self._ms(self.turn_start)

    def since_stage(self, name: str) -> None:
        self.timings[name] = self._ms(self.stage_start)

    @contextmanager
    def gate(self, name: str):
        """Time a wait, then restart the stage clock so the wait is not counted in what follows."""
        start = time.perf_counter()
        yield
        self.timings[name] = self._ms(start)
        self.stage_start = time.perf_counter()
