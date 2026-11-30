from __future__ import annotations

import contextlib
import http.server
import ipaddress
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator

import pytest

from engram import sources
from engram.sources import (
    SourceError,
    article_from_html,
    caption_choice,
    captions_text,
    clean,
    fetch,
    kind_of,
    post_from_oembed,
    reach_error,
    read_post,
    read_video,
    urls_in,
)


def test_links_are_found_and_sorted_by_kind() -> None:
    assert urls_in("read this (https://example.com/a), and https://youtu.be/abc!") == [
        "https://example.com/a", "https://youtu.be/abc"]
    assert kind_of("https://www.youtube.com/watch?v=x") == "youtube" and kind_of("https://youtu.be/x") == "youtube"
    assert kind_of("https://youtube.com/shorts/x") == "youtube" and kind_of("https://m.youtube.com/watch?v=x")
    assert kind_of("https://x.com/jack/status/20") == "x-post" and kind_of("https://twitter.com/a/status/1") == "x-post"
    assert kind_of("https://x.com/jack") == "article"


def test_links_keep_their_own_brackets_but_not_the_sentences() -> None:
    assert urls_in("see https://en.wikipedia.org/wiki/Engram_(neuropsychology) ok") == [
        "https://en.wikipedia.org/wiki/Engram_(neuropsychology)"]
    assert urls_in("(read https://a.example/post).") == ["https://a.example/post"]


def test_tracking_is_removed_but_useful_parameters_stay() -> None:
    assert clean("https://x.com/someone/status/21226?a=vvmG&s=52") == "https://x.com/someone/status/21226"
    assert clean("https://www.youtube.com/watch?v=abc&si=XYZ&t=90") == "https://www.youtube.com/watch?v=abc&t=90"
    assert clean("https://blog.example/post?id=7&utm_source=tg&utm_medium=x") == "https://blog.example/post?id=7"
    assert clean("https://youtu.be/abc?si=XYZ") == "https://youtu.be/abc"
    assert clean("https://shop.example/p?page=2&fbclid=1&gclid=2&igsh=3&mc_eid=4") == "https://shop.example/p?page=2"
    assert clean("https://example.com/a#section") == "https://example.com/a#section"
    # YouTube's app shares with ?is= or ?feature=share; elsewhere those names are left alone.
    assert clean("https://youtu.be/abc?is=5N9s-Hv&t=12") == "https://youtu.be/abc?t=12"
    assert clean("https://www.youtube.com/watch?v=abc&feature=share") == "https://www.youtube.com/watch?v=abc"
    assert clean("https://quiz.example/q?is=open&feature=new") == "https://quiz.example/q?is=open&feature=new"


def test_auto_captions_lose_their_scrolling_repeats() -> None:
    vtt = ("WEBVTT\nKind: captions\nLanguage: en\n\n00:00:00.000 --> 00:00:02.000\nhello and welcome\n\n"
           "00:00:02.000 --> 00:00:04.000\nhello and welcome\nto the <c>show</c>\n\n"
           "00:00:04.000 --> 00:00:05.000\nto the show\n")
    assert captions_text(vtt) == "hello and welcome to the show"


@pytest.mark.parametrize(("info", "preferred", "chosen"), [
    ({"subtitles": {"en": [], "de": []}, "language": "de"}, ["en"], "en"),  # written, in a preferred language
    ({"subtitles": {"de": []}, "language": "de"}, ["en"], "de"),  # written, in the video's own language
    ({"automatic_captions": {"hu-orig": [], "hu": [], "en": []}, "language": "hu"}, ["en"], "hu-orig"),
    ({"automatic_captions": {"fr": [], "en": []}}, ["en"], "en"),  # unknown language: a preferred automatic one
    ({"subtitles": {"live_chat": [], "ja": []}}, ["en"], "ja"),  # any written track beats none; never live chat
    ({"subtitles": {"live_chat": []}, "automatic_captions": {}}, ["en"], None),
    ({}, ["en"], None),
])
def test_the_caption_track_is_the_videos_own_never_a_translation(info: dict[str, object], preferred: list[str],
                                                                 chosen: str | None) -> None:
    assert caption_choice(info, preferred) == chosen


