"""LLM providers for grading. Both get the same prompt and return a ScoreResult;
rubric enforcement happens afterwards in code, whichever model graded.

LLM_PROVIDER=gemini  free tier (Google may use free-tier content to improve its products)
LLM_PROVIDER=claude  paid; API data isn't used for training by default
"""

import json
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Protocol
from zoneinfo import ZoneInfo

from app.config import get_settings
from app.grading.prompts import GRADING_PROMPT, REFERENCE_TAG_PROMPT, SEGMENT_PROMPT, TRANSCRIBE_PROMPT, VERIFY_PROMPT
from app.grading.usage import Usage, from_claude, from_gemini
from app.schemas import ReferenceTags, ScoreResult, SegmentResult, Transcript, VerifyResult
from app.submissions.files import bytes_block, content_block, read_file

# A "part" is {"text": str} or {"file": path}.
Part = dict  # {"text": str} | {"file": storage key} | {"bytes": image bytes, "mime": "image/jpeg"}


class GradingError(Exception):
    pass


class Provider(Protocol):
    name: str
    last_usage: Usage  # tokens spent by the last call

    def __call__(self, shared: list[Part], student: list[Part]) -> ScoreResult: ...

    def verify(self, shared: list[Part], student: list[Part]) -> VerifyResult:
        """A lighter call: is this answer the same as the representative's, per criterion?"""
        ...

    def segment(self, shared: list[Part], student: list[Part]) -> SegmentResult:
        """A lighter call: which question(s) each page answers."""
        ...


class ClaudeProvider:
    name = "claude"

    def __init__(self, client=None):
        import anthropic

        self._anthropic = anthropic
        self.client = client or anthropic.Anthropic()
        self.last_usage = Usage()
        self.last_model = ""

    def blocks(self, shared: list[Part], student: list[Part]) -> list[dict]:
        def conv(p):
            if "text" in p:
                return {"type": "text", "text": p["text"]}
            return bytes_block(p["bytes"], p.get("mime", "image/jpeg")) if "bytes" in p else content_block(p["file"])

        out = [conv(p) for p in shared]
        out[-1]["cache_control"] = {"type": "ephemeral"}  # rubric + reference: same for every student
        return out + [conv(p) for p in student]

    def _parse(self, system: str, schema, shared, student, model: str, effort: str):
        content = self.blocks(shared, student)
        try:
            resp = self.client.beta.messages.parse(
                model=model,
                max_tokens=16000,
                system=system,
                thinking={"type": "adaptive"},
                output_config={"effort": effort},
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                messages=[{"role": "user", "content": content}],
                output_format=schema,
            )
        except self._anthropic.APIError as e:
            raise GradingError(f"Claude API error: {e}") from e
        self.last_model = getattr(resp, "model", "") or model
        self.last_usage = from_claude(resp, self.last_model)
        if resp.stop_reason == "refusal":
            raise GradingError("Claude declined to grade this submission")
        if resp.stop_reason == "max_tokens" or resp.parsed_output is None:
            raise GradingError("Claude's grading output was incomplete")
        return resp.parsed_output

    def __call__(self, shared, student) -> ScoreResult:
        return self._parse(GRADING_PROMPT, ScoreResult, shared, student, get_settings().claude_model, "high")

    def verify(self, shared, student) -> VerifyResult:
        return self._parse(VERIFY_PROMPT, VerifyResult, shared, student, get_settings().verify_claude_model, "low")

    def segment(self, shared, student) -> SegmentResult:
        return self._parse(SEGMENT_PROMPT, SegmentResult, shared, student, get_settings().verify_claude_model, "low")

    def tag_reference(self, shared, student) -> ReferenceTags:
        return self._parse(REFERENCE_TAG_PROMPT, ReferenceTags, shared, student, get_settings().verify_claude_model, "low")

    def transcribe(self, shared, student) -> Transcript:
        return self._parse(TRANSCRIBE_PROMPT, Transcript, shared, student, get_settings().verify_claude_model, "low")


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


# model -> when its daily free quota comes back (per process; a stale entry only
# costs one extra 429 before the model is skipped again)
_exhausted: dict[str, float] = {}

SKIP_IN_AUTO = ("tts", "image", "live", "audio", "embed", "native", "robotics", "computer-use")


def _gemma_size(name: str) -> float:
    m = re.search(r"(\d+(?:\.\d+)?)b", name)
    return float(m.group(1)) if m else 0


def choose_models(configured: str, primary: str, available: list[str]) -> list[str]:
    """The order to try models in. `configured` is GEMINI_MODELS: a comma-separated
    list, or "auto" = the primary model, then every other Flash model, then the
    Gemma models (largest first) that this key can use. Each has its own free quota."""
    if configured.strip() and configured.strip() != "auto":
        return [m.strip() for m in configured.split(",") if m.strip()]
    usable = [m for m in available if not any(x in m for x in SKIP_IN_AUTO)]
    flash = sorted((m for m in usable if "flash" in m and m != primary), key=lambda m: ("lite" in m, m), reverse=False)
    gemma = sorted((m for m in usable if "gemma" in m and _gemma_size(m) >= 4), key=_gemma_size, reverse=True)
    return [primary] + flash + gemma


