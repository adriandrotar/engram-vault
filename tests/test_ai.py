"""The model connectors, against stand-ins for each service (and a web server on this computer, for redirects): no
test reaches the network or a real model."""
from __future__ import annotations

import http.server
import io
import json
import threading
import urllib.error
import urllib.request
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from engram import ai
from engram.ai import Claude, ModelError, Ollama, OpenAICompatible
from engram.config import FilingModel
from engram.plan import SCHEMA

anthropic = pytest.importorskip("anthropic")  # the optional extra; installed in development and CI
httpx2 = pytest.importorskip("httpx2")

KEY = "sk-test-not-a-real-key-0123456789"
OPENAI = FilingModel("openai", "some-model", "https://api.example.com/v1")
OLLAMA = FilingModel("ollama", "llama3.2", "http://localhost:11434")
CLAUDE = FilingModel("claude", "claude-opus-5-5")


class Reply(io.BytesIO):
    def __enter__(self) -> Reply:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class FakeWeb:
    """Answers urlopen like a service would, and keeps every request it was sent."""

    def __init__(self, answers: list[object]) -> None:
        self.answers = answers
        self.requests: list[urllib.request.Request] = []

    def __call__(self, request: urllib.request.Request, timeout: float) -> Reply:
        self.requests.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return Reply(answer if isinstance(answer, bytes) else json.dumps(answer).encode())

    def body(self, index: int = -1) -> Any:
        data = self.requests[index].data
        assert isinstance(data, bytes)
        return json.loads(data)


def refused(code: int, message: str) -> urllib.error.HTTPError:
    body = io.BytesIO(json.dumps({"error": {"message": message}}).encode())
    return urllib.error.HTTPError("https://api.example.com", code, "no", {}, body)  # type: ignore[arg-type]


@pytest.fixture()
def web(monkeypatch: pytest.MonkeyPatch) -> FakeWeb:
    fake = FakeWeb([])
    monkeypatch.setattr(ai, "open_url", fake)
    return fake


def test_openai_compatible_asks_for_the_schema_and_returns_the_text(web: FakeWeb) -> None:
    web.answers.append({"choices": [{"message": {"content": '{"version": 1}'}, "finish_reason": "stop"}]})
    model = OpenAICompatible(OPENAI, KEY)
    assert model.answer("system words", [("user", "hello")]) == '{"version": 1}'
    request = web.requests[0]
    assert request.full_url == "https://api.example.com/v1/chat/completions"
    assert request.get_header("Authorization") == f"Bearer {KEY}"
    body = web.body()
    assert body["model"] == "some-model" and body["messages"][0] == {"role": "system", "content": "system words"}
    assert body["response_format"]["json_schema"]["schema"] == SCHEMA
    assert body["response_format"]["json_schema"]["strict"] is True
    assert KEY not in repr(model)


def test_a_local_server_needs_no_key(web: FakeWeb) -> None:
    web.answers.append({"choices": [{"message": {"content": "{}"}}]})
    OpenAICompatible(FilingModel("openai", "local", "http://localhost:1234/v1"), None).answer("s", [("user", "u")])
    assert web.requests[0].get_header("Authorization") is None


@pytest.mark.parametrize(("answer", "complaint"), [
    (refused(401, f"Incorrect API key provided: {KEY}"), "doesn't accept the API key"),
    (refused(404, "The model does not exist"), "no such model"),
    (refused(429, "quota"), "too many requests"),
    (refused(500, "boom"), "refused the request \\(500\\)"),
    (urllib.error.URLError("Name or service not known"), "couldn't reach api.example.com"),
    (TimeoutError("timed out"), "couldn't reach"),
    (b"<html>not json</html>", "didn't answer with JSON"),
    ({"choices": []}, "without a message"),
    ({"choices": [{"message": {"content": "{"}, "finish_reason": "length"}]}, "ran out of room"),
    ({"choices": [{"message": {"content": None, "refusal": "I can't"}}]}, "declined"),
    (b"x" * (ai.ANSWER_BYTES + 10), "over 4 MB"),
])
def test_openai_compatible_failures_say_what_to_do_and_never_show_the_key(web: FakeWeb, answer: object,
                                                                         complaint: str) -> None:
    web.answers.append(answer)
    with pytest.raises(ModelError, match=complaint) as caught:
        OpenAICompatible(OPENAI, KEY).answer("s", [("user", "u")])
    assert KEY not in str(caught.value)


def test_openai_compatible_check_lists_models(web: FakeWeb) -> None:
    web.answers += [{"data": [{"id": "some-model"}]}, {"data": [{"id": "other"}]}]
    assert OpenAICompatible(OPENAI, KEY).check() == "api.example.com answers"
    assert "doesn't list some-model" in OpenAICompatible(OPENAI, KEY).check()
    assert web.requests[0].full_url.endswith("/v1/models") and web.requests[0].get_method() == "GET"


