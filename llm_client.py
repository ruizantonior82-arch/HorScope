# -*- coding: utf-8 -*-
"""
Horizon Scanner Toolkit - Unified Cloud LLM Client (Groq, Gemini, Hugging Face)
With Pre-Flight Token Budgets, Rate-Limit Handling, Truncation Detection & Usage Tracking
"""

import json
import os
import re
import threading
import time

import requests

PROVIDER_MODELS = {
    "Groq": [
        "openai/gpt-oss-120b",
        "openai/gpt-oss-20b",
        "qwen/qwen3.8-27b",
    ],
    "Gemini": [
        "gemini-helium",
        "gemini-4-neon",
        "gemini-4-carbon",
        "gemini-3.5-flash-lite",
    ],
    "HuggingFace": [
        "meta-llama/Llama-3.3-70B-Instruct",
        "Qwen/Qwen2.5-72B-Instruct",
        "openai/gpt-oss-120b",
    ],
}

MODEL_CONTEXT_LIMITS = {
    "openai/gpt-oss-120b": 131072,
    "openai/gpt-oss-20b": 131072,
    "qwen/qwen3.8-27b": 131072,
    "gemini-helium": 1048576,
    "gemini-4-neon": 1048576,
    "gemini-4-carbon": 1048576,
    "gemini-3.5-flash-lite": 1048576,
    "meta-llama/Llama-3.3-70B-Instruct": 131072,
    "Qwen/Qwen2.5-72B-Instruct": 131072,
}

DEFAULT_MODEL_CONTEXT_LIMIT = 65536

GROQ_WEB_SEARCH_MODELS = {
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
}

ENV_KEY_MAP = {
    "Groq": "GROQ_API_KEY",
    "Gemini": "GEMINI_API_KEY",
    "HuggingFace": "HF_TOKEN",
}

DEFAULT_LLM_CONFIG = {
    "groq_api_key": "",
    "gemini_api_key": "",
    "hf_api_key": "",
    "fast_provider": "Groq",
    "fast_model": "openai/gpt-oss-20b",
    "reasoning_provider": "Groq",
    "reasoning_model": "openai/gpt-oss-120b",
    "web_provider": "Groq",
    "web_model": "openai/gpt-oss-120b",
    "max_input_tokens_per_call": 24000,
    "rate_limit_max_retries": 3,
    "rate_limit_max_wait_sec": 65,
}

HARD_QUOTA_PATTERNS = (
    "tokens per day",
    "requests per day",
    "tpd",
    "rpd",
    "daily limit",
    "insufficient_quota",
    "exceeded your current quota",
    "quota exceeded",
    "billing",
    "credit balance",
    "out of credits",
    "payment required",
)

CONTEXT_LIMIT_PATTERNS = (
    "context_length_exceeded",
    "maximum context length",
    "request too large",
    "payload too large",
    "too many tokens",
    "exceeds the maximum number of tokens",
    "input token count exceeds",
)

RETRY_SECONDS_RE = re.compile(
    r"(?:try again in|retry in|retry after)\s*(\d+(?:\.\d+)?)\s*(ms|s|sec|seconds|m|min)?",
    re.IGNORECASE,
)


class TokenQuotaExhaustedError(RuntimeError):
    """Raised when a provider exhausts its token quota, credits, or rate-limit retries."""

    def __init__(self, provider, model, message):
        self.provider = provider
        self.model = model
        self.reason = message
        super().__init__(f"[{provider} / {model}] Token or quota limit reached: {message}")


class ContextBudgetExceededError(ValueError):
    """Raised before or during a request when input tokens exceed the allowed budget."""

    def __init__(self, provider, model, estimated_tokens, limit_tokens, detail=""):
        self.provider = provider
        self.model = model
        self.estimated_tokens = int(estimated_tokens)
        self.limit_tokens = int(limit_tokens)
        msg = (
            f"[{provider} / {model}] Input exceeds token budget "
            f"(~{self.estimated_tokens:,} tokens > limit {self.limit_tokens:,})."
        )
        if detail:
            msg += f" {detail}"
        super().__init__(msg)


class OutputTruncatedError(RuntimeError):
    """Raised when a model terminates generation due to max output token limits."""

    def __init__(self, provider, model, finish_reason):
        self.provider = provider
        self.model = model
        self.finish_reason = finish_reason
        super().__init__(
            f"[{provider} / {model}] Output truncated due to token limit (finish_reason={finish_reason}). "
            f"Reduce batch size, number of rows, or context chunks and retry."
        )