def test_a_video_reads_its_title_and_chosen_captions(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[list[str]] = []

    def fake_ytdlp(args: list[str], timeout: float) -> str:
        asked.append(args)
        if "--dump-single-json" in args:
            return '{"title": "Talk", "channel": "Chan", "duration": 125.0, "language": "de", ' \
                   '"automatic_captions": {"de-orig": [], "en": []}}'
        folder = args[args.index("-o") + 1].rsplit("/", 1)[0]
        with open(f"{folder}/captions.de-orig.vtt", "w") as vtt:
            vtt.write("WEBVTT\n\n00:00.000 --> 00:01.000\nGuten Tag\n")
        return ""

    monkeypatch.setattr(sources, "run_ytdlp", fake_ytdlp)
    video = read_video("https://youtu.be/x", ["en"])
    assert (video.title, video.channel, video.duration_s) == ("Talk", "Chan", 125)
    assert video.captions == "Guten Tag" and video.captions_language == "de"
    assert asked[1][asked[1].index("--sub-langs") + 1] == "de-orig"


def test_a_garbled_youtube_answer_is_a_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sources, "run_ytdlp", lambda _args, timeout: "not json at all")
    with pytest.raises(SourceError, match="wasn't readable"):
        read_video("https://youtu.be/x", ["en"])


def test_captions_youtube_refuses_leave_the_video_without_them(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_ytdlp(args: list[str], timeout: float) -> str:
        if "--dump-single-json" in args:
            return '{"title": "T", "subtitles": {"en": []}}'
        raise SourceError("YouTube refused: HTTP Error 429")

    monkeypatch.setattr(sources, "run_ytdlp", fake_ytdlp)
    video = read_video("https://youtu.be/x", ["en"])
    assert video.captions is None and video.captions_language == ""


def test_an_x_post_is_read_from_its_official_embed() -> None:
    embed = {"author_name": "jack", "html": '<blockquote class="twitter-tweet"><p lang="en">just setting up my '
                                           'twttr &amp; more<br>line two</p>&mdash; jack</blockquote>'}
    post = post_from_oembed(embed)
    assert post.author == "jack" and post.text == "just setting up my twttr & more\nline two"
    with pytest.raises(SourceError):
        post_from_oembed({"html": ""})


def test_x_is_asked_through_its_oembed_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def fake_fetch(url: str, timeout: float) -> str:
        seen.append(url)
        return '{"author_name": "a", "html": "<p>hi</p>"}'

    monkeypatch.setattr(sources, "fetch", fake_fetch)
    assert read_post("https://x.com/a/status/1").text == "hi"
    assert seen[0].startswith("https://publish.twitter.com/oembed?url=https%3A%2F%2Fx.com%2Fa%2Fstatus%2F1")


def test_an_article_keeps_its_words_and_drops_the_menus() -> None:
    body = " ".join(f"Sentence {i} about deliberate practice and how skills are built over time." for i in range(30))
    page = (f"<html><head><title>Deliberate Practice</title></head><body><nav>Home About Shop</nav>"
            f"<article><h1>Deliberate Practice</h1><p>{body}</p></article>"
            "<footer>Cookie settings</footer></body></html>")
    article = article_from_html(page, "https://example.com/practice")
    assert article.title == "Deliberate Practice" and "deliberate practice" in article.text
    assert "Cookie settings" not in article.text


def test_a_page_without_an_article_is_a_clear_error() -> None:
    with pytest.raises(SourceError, match="no readable article"):
        article_from_html("<html><body><p>Log in to continue</p></body></html>", "https://example.com")


def test_unreachable_sites_are_explained_in_plain_words() -> None:
    assert reach_error(urllib.error.URLError(socket.gaierror(8, "nodename"))) == (
        "the site doesn't exist or can't be found")
    assert reach_error(TimeoutError()) == "the site took too long to answer"


class Page:
    def __init__(self, body: bytes, charset: str) -> None:
        self.body, self.charset = body, charset
        self.headers = self

    def get_content_charset(self) -> str:
        return self.charset

    def __enter__(self) -> Page:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self, _limit: int) -> bytes:
        return self.body


class Opener:
    """Stands in for the guarded opener: answers every request with `answer`."""

    def __init__(self, answer: Callable[[], Page]) -> None:
        self.answer = answer

    def open(self, _request: object, timeout: float) -> Page:
        return self.answer()


def opening(monkeypatch: pytest.MonkeyPatch, answer: Callable[[], Page]) -> None:
    monkeypatch.setattr(sources, "guarded_opener", lambda _route: Opener(answer))


def test_an_unknown_charset_is_read_as_utf8(monkeypatch: pytest.MonkeyPatch) -> None:
    opening(monkeypatch, lambda: Page("Szép nap".encode(), "x-made-up"))
    assert fetch("https://a.example", timeout=1) == "Szép nap"


