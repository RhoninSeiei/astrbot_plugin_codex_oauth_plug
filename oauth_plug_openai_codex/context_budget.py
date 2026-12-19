# SPDX-License-Identifier: AGPL-3.0-only
# Adapted from AstrBot context_budget.py, revision 9cf5316.
"""Independent Codex request budgets, offline estimates and whole-turn guards."""

import asyncio
import base64
import copy
import hashlib
import json
import math
import os
import tempfile
import threading
import weakref
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_TOKENIZER_CACHE_KEY = "fb374d419588a4632f3f557e76b4b70aebbca790"
_TOKENIZER_SHA256 = "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d"
_TOKENIZER_MAX_BYTES = 8 * 1024 * 1024


@dataclass
class _TokenizerEntry:
    key: tuple[str, int, int, str]
    encoding: Any


_tokenizer_cache: _TokenizerEntry | None = None
_TOKENIZER_LOCK = threading.Lock()
_active_tokenizer: ContextVar[Any] = ContextVar(
    "codex_oauth_plugin_context_tokenizer", default=None
)


def _load_offline_tokenizer(path: Path, key: tuple[str, int, int, str]) -> _TokenizerEntry:
    """Load the optional approximation once, only from a verified local asset.

    Args:
        path: Existing tiktoken cache asset.
        key: Path and file identity used to coalesce concurrent initialization.

    Returns:
        One cache entry, with no encoding for missing or corrupt assets.
    """
    global _tokenizer_cache
    with _TOKENIZER_LOCK:
        cached = _tokenizer_cache
        if cached is not None and cached.key == key:
            return cached
        encoding = None
        try:
            data = path.read_bytes() if key[2] <= _TOKENIZER_MAX_BYTES else b""
            if data and hashlib.sha256(data).hexdigest() == _TOKENIZER_SHA256:
                # A touched or relocated asset with identical verified bytes can
                # keep its encoding without building a second rank table.
                if cached is not None and cached.key[3] == key[3] and cached.encoding is not None:
                    cached.key = key
                    return cached
                import tiktoken

                # Static o200k_base pattern and special IDs from tiktoken's
                # openai_public.py; never invoke its remote-loading factory.
                pattern = "|".join(
                    [
                        r"[^\r\n\p{L}\p{N}]?[\p{Lu}\p{Lt}\p{Lm}\p{Lo}\p{M}]*[\p{Ll}\p{Lm}\p{Lo}\p{M}]+(?i:'s|'t|'re|'ve|'m|'ll|'d)?",
                        r"[^\r\n\p{L}\p{N}]?[\p{Lu}\p{Lt}\p{Lm}\p{Lo}\p{M}]+[\p{Ll}\p{Lm}\p{Lo}\p{M}]*(?i:'s|'t|'re|'ve|'m|'ll|'d)?",
                        r"\p{N}{1,3}",
                        r" ?[^\s\p{L}\p{N}]+[\r\n/]*",
                        r"\s*[\r\n]+",
                        r"\s+(?!\S)",
                        r"\s+",
                    ]
                )
                ranks = {
                    base64.b64decode(token): int(rank)
                    for token, rank in (
                        line.split() for line in data.splitlines() if line
                    )
                }
                encoding = tiktoken.Encoding(
                    name="codex_oauth_plugin_o200k_base_offline",
                    pat_str=pattern,
                    mergeable_ranks=ranks,
                    special_tokens={"<|endoftext|>": 199999, "<|endofprompt|>": 200018},
                )
        except (ImportError, OSError, ValueError):
            pass
        _tokenizer_cache = _TokenizerEntry(key, encoding)
        return _tokenizer_cache


def release_tokenizer() -> None:
    """Drop the offline cache after the last owning plugin has shut down."""
    global _tokenizer_cache
    with _TOKENIZER_LOCK:
        _tokenizer_cache = None


class ContextBudgetExceeded(ValueError):
    """The protected request content cannot fit the model's input budget."""


@dataclass(frozen=True)
class ContextBudget:
    """Effective limits for one provider request, without changing configuration."""

    model: str
    context_window: int
    input_budget: int
    compression_threshold: float
    output_reserve: int
    safety_margin: int = 0
    enforce_input_limit: bool = True

    @property
    def compression_trigger_tokens(self) -> int:
        """Return the proactive compression trigger in input tokens."""
        return round(self.input_budget * self.compression_threshold)


