"""Reading what a link points to: articles, YouTube videos, X posts.

Only public, official routes, and nothing is worked around: an article is fetched as a browser would fetch it,
YouTube's own captions come through yt-dlp, and X posts come through X's official oEmbed endpoint. A page that
refuses (paywall, login, bot check) is saved as a link with your note, never forced.

Only the public web is opened: a link (or a redirect) to this computer or a local network address is refused, as is
anything but http and https, and each fetch has one deadline for the whole of it.
"""
from __future__ import annotations

import contextlib
import functools
import html
import http.client
import ipaddress
import json
import re
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import warnings
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# trafilatura pulls in urllib3, which warns at import about an optional proxy feature Engram doesn't use.
warnings.filterwarnings("ignore", message="SOCKS support in urllib3")
import trafilatura  # noqa: E402 - must come after the warning filter above

URL = re.compile(r"https?://[^\s<>\"']+", re.I)
YOUTUBE = re.compile(r"^https?://(?:www\.|m\.|music\.)?(?:youtube\.com/(?:watch\?|shorts/|live/)|youtu\.be/)", re.I)
X_POST = re.compile(r"^https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/[^/]+/status/\d+", re.I)
# A plain, generic browser identity: no name or contact details go out with requests.
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Safari/605.1.15"
MAX_PAGE = 5 * 1024 * 1024
MIN_ARTICLE_WORDS = 40
WEB = ("http", "https")
NAT64 = ipaddress.ip_network("64:ff9b::/96")  # IPv6 addresses that stand for an IPv4 one, on IPv6-only networks
LOCAL = "it points to this computer or a local network address, which Engram never opens"
Resolve = Callable[[str, int], list[str]]  # a host name and port -> the addresses it stands for


class SourceError(Exception):
    """A link couldn't be read; the message says why in plain words."""


@dataclass(frozen=True)
class Article:
    title: str
    author: str
    site: str
    date: str
    text: str  # Markdown


@dataclass(frozen=True)
class Video:
    title: str
    channel: str
    duration_s: int
    captions: str | None  # the video's captions as plain text, when it has some
    captions_language: str


@dataclass(frozen=True)
class Post:
    author: str
    text: str


def urls_in(text: str) -> list[str]:
    """Links in a message, without sentence punctuation stuck to their end. A closing bracket is only cut when the
    link didn't open one itself: wiki/Engram_(neuropsychology) keeps its ")", "(see https://a.b/c)" loses it."""
    found = []
    for url in URL.findall(text):
        while url and url[-1] in ".,;:!?)]":
            closer = url[-1]
            opener = {")": "(", "]": "["}.get(closer)
            if opener and url.count(opener) >= url.count(closer):
                break
            url = url[:-1]
        found.append(url)
    return found


# Share-sheet and newsletter tracking. Anything that changes what the page shows (an id, a page number, YouTube's
# t= timestamp) stays.
TRACKING = re.compile(r"^(utm_\w+|fbclid|gclid|dclid|gbraid|wbraid|msclkid|yclid|twclid|igshid|igsh|mc_cid|mc_eid|"
                      r"ref_src|ref_url|si|_hsenc|_hsmi|mkt_tok|oly_anon_id|oly_enc_id|vero_id|s_cid|spm|"
                      r"share_source|share_medium)$", re.I)

# YouTube's own share parameters (the app's ?is=, ?feature=share); generic names, so only dropped on YouTube links.
YOUTUBE_SHARE = re.compile(r"^(is|feature|pp)$", re.I)


def clean(url: str) -> str:
    """The link without tracking: X's query (?s=52&t=…) entirely; elsewhere utm_*, fbclid, YouTube's si and the
    like. Every other parameter stays, in order."""
    parts = urllib.parse.urlsplit(url)
    if X_POST.match(url):
        return urllib.parse.urlunsplit(parts._replace(query="", fragment=""))
    tracking = YOUTUBE_SHARE if YOUTUBE.match(url) else None
    kept = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
            if not TRACKING.match(k) and not (tracking and tracking.match(k))]
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(kept)))


def clean_urls_in(text: str) -> list[tuple[str, str]]:
    """(as written, cleaned) for each link in a message."""
    return [(url, clean(url)) for url in urls_in(text)]


