"""LLM providers for grading. Both get the same prompt and return a ScoreResult;
rubric enforcement happens afterwards in code, whichever model graded.

LLM_PROVIDER=gemini  free tier (Google may use free-tier content to improve its products)
LLM_PROVIDER=claude  paid; API data isn't used for training by default
"""

import re
import time
from datetime import datetime, timedelta, timezone
from typing import Protocol
from zoneinfo import ZoneInfo

from app.config import get_settings
from app.grading.prompts import GRADING_PROMPT
from app.schemas import ScoreResult
from app.submissions.files import content_block, read_file

# A "part" is {"text": str} or {"file": path}.
Part = dict


class GradingError(Exception):
    pass


class Provider(Protocol):
    name: str

    def __call__(self, shared: list[Part], student: list[Part]) -> ScoreResult: ...


class ClaudeProvider:
    name = "claude"

    def __init__(self, client=None):
        import anthropic

        self._anthropic = anthropic
        self.client = client or anthropic.Anthropic()

    def blocks(self, shared: list[Part], student: list[Part]) -> list[dict]:
        def conv(p):
            return {"type": "text", "text": p["text"]} if "text" in p else content_block(p["file"])

        out = [conv(p) for p in shared]
        out[-1]["cache_control"] = {"type": "ephemeral"}  # rubric + reference: same for every student
        return out + [conv(p) for p in student]

    def __call__(self, shared, student) -> ScoreResult:
        content = self.blocks(shared, student)
        try:
            resp = self.client.beta.messages.parse(
                model=get_settings().claude_model,
                max_tokens=16000,
                system=GRADING_PROMPT,
                thinking={"type": "adaptive"},
                output_config={"effort": "high"},
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                messages=[{"role": "user", "content": content}],
                output_format=ScoreResult,
            )
        except self._anthropic.APIError as e:
            raise GradingError(f"Claude API error: {e}") from e
        if resp.stop_reason == "refusal":
            raise GradingError("Claude declined to grade this submission")
        if resp.stop_reason == "max_tokens" or resp.parsed_output is None:
            raise GradingError("Claude's grading output was incomplete")
        return resp.parsed_output


class RateLimited(GradingError):
    """The provider's quota is used up; try again after `retry_after` seconds."""

    def __init__(self, msg: str, retry_after: float, daily: bool):
        super().__init__(msg)
        self.retry_after, self.daily = retry_after, daily


def seconds_until_pacific_midnight(now: datetime | None = None) -> float:
    """Gemini's daily quotas reset at midnight Pacific time."""
    tz = ZoneInfo("America/Los_Angeles")
    now = (now or datetime.now(timezone.utc)).astimezone(tz)
    nxt = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return (nxt - now).total_seconds() + 120  # small margin


def rate_limit_info(err_text: str) -> tuple[float | None, bool]:
    """(retry delay the API suggested, whether the daily quota is the one used up)."""
    m = re.search(r"retryDelay['\"]?\s*:\s*['\"]?(\d+(?:\.\d+)?)s", err_text)
    daily = bool(re.search(r"PerDay|per day|daily", err_text, re.I))
    return (float(m.group(1)) if m else None), daily


class GeminiProvider:
    name = "gemini"

    def __init__(self, client=None):
        from google import genai
        from google.genai import errors, types

        self._types, self._errors = types, errors
        s = get_settings()
        if client is None and not s.gemini_api_key:
            raise GradingError("GEMINI_API_KEY is not set")
        self.client = client or genai.Client(api_key=s.gemini_api_key)

    def parts(self, shared: list[Part], student: list[Part]) -> list:
        out = []
        for p in shared + student:
            if "text" in p:
                out.append(self._types.Part.from_text(text=p["text"]))
            else:
                data, media = read_file(p["file"])
                out.append(self._types.Part.from_bytes(data=data, mime_type=media))
        return out

    RATE_LIMIT_WAITS = (20, 45)  # seconds; free tier allows only a few requests a minute

    def __call__(self, shared, student, sleep=time.sleep) -> ScoreResult:
        types = self._types
        contents = [types.Content(role="user", parts=self.parts(shared, student))]
        config = types.GenerateContentConfig(
            system_instruction=GRADING_PROMPT,
            response_mime_type="application/json",
            response_schema=ScoreResult,
        )
        for attempt in range(len(self.RATE_LIMIT_WAITS) + 1):
            try:
                resp = self.client.models.generate_content(
                    model=get_settings().gemini_model, contents=contents, config=config
                )
                break
            except self._errors.APIError as e:
                if getattr(e, "code", None) != 429:
                    raise GradingError(f"Gemini API error: {e}") from e
                delay, daily = rate_limit_info(str(e))
                if daily:
                    # No point waiting in-process: the quota is back tomorrow.
                    raise RateLimited("Gemini daily free quota used up", seconds_until_pacific_midnight(), True) from e
                if attempt < len(self.RATE_LIMIT_WAITS):
                    sleep(max(self.RATE_LIMIT_WAITS[attempt], min(delay or 0, 90)))
                    continue
                raise RateLimited("Gemini per-minute limit", max(delay or 0, 60), False) from e

        if isinstance(resp.parsed, ScoreResult):
            return resp.parsed
        reason = ""
        if resp.candidates and resp.candidates[0].finish_reason:
            reason = str(resp.candidates[0].finish_reason)
        try:
            return ScoreResult.model_validate_json(resp.text or "")
        except Exception:
            raise GradingError(f"Gemini returned no usable grading output{f' ({reason})' if reason else ''}")


def get_provider(name: str | None = None) -> Provider:
    name = (name or get_settings().llm_provider).lower()
    if name == "claude":
        return ClaudeProvider()
    if name == "gemini":
        return GeminiProvider()
    raise GradingError(f"Unknown LLM_PROVIDER '{name}' (use 'gemini' or 'claude')")