async def resolve_context_budget(
    provider: Any,
    *,
    model: str | None = None,
) -> ContextBudget:
    """Resolve a finite budget for an effective model without mutating a provider.

    Args:
        provider: The provider selected for this request.
        model: A request-local model override.

    Returns:
        Immutable effective window, input allowance, and compression trigger.

    Raises:
        RuntimeError: If the OAuth provider is closed.
        ContextBudgetExceeded: If output reservation leaves no input allowance.
    """
    model = str(model or provider.get_model())
    if getattr(provider, "_oauth_media_closed", False):
        raise RuntimeError("OAuth provider is closed")
    # A core runner may write an auto-derived value back into provider_config.
    # Prefer the plugin's original budget-only snapshot, and keep a request-local
    # copy so account metadata awaits cannot change this request's policy.
    settings = getattr(provider, "_oauth_context_config", None)
    if not isinstance(settings, dict):
        settings = getattr(provider, "provider_config", {})
    if not isinstance(settings, dict):
        settings = {}
    keys = ("max_context_tokens", "max_tokens", "max_completion_tokens", "max_output_tokens", "custom_extra_body")
    config = copy.deepcopy({key: settings[key] for key in keys if key in settings})
    configured = config.get("max_context_tokens")
    explicit = type(configured) is int and configured > 0
    cache_dir = os.environ.get(
        "TIKTOKEN_CACHE_DIR",
        os.environ.get(
            "DATA_GYM_CACHE_DIR", str(Path(tempfile.gettempdir()) / "data-gym-cache")
        ),
    )
    entry = None
    if cache_dir:
        path = Path(cache_dir) / _TOKENIZER_CACHE_KEY
        try:
            stat = path.stat()
            key = (str(path), stat.st_mtime_ns, stat.st_size, _TOKENIZER_SHA256)
            entry = _tokenizer_cache
            if entry is None or entry.key != key:
                entry = await asyncio.to_thread(_load_offline_tokenizer, path, key)
        except OSError:
            entry = None
    # Copied task contexts must not keep retired encoding tables alive.
    _active_tokenizer.set(weakref.ref(entry) if entry is not None else None)

    metadata = {}
    query = getattr(provider, "get_model_context_metadata", None)
    if callable(query):
        try:
            candidate = await query(model)
            if isinstance(candidate, dict):
                metadata = {
                    key: candidate[key]
                    for key in ("context_window", "max_context_window")
                    if type(candidate.get(key)) is int
                    and 1024 <= candidate[key] <= 10_000_000
                }
        except Exception:
            # Directory failure changes neither config nor known conservative
            # limits. Cancellation is a BaseException and remains observable.
            pass
    if getattr(provider, "_oauth_media_closed", False):
        raise RuntimeError("OAuth provider is closed")
    known_window = 128000
    for prefix, limit in (
        ("gpt-6.2-sol", 500000), ("gpt-6.2-astra", 272000),
        ("gpt-6.1-sol", 500000), ("gpt-6.1-terra", 500000),
        ("gpt-6-luna", 272000), ("gpt-6-astra", 272000), ("gpt-6-sol", 272000),
    ):
        if model == prefix or model.startswith(prefix + "-"):
            known_window = limit
            break
    advertised_window = metadata.get("context_window", known_window)
    maximum = metadata.get("max_context_window", advertised_window)
    window = (
        min(configured, maximum)
        if explicit
        else min(490000, advertised_window, maximum)
    )
    output_reserve = min(32768, window // 10)
    extra = config.get("custom_extra_body", {})
    for values in (config, extra if isinstance(extra, dict) else {}):
        for key in ("max_tokens", "max_completion_tokens", "max_output_tokens"):
            value = values.get(key)
            if type(value) is int and value > output_reserve:
                output_reserve = value
    safety_margin = min(8192, window // 100)
    input_budget = window - output_reserve - safety_margin
    if input_budget <= 0:
        raise ContextBudgetExceeded("OAuth context budget has no input allowance.")
    trigger = min(math.floor(window * 0.90), input_budget)
    return ContextBudget(
        model,
        window,
        input_budget,
        trigger / input_budget,
        output_reserve,
        safety_margin,
        True,
    )


def estimate_text_tokens(text: str) -> int:
    """Count with an offline approximation, or a conservative language estimate.

    Args:
        text: Literal text, excluding encoded binary media.

    Returns:
        Approximate input tokens, never reported backend usage or an exact GPT-6 count.
    """
    ref = _active_tokenizer.get()
    entry = ref() if ref is not None else None
    if entry is not None and entry.encoding is not None:
        return len(entry.encoding.encode(text, disallowed_special=()))
    if not text:
        return 0
    ascii_count = sum(ord(char) < 128 for char in text)
    emoji_count = sum(
        0x1F000 <= ord(char) <= 0x1FAFF or 0x2600 <= ord(char) <= 0x27BF
        for char in text
    )
    other_count = len(text) - ascii_count - emoji_count
    return math.ceil((ascii_count * 0.35 + other_count + emoji_count * 2) * 1.20) + 4


def estimate_context_tokens(params: Any) -> int:
    """Estimate the complete serialized input, treating media as media.

    Args:
        params: Responses request fields, a schema, or a nested content value.

    Returns:
        Conservative allowance including system text, schemas and media parts.
    """
    if isinstance(params, str):
        return estimate_text_tokens(params) + 2
    if isinstance(params, dict):
        media_type = params.get("type")
        media_key = None
        if isinstance(media_type, str) and media_type in {"input_image", "image_url"}:
            media_key = "image_url"
        elif isinstance(media_type, str) and media_type in {"input_audio", "audio_url"}:
            media_key = "input_audio" if "input_audio" in params else "audio_url"
        total = 2
        if media_key and media_key in params:
            total += 16384 if "image" in str(media_type) else 32768
        for key, value in params.items():
            if key == media_key:
                continue
            if key in {"tools", "text"}:
                # Schemas and JSON examples are text, even if they describe images.
                total += estimate_text_tokens(str(key)) + 3
                total += estimate_text_tokens(json.dumps(value, ensure_ascii=False))
                continue
            total += estimate_text_tokens(str(key)) + 3 + estimate_context_tokens(value)
        return total
    if isinstance(params, (list, tuple)):
        return 2 + sum(estimate_context_tokens(item) + 1 for item in params)
    return len(str(params)) + 1


def _tool_boundaries(items: list[Any]) -> dict[str, int]:
    """Return the last occurrence of each ID, pinning unmatched pairs to the end."""
    last = {}
    calls = set()
    results = set()
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind not in ("function_call", "function_call_output"):
            continue
        call_id = item.get("call_id")
        if not isinstance(call_id, str) or not call_id.strip():
            raise ContextBudgetExceeded("OAuth context budget exceeded by protected input.")
        (calls if kind == "function_call" else results).add(call_id)
        last[call_id] = max(index, last.get(call_id, -1))
        if item.get("role") in ("system", "developer"):
            # Protected items always remain on the retained side of a cut.
            last[call_id] = len(items)
    for call_id in calls ^ results:
        last[call_id] = len(items)
    return last


def trim_context_to_budget(
    params: dict[str, Any], budget: ContextBudget
) -> dict[str, Any]:
    """Remove only old whole turns when a final OAuth request exceeds its budget.

    Args:
        params: Final Responses request, including instructions and tools.
        budget: Limits resolved for this request's effective model.

    Returns:
        An independent request, with protected input unchanged.

    Raises:
        ContextBudgetExceeded: If system, schemas or the latest turn cannot fit.
    """
    items = params.get("input")
    if not isinstance(items, list):
        if estimate_context_tokens(params) <= budget.input_budget:
            return copy.deepcopy(params)
        raise ContextBudgetExceeded("OAuth context budget exceeded by protected input.")

    # List elements contribute independently. Charge the envelope once and
    # subtract one item at a time without rebuilding or serializing each suffix.
    costs = [estimate_context_tokens(item) + 1 for item in items]
    total = estimate_context_tokens({**params, "input": []}) + sum(costs)
    if total <= budget.input_budget:
        return copy.deepcopy(params)

    last = _tool_boundaries(items)
    protected = []
    seen_user = False
    blocked_through = -1
    for index, item in enumerate(items):
        role = item.get("role") if isinstance(item, dict) else None
        if role == "user":
            if seen_user and total <= budget.input_budget and index > blocked_through:
                return copy.deepcopy({**params, "input": protected + items[index:]})
            seen_user = True
        if role in ("system", "developer"):
            protected.append(item)
            continue
        if isinstance(item, dict) and item.get("type") in ("function_call", "function_call_output"):
            blocked_through = max(blocked_through, last[item["call_id"]])
        total -= costs[index]
    raise ContextBudgetExceeded("OAuth context budget exceeded by protected input.")