def _json_from_text(text: str) -> str:
    """Gemma has no JSON mode: take the JSON object out of its reply."""
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S) or re.search(r"(\{.*\})", text, re.S)
    return m.group(1) if m else text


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
        self.last_model = ""
        self.last_usage = Usage()

    def parts(self, shared: list[Part], student: list[Part]) -> list:
        out = []
        for p in shared + student:
            if "text" in p:
                out.append(self._types.Part.from_text(text=p["text"]))
            elif "bytes" in p:
                out.append(self._types.Part.from_bytes(data=p["bytes"], mime_type=p.get("mime", "image/jpeg")))
            else:
                data, media = read_file(p["file"])
                out.append(self._types.Part.from_bytes(data=data, mime_type=media))
        return out

    def models(self) -> list[str]:
        s = get_settings()
        available = []
        if s.gemini_models.strip() in ("", "auto"):
            try:
                available = [
                    m.name.removeprefix("models/") for m in self.client.models.list()
                    if "generateContent" in (getattr(m, "supported_actions", None) or ["generateContent"])
                ]
            except Exception:
                available = []
        return choose_models(s.gemini_models, s.gemini_model, available)

    RATE_LIMIT_WAITS = (20, 45)  # seconds; free tier allows only a few requests a minute

    def _config(self, model: str, system: str = GRADING_PROMPT, schema=ScoreResult):
        types = self._types
        if "gemma" in model:  # no system instruction or JSON schema support
            return None
        return types.GenerateContentConfig(
            system_instruction=system,
            response_mime_type="application/json",
            response_schema=schema,
        )

    def _contents(self, model: str, parts: list, system: str = GRADING_PROMPT, schema=ScoreResult):
        types = self._types
        if "gemma" in model:
            js = json.dumps(schema.model_json_schema())
            lead = types.Part.from_text(
                text=f"{system}\n\nReply with only a JSON object matching this JSON schema:\n{js}"
            )
            parts = [lead] + parts
        return [types.Content(role="user", parts=parts)]

    def _call_model(self, model: str, parts: list, sleep, system: str = GRADING_PROMPT, schema=ScoreResult):
        contents, config = self._contents(model, parts, system, schema), self._config(model, system, schema)
        for attempt in range(len(self.RATE_LIMIT_WAITS) + 1):
            try:
                resp = self.client.models.generate_content(model=model, contents=contents, config=config)
                break
            except self._errors.APIError as e:
                if getattr(e, "code", None) != 429:
                    raise GradingError(f"Gemini API error ({model}): {e}") from e
                delay, daily = rate_limit_info(str(e))
                if daily:
                    raise RateLimited(f"{model}: daily free quota used up", seconds_until_pacific_midnight(), True) from e
                if attempt < len(self.RATE_LIMIT_WAITS):
                    sleep(max(self.RATE_LIMIT_WAITS[attempt], min(delay or 0, 90)))
                    continue
                raise RateLimited(f"{model}: per-minute limit", max(delay or 0, 60), False) from e

        self.last_usage = from_gemini(resp, model)
        if isinstance(getattr(resp, "parsed", None), schema):
            return resp.parsed
        reason = ""
        if resp.candidates and resp.candidates[0].finish_reason:
            reason = str(resp.candidates[0].finish_reason)
        try:
            return schema.model_validate_json(_json_from_text(resp.text or ""))
        except Exception:
            raise GradingError(f"Gemini returned no usable grading output{f' ({reason})' if reason else ''}")

    def __call__(self, shared, student, sleep=time.sleep) -> ScoreResult:
        return self._run(shared, student, sleep, GRADING_PROMPT, ScoreResult, self.models())

    def verify(self, shared, student, sleep=time.sleep) -> VerifyResult:
        model = get_settings().verify_gemini_model.strip()
        return self._run(shared, student, sleep, VERIFY_PROMPT, VerifyResult, [model] if model else self.models())

    def segment(self, shared, student, sleep=time.sleep) -> SegmentResult:
        model = get_settings().verify_gemini_model.strip()
        return self._run(shared, student, sleep, SEGMENT_PROMPT, SegmentResult, [model] if model else self.models())

    def tag_reference(self, shared, student, sleep=time.sleep) -> ReferenceTags:
        model = get_settings().verify_gemini_model.strip()
        return self._run(shared, student, sleep, REFERENCE_TAG_PROMPT, ReferenceTags, [model] if model else self.models())

    def transcribe(self, shared, student, sleep=time.sleep) -> Transcript:
        # every model in turn: a class's worth of transcripts outruns one model's free quota
        return self._run(shared, student, sleep, TRANSCRIBE_PROMPT, Transcript, self.models())

    def _run(self, shared, student, sleep, system, schema, candidates):
        parts = self.parts(shared, student)
        now = time.time()
        models = [m for m in candidates if _exhausted.get(m, 0) <= now]
        if not models:
            wait = min(_exhausted.values()) - now
            raise RateLimited("every Gemini model's daily free quota is used up", max(wait, 60), True)
        last_err: RateLimited | None = None
        for model in models:
            try:
                result = self._call_model(model, parts, sleep, system, schema)
                self.last_model = model
                return result
            except RateLimited as e:
                if e.daily:
                    _exhausted[model] = now + e.retry_after
                last_err = e  # try the next model, which has its own quota
            except GradingError as e:
                if model == models[-1]:
                    raise
                last_err = last_err or RateLimited(str(e), 60, False)  # e.g. model can't read images
        if last_err and last_err.daily and all(_exhausted.get(m, 0) > now for m in models):
            raise RateLimited("every Gemini model's daily free quota is used up",
                              min(_exhausted[m] for m in models) - now, True)
        raise last_err or GradingError("No Gemini model available")


def get_provider(name: str | None = None) -> Provider:
    name = (name or get_settings().llm_provider).lower()
    if name == "claude":
        return ClaudeProvider()
    if name == "gemini":
        return GeminiProvider()
    raise GradingError(f"Unknown LLM_PROVIDER '{name}' (use 'gemini' or 'claude')")