# ==========================================
# SESSION TOKEN LEDGER
# ==========================================
_USAGE_LOCK = threading.Lock()
SESSION_TOKEN_USAGE = {
    "calls": 0,
    "input_tokens": 0,
    "output_tokens": 0,
    "total_tokens": 0,
    "by_provider": {},
}


def record_token_usage(provider, model, input_tokens=0, output_tokens=0):
    inp = max(0, int(input_tokens or 0))
    out = max(0, int(output_tokens or 0))
    tot = inp + out
    with _USAGE_LOCK:
        SESSION_TOKEN_USAGE["calls"] += 1
        SESSION_TOKEN_USAGE["input_tokens"] += inp
        SESSION_TOKEN_USAGE["output_tokens"] += out
        SESSION_TOKEN_USAGE["total_tokens"] += tot
        prov_bucket = SESSION_TOKEN_USAGE["by_provider"].setdefault(
            provider,
            {"calls": 0, "input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "last_model": model},
        )
        prov_bucket["calls"] += 1
        prov_bucket["input_tokens"] += inp
        prov_bucket["output_tokens"] += out
        prov_bucket["total_tokens"] += tot
        prov_bucket["last_model"] = model


def get_session_token_usage():
    with _USAGE_LOCK:
        return json.loads(json.dumps(SESSION_TOKEN_USAGE))


def reset_session_token_usage():
    with _USAGE_LOCK:
        SESSION_TOKEN_USAGE["calls"] = 0
        SESSION_TOKEN_USAGE["input_tokens"] = 0
        SESSION_TOKEN_USAGE["output_tokens"] = 0
        SESSION_TOKEN_USAGE["total_tokens"] = 0
        SESSION_TOKEN_USAGE["by_provider"] = {}


# ==========================================
# TOKEN ESTIMATION & BUDGET GUARD
# ==========================================
def estimate_tokens(text):
    if not text:
        return 0
    return max(1, int(len(str(text)) / 3.5) + 1)


def get_model_context_limit(model):
    return int(MODEL_CONTEXT_LIMITS.get(model, DEFAULT_MODEL_CONTEXT_LIMIT))


def check_context_budget(
    provider,
    model,
    prompt,
    system_prompt="",
    reserved_output_tokens=2048,
    max_input_tokens=None,
):
    cfg = load_llm_config()
    model_limit = get_model_context_limit(model)
    configured_cap = int(
        max_input_tokens
        if max_input_tokens is not None
        else cfg.get("max_input_tokens_per_call", DEFAULT_LLM_CONFIG["max_input_tokens_per_call"])
    )
    effective_limit = min(model_limit - int(reserved_output_tokens), configured_cap)
    effective_limit = max(1024, effective_limit)

    est = estimate_tokens(system_prompt) + estimate_tokens(prompt)
    if est > effective_limit:
        raise ContextBudgetExceededError(
            provider=provider,
            model=model,
            estimated_tokens=est,
            limit_tokens=effective_limit,
            detail="Narrow the scan to a curated shortlist, reduce batch/row count, or raise 'Max Input Tokens / Call' in Cloud AI Settings.",
        )
    return est


def _extract_status_code(exc):
    for attr in ("status_code", "code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int):
            return val
    resp = getattr(exc, "response", None)
    if resp is not None:
        sc = getattr(resp, "status_code", None)
        if isinstance(sc, int):
            return sc
    return None


def _extract_retry_after_seconds(exc):
    resp = getattr(exc, "response", None)
    if resp is not None:
        headers = getattr(resp, "headers", None) or {}
        for hkey in ("retry-after", "Retry-After", "x-ratelimit-reset-tokens", "x-ratelimit-reset-requests"):
            raw = headers.get(hkey)
            if raw:
                raw_str = str(raw).strip().lower()
                try:
                    return float(raw_str)
                except ValueError:
                    m = re.match(r"^(\d+(?:\.\d+)?)(ms|s|m)$", raw_str)
                    if m:
                        num = float(m.group(1))
                        unit = m.group(2)
                        if unit == "ms":
                            return max(0.5, num / 1000.0)
                        if unit == "m":
                            return num * 60.0
                        return num

    m = RETRY_SECONDS_RE.search(str(exc))
    if m:
        num = float(m.group(1))
        unit = (m.group(2) or "s").lower()
        if unit == "ms":
            return max(0.5, num / 1000.0)
        if unit in ("m", "min"):
            return num * 60.0
        return num
    return None


def _interruptible_sleep(seconds, stop_event=None):
    deadline = time.monotonic() + max(0.0, float(seconds))
    while time.monotonic() < deadline:
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError("Process stopped by user during rate-limit wait.")
        time.sleep(min(0.5, max(0.05, deadline - time.monotonic())))


def execute_with_token_guard(
    provider,
    model,
    call_fn,
    stop_event=None,
    log_callback=None,
):
    """
    Executes a cloud LLM call with explicit handling for:
    - Hard quota / daily token / billing exhaustion -> TokenQuotaExhaustedError
    - Context length / payload too large errors -> ContextBudgetExceededError
    - Transient TPM / RPM 429 rate limits -> interruptible Retry-After wait and retry
    """
    cfg = load_llm_config()
    max_retries = max(0, int(cfg.get("rate_limit_max_retries", 3)))
    max_wait_sec = max(5, int(cfg.get("rate_limit_max_wait_sec", 65)))

    for attempt in range(max_retries + 1):
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError("Process stopped by user.")
        try:
            return call_fn()
        except (TokenQuotaExhaustedError, ContextBudgetExceededError, OutputTruncatedError, InterruptedError):
            raise
        except Exception as exc:
            err_text = str(exc)
            err_lower = err_text.lower()
            status = _extract_status_code(exc)

            if status == 413 or any(p in err_lower for p in CONTEXT_LIMIT_PATTERNS):
                raise ContextBudgetExceededError(
                    provider=provider,
                    model=model,
                    estimated_tokens=0,
                    limit_tokens=get_model_context_limit(model),
                    detail=err_text[:400],
                ) from exc

            if status == 402 or any(p in err_lower for p in HARD_QUOTA_PATTERNS):
                raise TokenQuotaExhaustedError(provider, model, err_text[:450]) from exc

            is_rate_limit = (
                status == 429
                or "rate limit" in err_lower
                or "rate_limit" in err_lower
                or "resource_exhausted" in err_lower
                or "too many requests" in err_lower
            )

            if not is_rate_limit:
                raise

            if attempt >= max_retries:
                raise TokenQuotaExhaustedError(
                    provider,
                    model,
                    f"Rate limit persisted after {max_retries} retries: {err_text[:350]}",
                ) from exc

            retry_after = _extract_retry_after_seconds(exc)
            wait_sec = retry_after if retry_after is not None else min(max_wait_sec, 4.0 * (2 ** attempt))

            if wait_sec > max_wait_sec:
                raise TokenQuotaExhaustedError(
                    provider,
                    model,
                    f"Provider requested {wait_sec:.0f}s wait (exceeds configured max {max_wait_sec}s): {err_text[:300]}",
                ) from exc

            if log_callback:
                log_callback(
                    f"⏳ [{provider} / {model}] Rate limit hit (attempt {attempt + 1}/{max_retries}). "
                    f"Waiting {wait_sec:.1f}s before retrying..."
                )
            _interruptible_sleep(wait_sec, stop_event=stop_event)


# ==========================================
# CONFIGURATION & CLIENT FACTORIES
# ==========================================
def get_llm_config_path():
    exec_dir = os.path.dirname(os.path.abspath(__file__))
    data_dir = os.path.join(exec_dir, "data")
    if not os.path.exists(data_dir):
        os.makedirs(data_dir)
    return os.path.join(data_dir, "llm_config.json")


def load_llm_config():
    cfg = dict(DEFAULT_LLM_CONFIG)
    path = get_llm_config_path()
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            saved = json.load(f)
        for k, v in saved.items():
            cfg[k] = v
    return cfg


def save_llm_config(config_dict):
    path = get_llm_config_path()
    merged = load_llm_config()
    merged.update(config_dict)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(merged, f, indent=4)
    return merged


def resolve_api_key(provider, explicit_key=None):
    if explicit_key and explicit_key.strip():
        return explicit_key.strip()

    cfg = load_llm_config()
    cfg_field = {
        "Groq": "groq_api_key",
        "Gemini": "gemini_api_key",
        "HuggingFace": "hf_api_key",
    }.get(provider)

    if cfg_field is None:
        raise ValueError(f"Unsupported LLM provider: '{provider}'. Choose Groq, Gemini, or HuggingFace.")

    key = (cfg.get(cfg_field) or "").strip()
    if key:
        return key

    env_var = ENV_KEY_MAP[provider]
    env_val = (os.environ.get(env_var) or "").strip()
    if provider == "Gemini" and not env_val:
        env_val = (os.environ.get("GOOGLE_API_KEY") or "").strip()

    if not env_val:
        raise ValueError(
            f"Missing API key for {provider}. Set {env_var} or save your key in Cloud AI Settings."
        )
    return env_val


def _groq_client(api_key):
    from groq import Groq

    return Groq(api_key=api_key)


def _gemini_client(api_key):
    from google import genai

    return genai.Client(api_key=api_key)


class _HTTPAPIError(RuntimeError):
    def __init__(self, status_code, message, response=None):
        self.status_code = status_code
        self.response = response
        super().__init__(message)


def _hf_chat_request(api_key, payload, timeout=180):
    url = "https://router.huggingface.co/v1/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    resp = requests.post(url, headers=headers, json=payload, timeout=timeout)
    if resp.status_code != 200:
        raise _HTTPAPIError(
            resp.status_code,
            f"HuggingFace Router HTTP {resp.status_code}: {resp.text[:500]}",
            response=resp,
        )
    return resp.json()


def _record_openai_usage(provider, model, usage_obj, est_input_tokens=0, output_text=""):
    if usage_obj is not None:
        inp = getattr(usage_obj, "prompt_tokens", None)
        out = getattr(usage_obj, "completion_tokens", None)
        if inp is None and isinstance(usage_obj, dict):
            inp = usage_obj.get("prompt_tokens")
            out = usage_obj.get("completion_tokens")
        if inp is not None or out is not None:
            record_token_usage(provider, model, inp or 0, out or 0)
            return
    record_token_usage(provider, model, est_input_tokens, estimate_tokens(output_text))


def _record_gemini_usage(model, resp, est_input_tokens=0, output_text=""):
    umeta = getattr(resp, "usage_metadata", None)
    if umeta is not None:
        inp = getattr(umeta, "prompt_token_count", None) or 0
        out = getattr(umeta, "candidates_token_count", None) or 0
        if inp or out:
            record_token_usage("Gemini", model, inp, out)
            return
    record_token_usage("Gemini", model, est_input_tokens, estimate_tokens(output_text))


def _check_gemini_truncation(model, resp):
    if resp.candidates:
        fr = getattr(resp.candidates[0], "finish_reason", None)
        if fr is not None and "MAX_TOKENS" in str(fr).upper():
            raise OutputTruncatedError("Gemini", model, str(fr))


# ==========================================
# UNIFIED GENERATION ENTRY POINTS
# ==========================================
def generate_text(
    provider,
    model,
    prompt,
    system_prompt="",
    temperature=0.2,
    api_key=None,
    max_output_tokens=None,
    max_input_tokens=None,
    stop_event=None,
    log_callback=None,
):
    key = resolve_api_key(provider, api_key)
    est_in = check_context_budget(
        provider=provider,
        model=model,
        prompt=prompt,
        system_prompt=system_prompt,
        reserved_output_tokens=max_output_tokens or 2048,
        max_input_tokens=max_input_tokens,
    )

    if provider == "Groq":
        def _call():
            client = _groq_client(key)
            messages = []
            if system_prompt:
                messages.append({"role": "system", "content": system_prompt})
            messages.append({"role": "user", "content": prompt})
            kwargs = {"model": model, "temperature": temperature, "messages": messages}
            if max_output_tokens is not None:
                kwargs["max_tokens"] = int(max_output_tokens)
            resp = client.chat.completions.create(**kwargs)
            choice = resp.choices[0]
            content = choice.message.content
            _record_openai_usage("Groq", model, getattr(resp, "usage", None), est_in, content or "")
            if choice.finish_reason == "length":
                raise OutputTruncatedError("Groq", model, choice.finish_reason)
            if not content:
                raise ValueError(f"Groq model '{model}' returned empty content.")
            return content

        return execute_with_token_guard("Groq", model, _call, stop_event=stop_event, log_callback=log_callback)

    if provider == "Gemini":
        def _call():
            from google.genai import types

            client = _gemini_client(key)
            cfg_kwargs = {"system_instruction": system_prompt if system_prompt else None}
            if max_output_tokens is not None:
                cfg_kwargs["max_output_tokens"] = int(max_output_tokens)
            resp = client.models.generate_content(
                model=model,
                contents=prompt,
                config=types.GenerateContentConfig(**cfg_kwargs),
            )
            _record_gemini_usage(model, resp, est_in, resp.text or "")
            _check_gemini_truncation(model, resp)
            if not resp.text:
                raise ValueError(f"Gemini model '{model}' returned empty text.")
            return resp.text

        return execute_with_token_guard("Gemini", model, _call, stop_event=stop_event, log_callback=log_callback)

    if provider == "HuggingFace":
        def _call():
            messages = []
            if system_prompt:
                messages.append({"role": "system", "content": system_prompt})
            messages.append({"role": "user", "content": prompt})
            payload = {"model": model, "messages": messages, "temperature": temperature}
            if max_output_tokens is not None:
                payload["max_tokens"] = int(max_output_tokens)
            data = _hf_chat_request(key, payload)
            choice = data["choices"][0]
            content = choice["message"].get("content") or ""
            _record_openai_usage("HuggingFace", model, data.get("usage"), est_in, content)
            if choice.get("finish_reason") == "length":
                raise OutputTruncatedError("HuggingFace", model, "length")
            if not content:
                raise ValueError(f"HuggingFace model '{model}' returned empty content.")
            return content

        return execute_with_token_guard(
            "HuggingFace", model, _call, stop_event=stop_event, log_callback=log_callback
        )

    raise ValueError(f"Unsupported LLM provider: '{provider}'.")


def generate_json(
    provider,
    model,
    prompt,
    schema,
    schema_name="structured_output",
    system_prompt="",
    temperature=0.0,
    api_key=None,
    max_output_tokens=None,
    max_input_tokens=None,
    stop_event=None,
    log_callback=None,
):
    key = resolve_api_key(provider, api_key)
    est_in = check_context_budget(
        provider=provider,
        model=model,
        prompt=prompt,
        system_prompt=system_prompt,
        reserved_output_tokens=max_output_tokens or 2048,
        max_input_tokens=max_input_tokens,
    )

    if provider == "Groq":
        def _call():
            client = _groq_client(key)
            messages = []
            if system_prompt:
                messages.append({"role": "system", "content": system_prompt})
            messages.append({"role": "user", "content": prompt})
            kwargs = {
                "model": model,
                "temperature": temperature,
                "messages": messages,
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {
                        "name": schema_name,
                        "strict": True,
                        "schema": schema,
                    },
                },
            }
            if max_output_tokens is not None:
                kwargs["max_tokens"] = int(max_output_tokens)
            resp = client.chat.completions.create(**kwargs)
            choice = resp.choices[0]
            raw = choice.message.content
            _record_openai_usage("Groq", model, getattr(resp, "usage", None), est_in, raw or "")
            if choice.finish_reason == "length":
                raise OutputTruncatedError("Groq", model, choice.finish_reason)
            if not raw:
                raise ValueError(f"Groq model '{model}' returned empty JSON output.")
            return json.loads(raw)

        return execute_with_token_guard("Groq", model, _call, stop_event=stop_event, log_callback=log_callback)

    if provider == "Gemini":
        def _call():
            from google.genai import types

            client = _gemini_client(key)
            cfg_kwargs = {
                "system_instruction": system_prompt if system_prompt else None,
                "response_mime_type": "application/json",
                "response_json_schema": schema,
            }
            if max_output_tokens is not None:
                cfg_kwargs["max_output_tokens"] = int(max_output_tokens)
            resp = client.models.generate_content(
                model=model,
                contents=prompt,
                config=types.GenerateContentConfig(**cfg_kwargs),
            )
            _record_gemini_usage(model, resp, est_in, resp.text or "")
            _check_gemini_truncation(model, resp)
            if not resp.text:
                raise ValueError(f"Gemini model '{model}' returned empty JSON output.")
            return json.loads(resp.text)

        return execute_with_token_guard("Gemini", model, _call, stop_event=stop_event, log_callback=log_callback)

    if provider == "HuggingFace":
        def _call():
            messages = []
            if system_prompt:
                messages.append({"role": "system", "content": system_prompt})
            messages.append({"role": "user", "content": prompt})
            payload = {
                "model": model,
                "messages": messages,
                "temperature": temperature,
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {
                        "name": schema_name,
                        "strict": True,
                        "schema": schema,
                    },
                },
            }
            if max_output_tokens is not None:
                payload["max_tokens"] = int(max_output_tokens)
            data = _hf_chat_request(key, payload)
            choice = data["choices"][0]
            raw = choice["message"].get("content") or ""
            _record_openai_usage("HuggingFace", model, data.get("usage"), est_in, raw)
            if choice.get("finish_reason") == "length":
                raise OutputTruncatedError("HuggingFace", model, "length")
            if not raw:
                raise ValueError(f"HuggingFace model '{model}' returned empty JSON output.")
            return json.loads(raw)

        return execute_with_token_guard(
            "HuggingFace", model, _call, stop_event=stop_event, log_callback=log_callback
        )

    raise ValueError(f"Unsupported LLM provider: '{provider}'.")