def test_ollama_uses_its_own_api_with_the_schema_as_format(web: FakeWeb) -> None:
    web.answers.append({"message": {"role": "assistant", "content": '{"version": 1}'}, "done_reason": "stop"})
    assert Ollama(OLLAMA).answer("s", [("user", "u"), ("assistant", "bad"), ("user", "fix it")]) == '{"version": 1}'
    body = web.body()
    assert web.requests[0].full_url == "http://localhost:11434/api/chat"
    assert body["format"] == SCHEMA and body["stream"] is False and body["options"]["temperature"] == 0
    assert [m["role"] for m in body["messages"]] == ["system", "user", "assistant", "user"]


def test_ollama_says_how_to_get_a_missing_model_or_start_it(web: FakeWeb) -> None:
    web.answers += [refused(404, "model 'llama3.2' not found"), urllib.error.URLError("Connection refused"),
                    {"models": [{"name": "llama3.2:latest"}]}, {"models": [{"name": "qwen2.5:7b"}]}]
    with pytest.raises(ModelError, match="ollama pull llama3.2"):
        Ollama(OLLAMA).answer("s", [("user", "u")])
    with pytest.raises(ModelError, match="couldn't reach Ollama at http://localhost:11434: Connection refused"):
        Ollama(OLLAMA).answer("s", [("user", "u")])
    assert "has llama3.2" in Ollama(OLLAMA).check()
    with pytest.raises(ModelError, match="ollama pull llama3.2"):
        Ollama(OLLAMA).check()


def test_ollama_cut_short_or_empty_is_an_error(web: FakeWeb) -> None:
    web.answers += [{"message": {"content": "{"}, "done_reason": "length"}, {"message": {"content": " "}}]
    with pytest.raises(ModelError, match="ran out of room"):
        Ollama(OLLAMA).answer("s", [("user", "u")])
    with pytest.raises(ModelError, match="empty answer"):
        Ollama(OLLAMA).answer("s", [("user", "u")])


class FakeAnthropic:
    """Stands in for anthropic.Anthropic: records each create() call and answers with `response` (or raises it)."""

    def __init__(self, response: object) -> None:
        self.calls: list[dict[str, Any]] = []

        def create(**kwargs: Any) -> object:
            self.calls.append(kwargs)
            if isinstance(response, Exception):
                raise response
            return response

        def retrieve(name: str) -> object:
            if isinstance(response, Exception):
                raise response
            return SimpleNamespace(id=name)

        self.beta = SimpleNamespace(messages=SimpleNamespace(create=create))
        self.models = SimpleNamespace(retrieve=retrieve)


def message(stop: str, *blocks: object, details: object = None) -> SimpleNamespace:
    return SimpleNamespace(stop_reason=stop, content=list(blocks), stop_details=details)


def text(words: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=words)


def test_claude_asks_for_structured_output_with_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeAnthropic(message("end_turn", SimpleNamespace(type="thinking", thinking=""), text('{"version": 1}')))
    claude = Claude(CLAUDE, KEY, client=fake)
    assert claude.answer("system words", [("user", "u")]) == '{"version": 1}'
    [call] = fake.calls
    assert call["model"] == "claude-opus-5-5" and call["system"] == "system words"
    assert call["output_config"] == {"format": {"type": "json_schema", "schema": SCHEMA}}
    assert call["fallbacks"] == "default" and call["betas"] == ["server-side-fallback-2026-07-01"]
    assert call["messages"] == [{"role": "user", "content": "u"}] and call["max_tokens"] == ai.MAX_TOKENS
    assert "thinking" not in call and "temperature" not in call
    assert KEY not in repr(claude) and claude.check() == "Claude knows claude-opus-5-5 and accepts the key"


def test_claude_refusals_and_cut_off_answers_are_errors() -> None:
    refusal = message("refusal", details=SimpleNamespace(category="cyber"))
    with pytest.raises(ModelError, match="declined to file these notes \\(cyber\\)"):
        Claude(CLAUDE, KEY, client=FakeAnthropic(refusal)).answer("s", [("user", "u")])
    with pytest.raises(ModelError, match="ran out of room"):
        Claude(CLAUDE, KEY, client=FakeAnthropic(message("max_tokens", text("{")))).answer("s", [("user", "u")])
    with pytest.raises(ModelError, match="empty answer"):
        Claude(CLAUDE, KEY, client=FakeAnthropic(message("end_turn"))).answer("s", [("user", "u")])