def kind_of(url: str) -> str:
    if YOUTUBE.match(url):
        return "youtube"
    if X_POST.match(url):
        return "x-post"
    return "article"


# ---------- reaching only the public web ----------

def resolved(host: str, port: int) -> list[str]:
    """The addresses a host name stands for (an address written as one stands for itself)."""
    return list(dict.fromkeys(str(info[4][0]) for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)))


def local(address: str) -> bool:
    """Whether an address is this computer, a private or local network, or anything else that isn't the public
    internet (link-local, shared, reserved, multicast, unspecified), also when an IPv6 address carries an IPv4 one."""
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return local(str(ip.ipv4_mapped))
        if ip.sixtofour is not None and local(str(ip.sixtofour)):
            return True
        if ip in NAT64 and local(str(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))):
            return True
    return (not ip.is_global or ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
            or ip.is_multicast or ip.is_unspecified)


@dataclass(frozen=True)
class Route:
    """How one fetch reaches sites: the resolver it asks, and every socket it opens, so its deadline can cut them."""
    resolve: Resolve
    sockets: list[socket.socket] = field(default_factory=list)
    expired: threading.Event = field(default_factory=threading.Event)


def connected(route: Route, host: str, port: int, timeout: float | None) -> socket.socket:
    """A connection to a public address of `host`. The name is looked up once, every address it gives is checked,
    and the connection goes to a checked address, not to the name: a second lookup could answer differently (DNS
    rebinding: public for the check, local for the connection). The host name still goes in the Host header and,
    for https, in the certificate check, so the site is reached as by name."""
    if route.expired.is_set():
        raise TimeoutError("the deadline had passed")
    try:
        addresses = route.resolve(host, port)
    except (OSError, UnicodeError) as error:
        raise socket.gaierror(str(error)) from None
    if not addresses:
        raise socket.gaierror(f"no address for {host}")
    if any(local(address) for address in addresses):
        raise SourceError(LOCAL)
    failure: OSError = OSError(f"couldn't connect to {host}")
    for address in addresses:
        try:
            sock = socket.create_connection((address, port), timeout)
        except OSError as error:
            failure = error
            continue
        return sock
    raise failure


def kept(route: Route, sock: socket.socket) -> socket.socket:
    """Note a socket the fetch uses, so its deadline can cut it; one opened after the deadline is closed at once."""
    route.sockets.append(sock)
    if route.expired.is_set():
        sock.close()
        raise TimeoutError("the deadline had passed")
    return sock


def cut(route: Route) -> None:
    """The deadline: every socket of the fetch is shut, which ends whatever read or handshake is waiting on it."""
    route.expired.set()
    for sock in list(route.sockets):
        with contextlib.suppress(OSError):  # already closed, which is what was wanted
            socket.socket.shutdown(sock, socket.SHUT_RDWR)  # the plain socket's own: safe for TLS from this thread


class GuardedHTTP(http.client.HTTPConnection):
    """An http connection that only reaches a public address (see `connected`)."""

    def __init__(self, host: str, *, route: Route, **kwargs: Any) -> None:
        super().__init__(host, **kwargs)
        self.route = route

    def connect(self) -> None:
        self.sock = kept(self.route, connected(self.route, self.host, self.port, self.timeout))


class GuardedHTTPS(http.client.HTTPSConnection):
    """An https connection that only reaches a public address, its certificate checked against the host name."""

    def __init__(self, host: str, *, route: Route, tls: ssl.SSLContext, **kwargs: Any) -> None:
        super().__init__(host, context=tls, **kwargs)
        self.route, self.tls = route, tls

    def connect(self) -> None:
        sock = connected(self.route, self.host, self.port, self.timeout)
        try:
            wrapped = self.tls.wrap_socket(sock, server_hostname=self.host, do_handshake_on_connect=False)
        except BaseException:
            sock.close()
            raise
        self.sock = kept(self.route, wrapped)  # kept before the handshake, so the deadline covers that too
        wrapped.do_handshake()


class GuardedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, route: Route) -> None:
        super().__init__()
        self.route = route

    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(functools.partial(GuardedHTTP, route=self.route), req)


class GuardedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, route: Route) -> None:
        super().__init__()
        self.route, self.tls = route, ssl.create_default_context()

    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(functools.partial(GuardedHTTPS, route=self.route, tls=self.tls), req)