def test_huge_pages_and_refusals_are_explained(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sources, "MAX_PAGE", 3)
    opening(monkeypatch, lambda: Page(b"too long", "utf-8"))
    with pytest.raises(SourceError, match="too big"):
        fetch("https://a.example", timeout=1)

    def refused() -> Page:
        raise urllib.error.HTTPError("https://a.example", 403, "Forbidden", None, None)  # type: ignore[arg-type]

    opening(monkeypatch, refused)
    with pytest.raises(SourceError, match="refused \\(403\\)"):
        fetch("https://a.example", timeout=1)


# ---------- only the public web ----------

@pytest.mark.parametrize("address", [
    "127.0.0.1", "127.8.9.10", "10.0.0.1", "172.16.5.4", "192.168.1.1", "169.254.169.254", "100.64.0.1", "0.0.0.0",
    "224.0.0.1", "240.0.0.1", "255.255.255.255", "::1", "::", "fe80::1", "fc00::1", "fd12::1", "ff02::1",
    "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::ffff:169.254.169.254", "64:ff9b::7f00:1", "2002:7f00:1::",
])
def test_local_and_special_addresses_are_never_opened(address: str) -> None:
    assert sources.local(address)


@pytest.mark.parametrize("address", ["93.184.216.34", "1.1.1.1", "2606:4700:4700::1111", "::ffff:93.184.216.34"])
def test_public_addresses_are(address: str) -> None:
    assert not sources.local(address)


def resolver(table: dict[str, list[str]], asked: list[str] | None = None) -> sources.Resolve:
    """A stand-in for DNS: each name answers with its addresses in `table`, an address with itself; every lookup is
    noted in `asked`."""
    def resolve(host: str, _port: int) -> list[str]:
        if asked is not None:
            asked.append(host)
        with contextlib.suppress(ValueError):
            return [str(ipaddress.ip_address(host))]
        if host not in table:
            raise socket.gaierror(8, "nodename nor servname provided")
        return table[host]
    return resolve


@pytest.mark.parametrize("addresses", [["127.0.0.1"], ["::1"], ["169.254.169.254"], ["::ffff:192.168.0.2"],
                                       ["93.184.216.34", "10.0.0.7"]])  # one local answer among public ones is enough
def test_a_link_to_this_computer_or_the_local_network_is_refused(monkeypatch: pytest.MonkeyPatch,
                                                                 addresses: list[str]) -> None:
    dialled: list[object] = []
    monkeypatch.setattr(socket, "create_connection", lambda *a, **_k: dialled.append(a))
    for url in ("http://router.example/admin", "https://router.example/"):
        with pytest.raises(SourceError, match="local network address, which Engram never opens"):
            fetch(url, timeout=5, resolve=resolver({"router.example": addresses}))
    assert dialled == []


def test_a_name_that_doesnt_resolve_is_explained() -> None:
    with pytest.raises(SourceError, match="doesn't exist or can't be found"):
        fetch("https://no-such-site.example/", timeout=5, resolve=resolver({}))


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://files.example/a", "gopher://x.example/", "data:,hi"])
def test_only_web_links_are_opened(url: str) -> None:
    with pytest.raises(SourceError, match="only web links"):
        fetch(url, timeout=5, resolve=resolver({}))


def test_the_connection_goes_to_the_address_that_was_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    """DNS rebinding: a second lookup could answer with a local address. There is no second lookup."""
    asked: list[str] = []
    dialled: list[tuple[str, int]] = []

    def dial(address: tuple[str, int], _timeout: float | None) -> socket.socket:
        dialled.append(address)
        return socket.socket()

    monkeypatch.setattr(socket, "create_connection", dial)
    route = sources.Route(resolver({"rebind.example": ["93.184.216.34"]}, asked))
    sources.connected(route, "rebind.example", 443, 5).close()
    assert asked == ["rebind.example"] and dialled == [("93.184.216.34", 443)]


