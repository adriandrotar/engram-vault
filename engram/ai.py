"""The models that can file the inbox: Claude, any OpenAI-compatible API, or a local model through Ollama.

Each is a thin connector: it sends the instructions and the conversation so far, asks for an answer in the filing
plan's schema (structured output where the service has it), and returns the answer's text. It never sees or touches
a file, and what it returns is checked by `engram.plan` before anything is done with it.

- **Claude**, through Anthropic's official `anthropic` package (an optional extra: `pip install ".[claude]"`).
  Structured output holds the answer to the schema; a request Claude declines on safety grounds is retried by
  Anthropic on its recommended fallback model, if there is one.
- **OpenAI-compatible** (OpenAI, OpenRouter, LM Studio, vLLM…), over plain HTTP: `POST {url}/chat/completions` with a
  `json_schema` response format.
- **Ollama**, over its own API (`POST {url}/api/chat` with the schema as `format`), which constrains a local model's
  output to the schema more reliably than its OpenAI-compatible endpoint.

API keys come from the config folder or ENGRAM_API_KEY. They are never printed or logged, and no error message
contains one: errors name the service and what went wrong. A model call never follows a redirect, so the key goes
only to the address in the config.
"""
from __future__ import annotations

import contextlib
import http.client
import ipaddress
import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from typing import Any, Protocol

from engram.config import FilingModel
from engram.plan import SCHEMA

try:  # an optional extra, so the base install stays light
    import anthropic

    HAVE_ANTHROPIC = True
except ImportError:  # pragma: no cover - depends on what's installed
    HAVE_ANTHROPIC = False

MAX_TOKENS = 16000  # room for the plan of a full run; a larger answer would be cut off and refused
ANSWER_BYTES = 4 * 1024 * 1024  # the most of a service's reply that is read
TIMEOUT_S = 600  # a local model on a small computer can take minutes
CHECK_TIMEOUT_S = 20
NETWORK_ERRORS = (OSError, http.client.HTTPException, ValueError)
INSTALL_CLAUDE = 'Claude needs the anthropic package: .venv/bin/pip install ".[claude]" (in the engram-vault folder)'
Turn = tuple[str, str]  # ("user" or "assistant", the text)


class ModelError(Exception):
    """The model couldn't be asked, or its answer couldn't be had; the message says why and what to do."""


class Model(Protocol):
    label: str  # how messages name it: "claude (claude-opus-5-5)"

    def answer(self, system: str, turns: list[Turn]) -> str: ...

    def check(self) -> str: ...  # a short line when the model can be reached; raises ModelError otherwise


def label_of(model: FilingModel) -> str:
    return f"{model.provider} ({model.name})"


def host_of(url: str) -> str:
    return urllib.parse.urlsplit(url).netloc or url


def unencrypted_key(url: str, key: str | None) -> bool:
    """Whether a key would go to another computer over plain http://, where anyone on the way can read it."""
    parts = urllib.parse.urlsplit(url)
    if not key or parts.scheme.lower() != "http":
        return False
    host = (parts.hostname or "").lower()
    try:
        return not ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host != "localhost" and not host.endswith(".localhost")


def unencrypted_warning(model: FilingModel) -> str:
    return (f"⚠ the API key goes to {host_of(model.url)} over plain http://, unencrypted: use https:// in url under "
            "[model] in config.toml, unless that computer is yours and the network trusted")


class NoRedirects(urllib.request.HTTPRedirectHandler):
    """A model call never follows a redirect: the API key in its headers would go along to wherever it points."""

    def redirect_request(self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any,
                         newurl: str) -> None:
        return None  # the redirect is then an HTTPError, explained in read_json


def open_url(request: urllib.request.Request, timeout: float) -> Any:
    return urllib.request.build_opener(NoRedirects).open(request, timeout=timeout)


def read_json(request: urllib.request.Request, timeout: float, service: str) -> Any:
    """Send a request and read its JSON reply. Errors say what the service answered, never the request's headers
    (where the key is)."""
    try:
        with open_url(request, timeout) as response:
            body = response.read(ANSWER_BYTES + 1)
    except urllib.error.HTTPError as error:
        if 300 <= error.code < 400:
            where = host_of(str(error.headers.get("Location") or "")) if error.headers else ""
            raise ModelError(f"{service} answered with a redirect ({error.code}) to {where or 'another address'}; "
                             "model calls never follow one, so the API key can't go along: put the address it "
                             "points to as url under [model] in config.toml") from None
        try:
            detail = json.loads(error.read(20_000))
            message = detail.get("error") if isinstance(detail, dict) else ""
            message = message.get("message", "") if isinstance(message, dict) else message
        except (*NETWORK_ERRORS, AttributeError):
            message = ""
        raise http_error(error.code, str(message or "")[:300], service) from None
    except urllib.error.URLError as error:
        raise ModelError(f"couldn't reach {service}: {error.reason}") from None
    except NETWORK_ERRORS as error:
        raise ModelError(f"couldn't reach {service}: {type(error).__name__}: {error}") from None
    if len(body) > ANSWER_BYTES:
        raise ModelError(f"{service} sent an answer over {ANSWER_BYTES // 1024 // 1024} MB; it wasn't read")
    try:
        return json.loads(body)
    except ValueError:
        raise ModelError(f"{service} didn't answer with JSON; is the url right?") from None