class WebRedirects(urllib.request.HTTPRedirectHandler):
    """Redirects are followed to http and https only (each one is then checked like the link itself)."""

    def http_error_302(self, req: urllib.request.Request, fp: Any, code: int, msg: str,
                       headers: Any) -> Any:
        where = urllib.parse.urljoin(req.full_url, headers.get("location") or headers.get("uri") or "")
        if urllib.parse.urlsplit(where).scheme.lower() not in WEB:
            fp.close()
            raise SourceError("the site sent it on to an address that isn't a web page")
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def guarded_opener(route: Route) -> urllib.request.OpenerDirector:
    """An opener for http and https only, through `route`. No proxy from the environment: through a proxy, Engram
    couldn't see or check where a link really goes."""
    opener = urllib.request.OpenerDirector()
    for handler in (GuardedHTTPHandler(route), GuardedHTTPSHandler(route), WebRedirects(),
                    urllib.request.HTTPDefaultErrorHandler(), urllib.request.HTTPErrorProcessor(),
                    urllib.request.UnknownHandler()):
        opener.add_handler(handler)
    return opener


# ---------- articles ----------

def fetch(url: str, timeout: float, resolve: Resolve = resolved) -> str:
    """The page at `url`, within `timeout` seconds for the whole of it (a site that sends a byte now and then can't
    stretch it). Looking the name up isn't covered: the system's resolver keeps its own time limit."""
    if urllib.parse.urlsplit(url).scheme.lower() not in WEB:
        raise SourceError("only web links (http, https) are opened")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "en"})
    route = Route(resolve)
    deadline = threading.Timer(timeout, cut, args=(route,))
    deadline.daemon = True
    deadline.start()
    try:
        with guarded_opener(route).open(request, timeout=timeout) as response:
            body: bytes = response.read(MAX_PAGE + 1)
            charset: str = response.headers.get_content_charset() or "utf-8"
            try:
                "".encode(charset)
            except LookupError:  # a charset name Python doesn't know: read it as UTF-8 rather than fail
                charset = "utf-8"
    except urllib.error.HTTPError as error:
        raise SourceError(f"the site refused ({error.code})") from None
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise SourceError(reach_error(TimeoutError() if route.expired.is_set() else error)) from None
    finally:
        deadline.cancel()
    if route.expired.is_set():  # cut off while reading: what arrived isn't the whole page
        raise SourceError(reach_error(TimeoutError()))
    if len(body) > MAX_PAGE:
        raise SourceError("the page is too big to save")
    return body.decode(charset, errors="replace")


def reach_error(error: Exception) -> str:
    """Why a site couldn't be reached, in plain words."""
    cause = error.reason if isinstance(error, urllib.error.URLError) else error
    if isinstance(cause, socket.gaierror):
        return "the site doesn't exist or can't be found"
    if isinstance(cause, TimeoutError | socket.timeout):
        return "the site took too long to answer"
    if isinstance(cause, ssl.SSLError):
        return "the site's security certificate is broken"
    return f"couldn't reach the site ({type(cause).__name__})"


def article_from_html(page: str, url: str) -> Article:
    """The readable part of a page (no menus, ads or comments), as Markdown."""
    found = trafilatura.extract(page, url=url, output_format="markdown", include_links=True, favor_recall=True)
    text = str(found) if found else ""
    if len(text.split()) < MIN_ARTICLE_WORDS:
        raise SourceError("no readable article text on the page (a paywall, a login, or an app-only page)")
    meta = trafilatura.extract_metadata(page, default_url=url)
    title = (meta.title if meta and meta.title else "") or urllib.parse.urlparse(url).netloc
    return Article(title=str(title), author=str(meta.author or "") if meta else "",
                   site=str(meta.sitename or "") if meta else "", date=str(meta.date or "") if meta else "", text=text)


def read_article(url: str) -> Article:
    return article_from_html(fetch(url, timeout=20), url)


# ---------- YouTube ----------

def run_ytdlp(args: list[str], timeout: float) -> str:
    """yt-dlp, from the same Python Engram runs in (pip keeps it current; YouTube changes often)."""
    try:
        result = subprocess.run([sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-warnings", "--no-playlist",
                                 *args],
                                capture_output=True, text=True, errors="replace", check=False, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError) as error:
        raise SourceError(f"YouTube didn't answer ({type(error).__name__})") from None
    if result.returncode != 0:
        last = (result.stderr.strip().splitlines() or ["unknown error"])[-1]
        raise SourceError(f"YouTube refused: {last.removeprefix('ERROR: ')[:160]}")
    return result.stdout


