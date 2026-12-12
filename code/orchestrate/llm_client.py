"""Free-tier-friendly LLM client with disk caching, backoff, and exact token/cost accounting."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from orchestrate.config import CODE_DIR, REPO_ROOT

DEFAULT_LLM_CACHE_DB = CODE_DIR / ".cache" / "llm_cache.sqlite"
DEFAULT_USAGE_LEDGER_PATH = CODE_DIR / "evaluation" / "usage_ledger.json"


def load_dotenv_files() -> None:
    """Load key=value pairs from repo-root .env or code/.env without overwriting existing env vars."""
    for env_path in (REPO_ROOT / ".env", CODE_DIR / ".env"):
        if not env_path.exists():
            continue
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and val and not os.getenv(key):
                os.environ[key] = val

# Standard public per-1M token pricing (USD); free-tier keys still record nominal/zero tier cleanly
MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "gemini-2.5-flash": (0.15, 0.60),
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-2.5-pro": (1.25, 10.00),
    "gemini-2.0-flash": (0.10, 0.40),
    "llama-3.3-70b-versatile": (0.59, 0.79),
    "deterministic-engine": (0.0, 0.0),
}


@dataclass
class ModelUsageRecord:
    provider: str
    model: str
    calls: int = 0
    cache_hits: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float = 0.0

    def add(self, inp: int, out: int, cached: bool = False) -> None:
        if cached:
            self.cache_hits += 1
        else:
            self.calls += 1
        self.input_tokens += inp
        self.output_tokens += out
        in_rate, out_rate = MODEL_PRICING_PER_1M.get(self.model, (0.0, 0.0))
        if not cached:
            self.estimated_cost_usd = round(
                self.estimated_cost_usd + (inp * in_rate + out * out_rate) / 1_000_000.0,
                6,
            )


@dataclass
class UsageLedger:
    requests_count: int = 0
    mode: str = "auto"
    by_model: dict[str, ModelUsageRecord] = field(default_factory=dict)

    def record(
        self,
        provider: str,
        model: str,
        input_tokens: int,
        output_tokens: int,
        cached: bool = False,
    ) -> None:
        key = f"{provider}:{model}"
        if key not in self.by_model:
            self.by_model[key] = ModelUsageRecord(provider=provider, model=model)
        self.by_model[key].add(input_tokens, output_tokens, cached=cached)

    def totals(self) -> dict[str, Any]:
        calls = sum(r.calls for r in self.by_model.values())
        cache_hits = sum(r.cache_hits for r in self.by_model.values())
        inp = sum(r.input_tokens for r in self.by_model.values())
        out = sum(r.output_tokens for r in self.by_model.values())
        total_tok = inp + out
        cost = round(sum(r.estimated_cost_usd for r in self.by_model.values()), 6)
        n = max(1, self.requests_count)
        return {
            "requests_count": self.requests_count,
            "total_calls": calls,
            "total_cache_hits": cache_hits,
            "total_input_tokens": inp,
            "total_output_tokens": out,
            "total_tokens": total_tok,
            "avg_tokens_per_request": round(total_tok / n, 2),
            "estimated_total_cost_usd": cost,
            "estimated_cost_per_request_usd": round(cost / n, 6),
        }

    def save(self, path: Path = DEFAULT_USAGE_LEDGER_PATH) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "requests_count": self.requests_count,
            "mode": self.mode,
            "by_model": {k: asdict(v) for k, v in self.by_model.items()},
            "totals": self.totals(),
        }
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


@dataclass
class LLMResult:
    provider: str
    model: str
    text: str
    input_tokens: int
    output_tokens: int
    cached: bool = False


def resolve_free_provider(
    provider: str = "auto", model: str | None = None
) -> tuple[str, str, str | None, str | None]:
    """Resolve provider, model, api_key, and optional base_url favoring free-tier APIs."""
    load_dotenv_files()
    if provider == "deterministic":
        return "deterministic", "deterministic-engine", None, None

    gemini_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    groq_key = os.getenv("GROQ_API_KEY")
    openrouter_key = os.getenv("OPENROUTER_API_KEY")
    openai_key = os.getenv("OPENAI_API_KEY")

    if provider in ("auto", "gemini") and gemini_key:
        return "gemini", model or "gemini-2.5-flash", gemini_key, None
    if provider in ("auto", "groq") and groq_key:
        return (
            "groq",
            model or "llama-3.3-70b-versatile",
            groq_key,
            "https://api.groq.com/openai/v1/chat/completions",
        )
    if provider in ("auto", "openrouter") and openrouter_key:
        return (
            "openrouter",
            model or "google/gemini-2.5-flash:free",
            openrouter_key,
            "https://openrouter.ai/api/v1/chat/completions",
        )
    if provider in ("auto", "openai") and openai_key:
        return (
            "openai",
            model or "gpt-4o-mini",
            openai_key,
            os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1/chat/completions"),
        )
    return "deterministic", "deterministic-engine", None, None


class CachedLLMClient:
    """SQLite-cached, retry-safe LLM client with automatic rate-limit backoff."""

    def __init__(
        self,
        provider: str = "auto",
        model: str | None = None,
        cache_db: Path = DEFAULT_LLM_CACHE_DB,
        min_interval_sec: float | None = None,
    ) -> None:
        self.provider, self.model, self.api_key, self.base_url = resolve_free_provider(
            provider, model
        )
        self.cache_db = cache_db
        if min_interval_sec is not None:
            self.min_interval_sec = min_interval_sec
        elif self.provider == "gemini":
            self.min_interval_sec = 4.2
        elif self.provider == "deterministic":
            self.min_interval_sec = 0.0
        else:
            self.min_interval_sec = 1.0
        self._last_call_ts = 0.0
        self.ledger = UsageLedger(mode=self.provider)
        if self.provider != "deterministic":
            self._init_cache()

    def _init_cache(self) -> None:
        self.cache_db.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.cache_db) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS llm_cache (
                    cache_key TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    response_text TEXT NOT NULL,
                    input_tokens INTEGER NOT NULL,
                    output_tokens INTEGER NOT NULL,
                    created_at REAL NOT NULL
                )
                """
            )

    @property
    def is_live_llm(self) -> bool:
        return self.provider != "deterministic" and self.api_key is not None

    def generate_json(
        self,
        system_prompt: str,
        user_prompt: str,
        max_retries: int = 5,
    ) -> LLMResult:
        if not self.is_live_llm:
            raise RuntimeError("No live LLM API key configured; running in deterministic mode.")

        cache_key = hashlib.sha256(
            f"{self.provider}|{self.model}|{system_prompt}|{user_prompt}".encode("utf-8")
        ).hexdigest()

        with sqlite3.connect(self.cache_db) as conn:
            row = conn.execute(
                "SELECT response_text, input_tokens, output_tokens FROM llm_cache WHERE cache_key=?",
                (cache_key,),
            ).fetchone()
            if row is not None:
                text, inp, out = row[0], int(row[1]), int(row[2])
                self.ledger.record(self.provider, self.model, inp, out, cached=True)
                return LLMResult(
                    provider=self.provider,
                    model=self.model,
                    text=text,
                    input_tokens=inp,
                    output_tokens=out,
                    cached=True,
                )

        last_err: Exception | None = None
        for attempt in range(max_retries):
            elapsed = time.monotonic() - self._last_call_ts
            if elapsed < self.min_interval_sec:
                time.sleep(self.min_interval_sec - elapsed)
            self._last_call_ts = time.monotonic()
            try:
                if self.provider == "gemini":
                    res = self._call_gemini(system_prompt, user_prompt)
                else:
                    res = self._call_openai_compat(system_prompt, user_prompt)
                with sqlite3.connect(self.cache_db) as conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO llm_cache VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            cache_key,
                            res.provider,
                            res.model,
                            res.text,
                            res.input_tokens,
                            res.output_tokens,
                            time.time(),
                        ),
                    )
                self.ledger.record(
                    res.provider, res.model, res.input_tokens, res.output_tokens, cached=False
                )
                return res
            except urllib.error.HTTPError as exc:
                last_err = exc
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                wait_s = float(retry_after) if (retry_after and retry_after.isdigit()) else min(60.0, (2.0**attempt) * 2.5)
                if exc.code == 429 and self.provider == "gemini" and self.model == "gemini-2.5-flash" and attempt >= 1:
                    # Switch to higher-RPD free-tier Gemini Flash-Lite if Flash quota is exhausted
                    self.model = "gemini-2.5-flash-lite"
                    time.sleep(2.0)
                    continue
                if exc.code in (429, 500, 502, 503, 504):
                    time.sleep(wait_s)
                else:
                    raise
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                time.sleep(min(60.0, (2.0**attempt) * 2.0))
        raise RuntimeError(f"LLM call failed after {max_retries} retries: {last_err}")

    def _call_gemini(self, system_prompt: str, user_prompt: str) -> LLMResult:
        try:
            from google import genai
            from google.genai import types

            client = genai.Client(api_key=self.api_key)
            resp = client.models.generate_content(
                model=self.model,
                contents=user_prompt,
                config=types.GenerateContentConfig(
                    system_instruction=system_prompt,
                    response_mime_type="application/json",
                    temperature=0.1,
                ),
            )
            um = getattr(resp, "usage_metadata", None)
            inp = int(getattr(um, "prompt_token_count", 0) or 0)
            out = int(getattr(um, "candidates_token_count", 0) or 0)
            return LLMResult(
                provider="gemini",
                model=self.model,
                text=resp.text or "{}",
                input_tokens=inp,
                output_tokens=out,
            )
        except ImportError:
            # Fallback to Gemini REST endpoint without requiring extra package
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{self.model}:generateContent?key={self.api_key}"
            )
            body = json.dumps(
                {
                    "system_instruction": {"parts": [{"text": system_prompt}]},
                    "contents": [{"parts": [{"text": user_prompt}]}],
                    "generationConfig": {
                        "responseMimeType": "application/json",
                        "temperature": 0.1,
                    },
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                url, data=body, headers={"Content-Type": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=60) as r:
                data = json.loads(r.read().decode("utf-8"))
            text = data["candidates"][0]["content"]["parts"][0]["text"]
            um = data.get("usageMetadata", {})
            return LLMResult(
                provider="gemini",
                model=self.model,
                text=text,
                input_tokens=int(um.get("promptTokenCount", 0)),
                output_tokens=int(um.get("candidatesTokenCount", 0)),
            )

    def _call_openai_compat(self, system_prompt: str, user_prompt: str) -> LLMResult:
        assert self.base_url is not None
        body = json.dumps(
            {
                "model": self.model,
                "temperature": 0.1,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            self.base_url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
        )
        with urllib.request.urlopen(req, timeout=60) as r:
            data = json.loads(r.read().decode("utf-8"))
        text = data["choices"][0]["message"]["content"]
        usage = data.get("usage", {})
        return LLMResult(
            provider=self.provider,
            model=self.model,
            text=text,
            input_tokens=int(usage.get("prompt_tokens", 0)),
            output_tokens=int(usage.get("completion_tokens", 0)),
        )