def http_error(code: int, message: str, service: str) -> ModelError:
    said = f": {message}" if message else ""
    if code == 401:
        return ModelError(f"{service} doesn't accept the API key (401){said}; run: engram setup")
    if code == 403:
        return ModelError(f"{service} refused the API key for this (403){said}")
    if code == 404:
        return ModelError(f"{service} has no such model or address (404){said}; check name and url under [model] "
                          "in config.toml")
    if code == 429:
        return ModelError(f"{service} says too many requests or no credit left (429){said}; the inbox waits for the "
                          "next run")
    return ModelError(f"{service} refused the request ({code}){said}")


@contextlib.contextmanager
def hiding(key: str | None) -> Iterator[None]:
    """Belt and braces: whatever a service says back, the key never leaves in an error."""
    try:
        yield
    except ModelError as error:
        if key and key in str(error):
            raise ModelError(str(error).replace(key, "<key>")) from None
        raise


def json_request(url: str, body: dict[str, object] | None, key: str | None) -> urllib.request.Request:
    headers = {"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "engram"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    data = json.dumps(body).encode() if body is not None else None
    return urllib.request.Request(url, data=data, headers=headers, method="POST" if body is not None else "GET")


def chat_messages(system: str, turns: list[Turn]) -> list[dict[str, str]]:
    return [{"role": "system", "content": system}, *({"role": role, "content": text} for role, text in turns)]


class OpenAICompatible:
    """Any service with OpenAI's chat completions API: OpenAI, OpenRouter, LM Studio, vLLM, llama.cpp's server…"""

    def __init__(self, model: FilingModel, key: str | None) -> None:
        self.name, self.url, self._key = model.name, model.url, key
        self.label = label_of(model)

    def __repr__(self) -> str:  # never the key, even in a traceback's locals
        return f"OpenAICompatible({self.label}, <key hidden>)"

    def answer(self, system: str, turns: list[Turn]) -> str:
        body: dict[str, object] = {
            "model": self.name,
            "messages": chat_messages(system, turns),
            "response_format": {"type": "json_schema",
                                 "json_schema": {"name": "filing_plan", "strict": True, "schema": SCHEMA}},
            "max_tokens": MAX_TOKENS,
        }
        with hiding(self._key):
            reply = read_json(json_request(f"{self.url}/chat/completions", body, self._key), TIMEOUT_S,
                              host_of(self.url))
        try:
            choice = reply["choices"][0]
            text = choice["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise ModelError(f"{host_of(self.url)} answered without a message; is it an OpenAI-compatible API?") \
                from None
        if choice.get("finish_reason") == "length":
            raise ModelError(f"{self.label} ran out of room before finishing the plan")
        if not isinstance(text, str) or not text.strip():
            refusal = choice["message"].get("refusal") if isinstance(choice["message"], dict) else None
            raise ModelError(f"{self.label} declined: {str(refusal)[:200]}" if refusal else
                             f"{self.label} sent an empty answer")
        return text

    def check(self) -> str:
        with hiding(self._key):
            reply = read_json(json_request(f"{self.url}/models", None, self._key), CHECK_TIMEOUT_S,
                              host_of(self.url))
        listed = {str(m.get("id")) for m in reply.get("data", []) if isinstance(m, dict)} \
            if isinstance(reply, dict) and isinstance(reply.get("data"), list) else set()
        if listed and self.name not in listed:
            return f"{host_of(self.url)} answers, but doesn't list {self.name} (it may still work)"
        return f"{host_of(self.url)} answers"


def ollama_names(reply: object) -> set[str]:
    models = reply.get("models") if isinstance(reply, dict) else None
    names = {str(m.get("name")) for m in models or [] if isinstance(m, dict)}
    return names | {name.removesuffix(":latest") for name in names}


class Ollama:
    """A local model through Ollama's own API. Nothing leaves this computer (unless the url points elsewhere)."""

    def __init__(self, model: FilingModel) -> None:
        self.name, self.url = model.name, model.url
        self.label = label_of(model)

    def answer(self, system: str, turns: list[Turn]) -> str:
        body: dict[str, object] = {"model": self.name, "messages": chat_messages(system, turns), "stream": False,
                                   "format": SCHEMA, "options": {"temperature": 0, "num_predict": MAX_TOKENS}}
        try:
            reply = read_json(json_request(f"{self.url}/api/chat", body, None), TIMEOUT_S, f"Ollama at {self.url}")
        except ModelError as error:
            if "(404)" in str(error):
                raise ModelError(f"Ollama doesn't have {self.name}; run: ollama pull {self.name}") from None
            raise
        message = reply.get("message") if isinstance(reply, dict) else None
        text = message.get("content") if isinstance(message, dict) else None
        if not isinstance(text, str) or not text.strip():
            raise ModelError(f"{self.label} sent an empty answer")
        if reply.get("done_reason") == "length":
            raise ModelError(f"{self.label} ran out of room before finishing the plan")
        return text

    def check(self) -> str:
        reply = read_json(json_request(f"{self.url}/api/tags", None, None), CHECK_TIMEOUT_S, f"Ollama at {self.url}")
        if self.name not in ollama_names(reply):
            raise ModelError(f"Ollama is running but doesn't have {self.name}; run: ollama pull {self.name}")
        return f"Ollama at {self.url} has {self.name}"


class Claude:
    """Claude through Anthropic's official SDK, with structured output and server-side fallback on a refusal."""

    def __init__(self, model: FilingModel, key: str, client: Any = None) -> None:
        self.name, self.label = model.name, label_of(model)
        if client is None:
            if not HAVE_ANTHROPIC:
                raise ModelError(INSTALL_CLAUDE)
            client = anthropic.Anthropic(api_key=key, timeout=TIMEOUT_S)
        self._client = client  # tests pass a stand-in for the SDK's client

    def __repr__(self) -> str:
        return f"Claude({self.name}, <key hidden>)"

    def answer(self, system: str, turns: list[Turn]) -> str:
        with claude_errors(self.name):
            response = self._client.beta.messages.create(
                model=self.name,
                max_tokens=MAX_TOKENS,
                system=system,
                messages=[{"role": role, "content": text} for role, text in turns],
                output_config={"format": {"type": "json_schema", "schema": SCHEMA}},
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        if response.stop_reason == "refusal":
            details = getattr(response, "stop_details", None)
            category = getattr(details, "category", None) if details is not None else None
            raise ModelError(f"Claude declined to file these notes{f' ({category})' if category else ''}")
        if response.stop_reason == "max_tokens":
            raise ModelError(f"{self.label} ran out of room before finishing the plan")
        text = "".join(block.text for block in response.content if block.type == "text")
        if not text.strip():
            raise ModelError(f"{self.label} sent an empty answer")
        return text

    def check(self) -> str:
        with claude_errors(self.name):
            self._client.models.retrieve(self.name)
        return f"Claude knows {self.name} and accepts the key"


def claude_error(error: Exception, name: str) -> ModelError | None:
    """The SDK's error as one that says what to do, most specific first; None for anything else. Never the key."""
    if not HAVE_ANTHROPIC:
        return None
    if isinstance(error, anthropic.AuthenticationError):
        return ModelError("Claude doesn't accept the API key (401); run: engram setup")
    if isinstance(error, anthropic.PermissionDeniedError):
        return ModelError(f"the API key isn't allowed to use {name} (403)")
    if isinstance(error, anthropic.NotFoundError):
        return ModelError(f"Claude has no model called {name!r}; set name under [model] in config.toml")
    if isinstance(error, anthropic.RateLimitError):
        return ModelError("Claude's rate limit was reached (429); the inbox waits for the next run")
    if isinstance(error, anthropic.APIStatusError):
        return ModelError(f"Claude refused the request ({error.status_code}): {str(error.message)[:300]}")
    if isinstance(error, anthropic.APIConnectionError):
        return ModelError("couldn't reach Claude; check the network")
    return None


@contextlib.contextmanager
def claude_errors(name: str) -> Iterator[None]:
    try:
        yield
    except Exception as error:
        mapped = claude_error(error, name)
        if mapped is None:
            raise
        raise mapped from None


def make(model: FilingModel, key: str | None) -> Model:
    """The connector for the configured model. Claude needs a key; the others take one if given."""
    if model.provider == "claude":
        if not key:
            raise ModelError("Claude needs an API key: run engram setup, or set ENGRAM_API_KEY")
        return Claude(model, key)
    if model.provider == "openai":
        return OpenAICompatible(model, key)
    return Ollama(model)