def captions_text(vtt: str) -> str:
    """YouTube's WebVTT captions as plain text. Auto-captions repeat each line as it scrolls; repeats are dropped."""
    lines: list[str] = []
    for raw in vtt.splitlines():
        line = raw.strip()
        if not line or line == "WEBVTT" or "-->" in line or re.match(r"^(Kind|Language|NOTE|STYLE)\b", line):
            continue
        line = html.unescape(re.sub(r"<[^>]+>", "", line)).strip()
        if line and (not lines or line != lines[-1]):
            lines.append(line)
    return re.sub(r"\s+", " ", " ".join(lines)).strip()


def caption_choice(info: Mapping[str, object], preferred: Sequence[str]) -> str | None:
    """Which caption track to fetch: one written for the video in a preferred language, else one in the video's own
    language, else YouTube's automatic captions in the video's own language, else a preferred one of those.
    Never a machine translation into another language: those come in dozens and get rate-limited."""
    def tracks(key: str) -> dict[str, object]:
        found = info.get(key)
        return {k: v for k, v in found.items() if k != "live_chat"} if isinstance(found, dict) else {}

    written, automatic = tracks("subtitles"), tracks("automatic_captions")
    original = str(info.get("language") or "")
    for lang in [*preferred, original]:
        if lang and lang in written:
            return lang
    for lang in [f"{original}-orig", original] if original else []:
        if lang in automatic:
            return lang
    for lang in preferred:
        for candidate in (f"{lang}-orig", lang):
            if candidate in automatic:
                return candidate
    return next(iter(written), None)


def read_captions(url: str, lang: str) -> str | None:
    """One caption track as text; None when YouTube won't hand it over."""
    with tempfile.TemporaryDirectory() as folder:
        try:
            run_ytdlp(["--skip-download", "--write-subs", "--write-auto-subs", "--sub-langs", lang,
                       "--sub-format", "vtt", "-o", f"{folder}/captions", url], timeout=90)
        except SourceError:
            return None
        files = sorted(Path(folder).glob("captions*.vtt"))
        return captions_text(files[0].read_text(encoding="utf-8", errors="replace")) or None if files else None


def read_video(url: str, preferred: Sequence[str]) -> Video:
    try:
        info = json.loads(run_ytdlp(["--skip-download", "--dump-single-json", url], timeout=60))
    except json.JSONDecodeError:
        raise SourceError("YouTube's answer wasn't readable") from None
    if not isinstance(info, dict):
        raise SourceError("YouTube's answer wasn't readable")
    lang = caption_choice(info, preferred)
    captions = read_captions(url, lang) if lang else None
    duration = info.get("duration")
    return Video(title=str(info.get("title") or "YouTube video"),
                 channel=str(info.get("channel") or info.get("uploader") or ""),
                 duration_s=int(duration) if isinstance(duration, int | float) else 0,
                 captions=captions, captions_language=(lang or "").removesuffix("-orig") if captions else "")


# ---------- X ----------

def post_from_oembed(payload: Mapping[str, object]) -> Post:
    """X's oEmbed answer -> the post's words. Its html is a blockquote: the text is the first paragraph."""
    markup = str(payload.get("html") or "")
    paragraph = re.search(r"<p[^>]*>(.*?)</p>", markup, re.S)
    words = re.sub(r"<br\s*/?>", "\n", paragraph.group(1)) if paragraph else ""
    text = html.unescape(re.sub(r"<[^>]+>", "", words)).strip()
    if not text:
        raise SourceError("X didn't share the post's text")
    return Post(author=str(payload.get("author_name") or ""), text=text)


def read_post(url: str) -> Post:
    endpoint = "https://publish.twitter.com/oembed?" + urllib.parse.urlencode(
        {"url": url, "omit_script": "1", "dnt": "true"})
    try:
        payload = json.loads(fetch(endpoint, timeout=15))
    except json.JSONDecodeError:
        raise SourceError("X's answer wasn't readable") from None
    if not isinstance(payload, dict):
        raise SourceError("X's answer wasn't readable")
    return post_from_oembed(payload)