def sdk_error(kind: type[Exception], code: int) -> Exception:
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    return kind("refused", response=httpx2.Response(code, request=request), body=None)  # type: ignore[call-arg]


@pytest.mark.parametrize(("error", "complaint"), [
    (lambda: sdk_error(anthropic.AuthenticationError, 401), "doesn't accept the API key"),
    (lambda: sdk_error(anthropic.PermissionDeniedError, 403), "isn't allowed to use claude-opus-5-5"),
    (lambda: sdk_error(anthropic.NotFoundError, 404), "no model called 'claude-opus-5-5'"),
    (lambda: sdk_error(anthropic.RateLimitError, 429), "rate limit"),
    (lambda: sdk_error(anthropic.InternalServerError, 500), "refused the request \\(500\\)"),
    (lambda: anthropic.APIConnectionError(request=httpx2.Request("POST", "https://api.anthropic.com")),
     "couldn't reach Claude"),
])
def test_claude_errors_say_what_to_do(error: Any, complaint: str) -> None:
    with pytest.raises(ModelError, match=complaint) as caught:
        Claude(CLAUDE, KEY, client=FakeAnthropic(error())).answer("s", [("user", "u")])
    assert KEY not in str(caught.value)
    with pytest.raises(ModelError, match=complaint):
        Claude(CLAUDE, KEY, client=FakeAnthropic(error())).check()


def test_other_failures_are_not_disguised() -> None:
    with pytest.raises(ZeroDivisionError):
        Claude(CLAUDE, KEY, client=FakeAnthropic(ZeroDivisionError("a bug"))).answer("s", [("user", "u")])


def test_claude_without_its_package_or_key_says_how_to_fix_it(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ModelError, match="needs an API key"):
        ai.make(CLAUDE, None)
    monkeypatch.setattr(ai, "HAVE_ANTHROPIC", False)
    with pytest.raises(ModelError, match='pip install ".\\[claude\\]"'):
        ai.make(CLAUDE, KEY)


def test_each_provider_gets_its_connector() -> None:
    assert isinstance(ai.make(CLAUDE, KEY), Claude)
    assert isinstance(ai.make(OPENAI, None), OpenAICompatible) and isinstance(ai.make(OLLAMA, KEY), Ollama)
    assert ai.make(OLLAMA, None).label == "ollama (llama3.2)"


class Server:
    """A real web server on this computer answering every request with `answer`, and noting each one it gets."""

    def __init__(self, answer: Callable[[http.server.BaseHTTPRequestHandler], None]) -> None:
        self.seen: list[tuple[str, str | None]] = []
        seen, reply = self.seen, answer

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - the name http.server calls
                seen.append((self.path, self.headers.get("Authorization")))
                reply(self)

            do_GET = do_POST  # noqa: N815

            def log_message(self, *_args: object) -> None:
                return None

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def test_a_model_call_never_follows_a_redirect_so_the_key_stays_put(monkeypatch: pytest.MonkeyPatch) -> None:
    def answer(handler: http.server.BaseHTTPRequestHandler) -> None:
        handler.send_response(200)
        handler.end_headers()
        handler.wfile.write(b'{"data": []}')

    elsewhere = Server(answer)

    def moved(handler: http.server.BaseHTTPRequestHandler) -> None:
        handler.send_response(307)
        handler.send_header("Location", f"{elsewhere.url}/v1/models")
        handler.send_header("Content-Length", "0")
        handler.end_headers()

    service = Server(moved)
    try:
        model = OpenAICompatible(FilingModel("openai", "some-model", f"{service.url}/v1"), KEY)
        with pytest.raises(ModelError) as caught:
            model.check()
        port = elsewhere.url.rsplit(":", 1)[1]
        assert f"redirect (307) to 127.0.0.1:{port}" in str(caught.value) and "url under [model]" in str(caught.value)
        assert KEY not in str(caught.value) and service.seen == [("/v1/models", f"Bearer {KEY}")]
        assert elsewhere.seen == []  # the key never reached the other address
    finally:
        service.close()
        elsewhere.close()


@pytest.mark.parametrize(("url", "key", "warned"), [
    ("http://api.example.com/v1", KEY, True),
    ("http://192.168.1.20:1234/v1", KEY, True),
    ("https://api.example.com/v1", KEY, False),
    ("http://localhost:1234/v1", KEY, False),
    ("http://127.0.0.1:1234/v1", KEY, False),
    ("http://[::1]:1234/v1", KEY, False),
    ("http://api.example.com/v1", None, False),
])
def test_a_key_sent_unencrypted_to_another_computer_is_flagged(url: str, key: str | None, warned: bool) -> None:
    assert ai.unencrypted_key(url, key) is warned
