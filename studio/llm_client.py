"""Pi configuration discovery and a dependency-free OpenAI-compatible client.

``mode="pi_auto"`` reuses the locally installed Pi agent configuration: the
provider/model/key are read at call time from ``settings.json``, ``models.json``
and ``auth.json`` under ``$PI_CODING_AGENT_DIR`` (default ``~/.pi/agent``).
``mode="custom_openai"`` uses a user-supplied base URL/model/key, with
``AUDIOBOOK_LLM_BASE_URL`` / ``AUDIOBOOK_LLM_MODEL`` / ``AUDIOBOOK_LLM_API_KEY``
as overrides.  Raw keys are never returned, logged or written into
``settings.json``; public dictionaries only expose ``has_key``/``has_api_key``.

HTTP uses :mod:`urllib.request` only and retries HTTP 429, TPM-style
rate-limit bodies and 5xx/transient failures with exponential backoff.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Callable
from urllib import error, request

LOGGER = logging.getLogger(__name__)

SETTINGS_FILENAME = "settings.json"
SECRET_FILENAME = "llm_secret.json"
AUTH_SCHEME = "Bearer"

DEFAULT_SETTINGS: dict[str, Any] = {
    "mode": "pi_auto",
    "provider": "",
    "model": "",
    "base_url": "",
    "has_api_key": False,
    "use_goal_review": True,
    "review_max_rounds": 3,
    "tts_batch_size": 3,
    "export_to_audiobookshelf": True,
}

MODES = {"pi_auto", "custom_openai"}
_RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504, 529}
_RATE_LIMIT_HINTS = (
    "tpm",
    "rate limit",
    "rate_limit",
    "ratelimit",
    "too many requests",
    "quota",
    "overloaded",
    "temporarily unavailable",
)
_EFFORT_MAX_TOKENS = {"off": 4096, "low": 4096, "medium": 8192, "high": 16384, "max": 32768}
_SECRET_FIELDS = {"api_key", "apiKey", "apikey", "key", "token", "has_api_key"}
_DEFAULT_TIMEOUT = 300.0
_DEFAULT_ATTEMPTS = 5
_DEFAULT_BACKOFF_BASE = 2.0
_DEFAULT_BACKOFF_CAP = 60.0


class LLMError(RuntimeError):
    """The model call failed in a way the caller cannot retry locally."""


class LLMConfigError(LLMError):
    """No usable provider/model/credential configuration was found."""


class LLMResponseError(LLMError):
    """The provider answered but did not return a JSON object."""


def pi_agent_dir() -> Path:
    override = os.environ.get("PI_CODING_AGENT_DIR")
    return Path(override).expanduser() if override else Path.home() / ".pi" / "agent"


def discover_pi_config(agent_dir: Path | str | None = None) -> dict[str, Any]:
    """Return the public Pi provider inventory, with keys reduced to ``has_key``."""
    agent = Path(agent_dir) if agent_dir is not None else pi_agent_dir()
    settings = _read_json(agent / "settings.json")
    models = _read_json(agent / "models.json")
    auth = _read_json(agent / "auth.json")

    providers: list[dict[str, Any]] = []
    for provider_id, entry in _provider_items(models.get("providers")):
        base_url = str(entry.get("baseUrl") or entry.get("base_url") or "").rstrip("/")
        models_list = [
            str(model.get("id") or model.get("name"))
            for model in entry.get("models") or []
            if isinstance(model, dict) and (model.get("id") or model.get("name"))
        ]
        providers.append(
            {
                "id": provider_id,
                "name": str(entry.get("name") or provider_id),
                "base_url": base_url,
                "has_key": _secret_present(_provider_key(entry, auth, provider_id)),
                "models": models_list,
            }
        )

    default_provider = _first_text(
        settings.get("provider"),
        settings.get("defaultProvider"),
        settings.get("default_provider"),
    )
    if default_provider not in {provider["id"] for provider in providers}:
        default_provider = providers[0]["id"] if providers else None

    default_model = _first_text(settings.get("model"), settings.get("defaultModel"), settings.get("default_model"))
    if not default_model:
        default_entry = next((provider for provider in providers if provider["id"] == default_provider), None)
        if default_entry and default_entry["models"]:
            default_model = default_entry["models"][0]

    return {
        "found": bool(providers) or (agent / "settings.json").is_file() or (agent / "auth.json").is_file(),
        "default_provider": default_provider,
        "default_model": default_model,
        "providers": providers,
    }


def load_settings(data_dir: Path | str) -> dict[str, Any]:
    """Load public settings; raw credentials are never part of the result."""
    data = Path(data_dir)
    stored = _read_json(data / SETTINGS_FILENAME)
    settings = dict(DEFAULT_SETTINGS)
    for key, value in stored.items():
        if key in _SECRET_FIELDS:
            continue
        settings[key] = value
    settings["mode"] = _normalize_mode(settings.get("mode"))

    pi = discover_pi_config()
    if settings["mode"] == "custom_openai":
        settings["has_api_key"] = bool(
            _custom_key(data) or os.environ.get("AUDIOBOOK_LLM_API_KEY")
        )
    else:
        provider_id = _first_text(settings.get("provider"), pi.get("default_provider"))
        provider = next((item for item in pi["providers"] if item["id"] == provider_id), None)
        settings["has_api_key"] = bool(provider and provider["has_key"])
    return settings


def save_settings(data_dir: Path | str, patch: dict[str, Any]) -> dict[str, Any]:
    """Persist a settings patch; a write-only ``api_key`` goes to a private file."""
    data = Path(data_dir)
    data.mkdir(parents=True, exist_ok=True)
    patch = dict(patch or {})

    if "api_key" in patch or "apiKey" in patch:
        api_key = patch.pop("api_key", None)
        if api_key is None:
            api_key = patch.pop("apiKey", None)
        _write_secret(data, str(api_key or ""))

    current = load_settings(data)
    for key, value in patch.items():
        if key in _SECRET_FIELDS:
            continue
        if key == "mode":
            if value not in MODES:
                raise ValueError(f"mode must be one of {sorted(MODES)}")
            current[key] = value
        elif key in {"review_max_rounds", "tts_batch_size"}:
            number = int(value)
            minimum = 0 if key == "review_max_rounds" else 1
            if number < minimum:
                raise ValueError(f"{key} must be >= {minimum}")
            current[key] = number
        elif key in {"use_goal_review", "export_to_audiobookshelf"}:
            current[key] = bool(value)
        elif key in {"provider", "model", "base_url"}:
            current[key] = str(value or "")
        elif not key.startswith("_"):
            current[key] = value

    _write_json(
        data / SETTINGS_FILENAME,
        {key: value for key, value in current.items() if key != "has_api_key"},
    )
    return load_settings(data)


class LLMClient:
    """One configured chat-completion client for either supported mode.

    ``request_fn`` and ``sleep`` are injection seams for offline tests:
    ``request_fn(url, headers, body, timeout) -> (status, headers, body)``.
    """

    def __init__(
        self,
        settings: dict[str, Any] | None,
        data_dir: Path | str | None = None,
        *,
        request_fn: Callable[..., tuple[int, Any, bytes]] | None = None,
        sleep: Callable[[float], None] | None = None,
        timeout: float = _DEFAULT_TIMEOUT,
        max_attempts: int = _DEFAULT_ATTEMPTS,
        backoff_base: float = _DEFAULT_BACKOFF_BASE,
        backoff_cap: float = _DEFAULT_BACKOFF_CAP,
    ) -> None:
        settings = dict(settings or {})
        transient_key = str(settings.pop("api_key", "") or settings.pop("apiKey", "") or "")
        self.settings = settings
        self.data_dir = Path(data_dir) if data_dir is not None else None
        self.mode = _normalize_mode(settings.get("mode"))

        if self.mode == "custom_openai":
            target = self._resolve_custom(transient_key)
        else:
            target = self._resolve_pi()

        if not target["base_url"]:
            raise LLMConfigError("LLM base_url is empty; configure a provider or custom endpoint")
        if not target["model"]:
            raise LLMConfigError("LLM model is empty; configure a provider or custom model")

        self.provider = target["provider"]
        self.model = target["model"]
        self.base_url = target["base_url"].rstrip("/")
        self._api_key = target["api_key"]
        self.config = {
            "mode": self.mode,
            "provider": self.provider,
            "model": self.model,
            "base_url": self.base_url,
            "has_api_key": bool(self._api_key),
        }

        self.timeout = timeout
        self.max_attempts = max(1, int(max_attempts))
        self.backoff_base = max(0.0, float(backoff_base))
        self.backoff_cap = max(0.0, float(backoff_cap))
        self._request_fn = request_fn or _http_request
        self._sleep = sleep or time.sleep

    def _resolve_custom(self, transient_key: str) -> dict[str, str]:
        base_url = _first_text(
            self.settings.get("base_url"),
            os.environ.get("AUDIOBOOK_LLM_BASE_URL"),
        )
        model = _first_text(self.settings.get("model"), os.environ.get("AUDIOBOOK_LLM_MODEL"))
        api_key = _first_text(
            transient_key,
            os.environ.get("AUDIOBOOK_LLM_API_KEY"),
            _custom_key(self.data_dir) if self.data_dir is not None else "",
        )
        return {
            "provider": _first_text(self.settings.get("provider"), "custom"),
            "model": model,
            "base_url": base_url,
            "api_key": api_key,
        }

    def _resolve_pi(self) -> dict[str, str]:
        agent = pi_agent_dir()
        models = _read_json(agent / "models.json")
        auth = _read_json(agent / "auth.json")
        settings = _read_json(agent / "settings.json")
        providers = dict(_provider_items(models.get("providers")))
        if not providers:
            raise LLMConfigError(f"no Pi providers configured under {agent}")

        provider_id = _first_text(
            self.settings.get("provider"),
            settings.get("provider"),
            settings.get("defaultProvider"),
            settings.get("default_provider"),
            next(iter(providers)),
        )
        entry = providers.get(provider_id)
        if entry is None:
            raise LLMConfigError(f"Pi provider '{provider_id}' is not configured")
        model = _first_text(
            self.settings.get("model"),
            settings.get("model"),
            settings.get("defaultModel"),
            settings.get("default_model"),
            _first_model_id(entry),
        )
        return {
            "provider": provider_id,
            "model": model,
            "base_url": str(entry.get("baseUrl") or entry.get("base_url") or "").rstrip("/"),
            "api_key": _resolve_env(_provider_key(entry, auth, provider_id)),
        }

    def complete_json(self, system_prompt: str, user_prompt: str, effort: str = "high") -> dict[str, Any]:
        """Call the chat endpoint once (with retries) and return a JSON object."""
        if not isinstance(system_prompt, str) or not system_prompt.strip():
            raise ValueError("system_prompt must be a non-empty string")
        if not isinstance(user_prompt, str) or not user_prompt.strip():
            raise ValueError("user_prompt must be a non-empty string")

        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.2,
            "max_tokens": _EFFORT_MAX_TOKENS.get(str(effort), 16384),
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        url = self._chat_completions_url()
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"{AUTH_SCHEME} {self._api_key}"

        last_error = ""
        for attempt in range(1, self.max_attempts + 1):
            try:
                status, response_headers, response_body = self._request_fn(url, headers, body, self.timeout)
            except (error.URLError, TimeoutError, ConnectionError, OSError) as exc:
                last_error = f"transport error: {type(exc).__name__}"
                if attempt >= self.max_attempts:
                    break
                delay = self._delay_for(attempt, {})
                LOGGER.warning("LLM transport failure; retrying in %.1fs", delay)
                self._sleep(delay)
                continue

            text = _body_text(response_body)
            if 200 <= int(status) < 300:
                return _parse_chat_response(text, self._api_key)

            last_error = f"HTTP {status}: {_redact(_shorten(text), self._api_key)}"
            if int(status) in _RETRYABLE_STATUS or _looks_rate_limited(text):
                if attempt >= self.max_attempts:
                    break
                delay = self._delay_for(attempt, response_headers)
                LOGGER.warning("LLM HTTP %s; retrying in %.1fs", status, delay)
                self._sleep(delay)
                continue
            raise LLMError(last_error)

        raise LLMError(f"LLM call failed after {self.max_attempts} attempts; {last_error}".strip())

    def _chat_completions_url(self) -> str:
        base = self.base_url.rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        if base.endswith("/v1"):
            return f"{base}/chat/completions"
        return f"{base}/v1/chat/completions"

    def _delay_for(self, attempt: int, headers: Any) -> float:
        retry_after = _header_value(headers, "retry-after")
        if retry_after:
            try:
                return min(self.backoff_cap, max(0.0, float(retry_after)))
            except (TypeError, ValueError):
                pass
        return min(self.backoff_cap, self.backoff_base * (2 ** max(0, attempt - 1)))


def extract_json(text: str) -> dict[str, Any]:
    """Parse a JSON object out of a model answer (tolerates code fences/prose)."""
    if not isinstance(text, str) or not text.strip():
        raise LLMResponseError("model returned an empty response")
    candidate = _strip_code_fence(text).strip()
    for source in (candidate, text.strip()):
        try:
            parsed = json.loads(source)
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, dict):
            return parsed

    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", text):
        try:
            parsed, _end = decoder.raw_decode(text, match.start())
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    raise LLMResponseError("model response did not contain a JSON object")


def _parse_chat_response(text: str, api_key: str) -> dict[str, Any]:
    try:
        envelope = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise LLMResponseError(
            f"provider response was not JSON: {_redact(_shorten(text), api_key)}"
        ) from exc
    content = ""
    choices = envelope.get("choices") if isinstance(envelope, dict) else None
    if isinstance(choices, list) and choices:
        first = choices[0] if isinstance(choices[0], dict) else {}
        message = first.get("message") if isinstance(first.get("message"), dict) else {}
        raw_content = message.get("content", first.get("text", ""))
        if isinstance(raw_content, list):
            content = "".join(
                str(part.get("text", ""))
                for part in raw_content
                if isinstance(part, dict)
            )
        elif raw_content:
            content = str(raw_content)
    if not content and isinstance(envelope, dict):
        for key in ("output_text", "response", "text"):
            if isinstance(envelope.get(key), str) and envelope[key]:
                content = envelope[key]
                break
    if not content.strip():
        raise LLMResponseError("provider response contained no assistant text")
    return extract_json(content)


def _http_request(
    url: str, headers: dict[str, str], body: bytes, timeout: float
) -> tuple[int, Any, bytes]:
    req = request.Request(url, data=body, headers=headers, method="POST")
    try:
        with request.urlopen(req, timeout=timeout) as response:
            status = getattr(response, "status", response.getcode())
            return int(status), dict(response.headers), response.read()
    except error.HTTPError as exc:
        return int(exc.code), dict(exc.headers or {}), exc.read()


def _provider_items(raw: Any) -> list[tuple[str, dict[str, Any]]]:
    if isinstance(raw, dict):
        return [(str(key), value) for key, value in raw.items() if isinstance(value, dict)]
    if isinstance(raw, list):
        items = []
        for position, value in enumerate(raw):
            if isinstance(value, dict):
                provider_id = _first_text(value.get("id"), value.get("name"), f"provider-{position}")
                items.append((provider_id, value))
        return items
    return []


def _provider_key(entry: dict[str, Any], auth: dict[str, Any], provider_id: str) -> str:
    for field in ("apiKey", "api_key", "apikey", "key", "token"):
        value = entry.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
    auth_entry = auth.get(provider_id)
    if auth_entry is None and isinstance(auth.get("providers"), dict):
        auth_entry = auth["providers"].get(provider_id)
    if isinstance(auth_entry, str):
        return auth_entry.strip()
    if isinstance(auth_entry, dict):
        for field in ("apiKey", "api_key", "apikey", "key", "token"):
            value = auth_entry.get(field)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def _resolve_env(value: str) -> str:
    if value.startswith("$") and len(value) > 1:
        return os.environ.get(value[1:], "")
    return value


def _secret_present(value: str) -> bool:
    return bool(_resolve_env(value or "").strip())


def _first_model_id(entry: dict[str, Any]) -> str:
    for model in entry.get("models") or []:
        if isinstance(model, dict):
            model_id = _first_text(model.get("id"), model.get("name"))
            if model_id:
                return model_id
    return ""


def _first_text(*values: Any) -> str:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _normalize_mode(value: Any) -> str:
    return value if value in MODES else "pi_auto"


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _custom_key(data_dir: Path | None) -> str:
    if data_dir is None:
        return ""
    secret = _read_json(Path(data_dir) / SECRET_FILENAME)
    for field in ("api_key", "apiKey", "key"):
        value = secret.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _write_secret(data_dir: Path, api_key: str) -> None:
    path = Path(data_dir) / SECRET_FILENAME
    if not api_key:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return
    _write_json(path, {"api_key": api_key})
    try:
        path.chmod(0o600)
    except OSError:
        pass


def _strip_code_fence(text: str) -> str:
    fenced = re.findall(r"```(?:json)?\s*(.*?)```", text, flags=re.DOTALL | re.IGNORECASE)
    for block in fenced:
        if "{" in block:
            return block
    return text


def _looks_rate_limited(text: str) -> bool:
    lowered = (text or "").lower()
    return any(hint in lowered for hint in _RATE_LIMIT_HINTS)


def _header_value(headers: Any, name: str) -> str:
    if headers is None:
        return ""
    if hasattr(headers, "get"):
        value = headers.get(name) or headers.get(name.title())
        if value:
            return str(value)
    if isinstance(headers, dict):
        for key, value in headers.items():
            if str(key).lower() == name.lower():
                return str(value)
    return ""


def _body_text(body: Any) -> str:
    if isinstance(body, bytes):
        return body.decode("utf-8", errors="replace")
    if isinstance(body, str):
        return body
    return ""


def _shorten(text: str, limit: int = 300) -> str:
    compact = " ".join((text or "").split())
    return compact[-limit:]


def _redact(text: str, api_key: str) -> str:
    return text.replace(api_key, "***") if api_key else text