def web_search(
    provider,
    model,
    prompt,
    system_prompt="",
    temperature=0.1,
    api_key=None,
    max_input_tokens=None,
    stop_event=None,
    log_callback=None,
):
    key = resolve_api_key(provider, api_key)
    est_in = check_context_budget(
        provider=provider,
        model=model,
        prompt=prompt,
        system_prompt=system_prompt,
        reserved_output_tokens=2048,
        max_input_tokens=max_input_tokens,
    )

    if provider == "Groq":
        if model not in GROQ_WEB_SEARCH_MODELS:
            raise ValueError(
                f"Groq model '{model}' does not support browser_search. "
                f"Select one of: {', '.join(sorted(GROQ_WEB_SEARCH_MODELS))}."
            )

        def _call():
            client = _groq_client(key)
            messages = []
            if system_prompt:
                messages.append({"role": "system", "content": system_prompt})
            messages.append({"role": "user", "content": prompt})
            resp = client.chat.completions.create(
                model=model,
                temperature=temperature,
                messages=messages,
                tools=[{"type": "browser_search"}],
            )
            choice = resp.choices[0]
            msg = choice.message
            text = msg.content or ""
            _record_openai_usage("Groq", model, getattr(resp, "usage", None), est_in, text)
            if choice.finish_reason == "length":
                raise OutputTruncatedError("Groq", model, choice.finish_reason)
            if not text.strip():
                raise ValueError(f"Groq browser_search ({model}) returned empty output.")

            sources = []
            executed_tools = getattr(msg, "executed_tools", None) or []
            for tool_call in executed_tools:
                search_results = getattr(tool_call, "search_results", None)
                results_list = getattr(search_results, "results", None) if search_results else None
                if results_list:
                    for r in results_list:
                        url = getattr(r, "url", "") or ""
                        title = getattr(r, "title", "") or ""
                        if url:
                            sources.append({"title": title, "url": url})
            return {"text": text, "sources": sources}

        return execute_with_token_guard("Groq", model, _call, stop_event=stop_event, log_callback=log_callback)

    if provider == "Gemini":
        def _call():
            from google.genai import types

            client = _gemini_client(key)
            config = types.GenerateContentConfig(
                system_instruction=system_prompt if system_prompt else None,
                tools=[types.Tool(google_search=types.GoogleSearch())],
            )
            resp = client.models.generate_content(
                model=model,
                contents=prompt,
                config=config,
            )
            text = resp.text or ""
            _record_gemini_usage(model, resp, est_in, text)
            _check_gemini_truncation(model, resp)
            if not text.strip():
                raise ValueError(f"Gemini Google Search ({model}) returned empty output.")

            sources = []
            if resp.candidates:
                gmeta = getattr(resp.candidates[0], "grounding_metadata", None)
                chunks = getattr(gmeta, "grounding_chunks", None) if gmeta else None
                if chunks:
                    for ch in chunks:
                        web_info = getattr(ch, "web", None)
                        if web_info and getattr(web_info, "uri", None):
                            sources.append(
                                {
                                    "title": getattr(web_info, "title", "") or "",
                                    "url": web_info.uri,
                                }
                            )
            return {"text": text, "sources": sources}

        return execute_with_token_guard("Gemini", model, _call, stop_event=stop_event, log_callback=log_callback)

    raise ValueError(
        f"Provider '{provider}' does not offer native web search. Select Groq (gpt-oss) or Gemini."
    )