@pytest.fixture()
def site(monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    """A real web server on this computer, which the tests (only) let Engram open: its name resolves to 127.0.0.1,
    and 127.0.0.1 alone is let through the local-address check. Every other local address is still refused."""
    strict = sources.local
    monkeypatch.setattr(sources, "local", lambda address: address != "127.0.0.1" and strict(address))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.routes = {}  # type: ignore[attr-defined]
    server.seen = []  # type: ignore[attr-defined]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield Site(server)
    server.shutdown()
    server.server_close()


class Site:
    def __init__(self, server: http.server.ThreadingHTTPServer) -> None:
        self.server, self.port = server, server.server_address[1]
        self.resolve = resolver({"public.example": ["127.0.0.1"], "inside.example": ["10.1.2.3"]})

    def url(self, path: str, host: str = "public.example") -> str:
        return f"http://{host}:{self.port}{path}"

    def route(self, path: str, answer: Callable[[http.server.BaseHTTPRequestHandler], None]) -> None:
        self.server.routes[path] = answer  # type: ignore[attr-defined]

    @property
    def seen(self) -> list[tuple[str, str]]:
        return list(self.server.seen)  # type: ignore[attr-defined]


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - the name http.server calls
        self.server.seen.append((self.path, self.headers.get("Host", "")))  # type: ignore[attr-defined]
        self.server.routes[self.path](self)  # type: ignore[attr-defined]

    def log_message(self, *_args: object) -> None:
        return None


def page(body: bytes) -> Callable[[http.server.BaseHTTPRequestHandler], None]:
    def answer(handler: http.server.BaseHTTPRequestHandler) -> None:
        handler.send_response(200)
        handler.send_header("Content-Type", "text/html; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
    return answer


def redirect(location: str) -> Callable[[http.server.BaseHTTPRequestHandler], None]:
    def answer(handler: http.server.BaseHTTPRequestHandler) -> None:
        handler.send_response(302)
        handler.send_header("Location", location)
        handler.send_header("Content-Length", "0")
        handler.end_headers()
    return answer


def test_a_real_page_is_fetched_by_its_name(site: Site) -> None:
    site.route("/article", page("Szép nap".encode()))
    assert fetch(site.url("/article"), timeout=5, resolve=site.resolve) == "Szép nap"
    assert site.seen == [("/article", f"public.example:{site.port}")]  # reached at the checked address, as by name


def test_a_redirect_is_checked_like_the_link_itself(site: Site) -> None:
    site.route("/moved", redirect(site.url("/a")))
    site.route("/a", page(b"arrived"))
    assert fetch(site.url("/moved"), timeout=5, resolve=site.resolve) == "arrived"
    site.route("/inside", redirect(site.url("/admin", host="inside.example")))
    with pytest.raises(SourceError, match="local network address"):
        fetch(site.url("/inside"), timeout=5, resolve=site.resolve)
    site.route("/cloud", redirect("http://169.254.169.254/latest/meta-data/"))
    with pytest.raises(SourceError, match="local network address"):
        fetch(site.url("/cloud"), timeout=5, resolve=site.resolve)
    for elsewhere in ("file:///etc/passwd", "ftp://files.example/x"):
        site.route("/odd", redirect(elsewhere))
        with pytest.raises(SourceError, match="isn't a web page"):
            fetch(site.url("/odd"), timeout=5, resolve=site.resolve)
    assert "/admin" not in [path for path, _ in site.seen]


def dripping(headers_too: bool) -> Callable[[http.server.BaseHTTPRequestHandler], None]:
    """A site that sends a little now and then, never pausing long enough for a single read to time out."""
    def answer(handler: http.server.BaseHTTPRequestHandler) -> None:
        try:
            if headers_too:
                handler.wfile.write(b"HTTP/1.1 200 OK\r\n")
                for n in range(100):
                    handler.wfile.write(f"X-Slow-{n}: x\r\n".encode())
                    handler.wfile.flush()
                    time.sleep(0.2)
            handler.send_response(200)
            handler.send_header("Content-Length", "100000")
            handler.end_headers()
            for _ in range(100):
                handler.wfile.write(b"x")
                handler.wfile.flush()
                time.sleep(0.2)
        except OSError:
            return  # Engram hung up, as it should
    return answer


@pytest.mark.parametrize("headers_too", [False, True])
def test_one_deadline_covers_the_whole_fetch(site: Site, headers_too: bool) -> None:
    site.route("/slow", dripping(headers_too))
    started = time.monotonic()
    with pytest.raises(SourceError, match="took too long"):
        fetch(site.url("/slow"), timeout=1, resolve=site.resolve)
    assert time.monotonic() - started < 3


def test_yt_dlp_ignores_any_config_file_it_would_find(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[list[str]] = []

    def run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        ran.append(args)
        return subprocess.CompletedProcess(args, 0, "{}", "")

    monkeypatch.setattr(subprocess, "run", run)
    sources.run_ytdlp(["--dump-single-json", "https://youtu.be/abc"], timeout=5)
    assert "--ignore-config" in ran[0] and ran[0].index("--ignore-config") < ran[0].index("https://youtu.be/abc")
