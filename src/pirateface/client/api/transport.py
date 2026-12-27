"""Transport plumbing: base URL, headers, auth, retry/backoff, error mapping."""

import contextlib
import functools
import inspect
import json
import time
import urllib.error
import urllib.parse

from pirateface._internal.http import NO_REDIRECTS
from pirateface._internal.http import open_request as _http_open_request
from pirateface._internal.http import request_json as _http_request_json
from pirateface._internal.http import retryable_status as _retryable_status
from pirateface._internal.http import version as _version
from pirateface._internal.key import read_key as _read_key
from pirateface.client.api.models import Unreachable
from pirateface.config import API

# One dead lookup per half-minute, not one per file: an outage costs 10s once, then fails fast.
UNREACHABLE_FOR = 30.0
_down_until = 0.0

# The site takes .torrent uploads up to 3 MB; the copy it serves adds its trackers and web seeds.
MAX_TORRENT_BYTES = 4_000_000

# Fallback when the site doesn't answer; normally replaced by /api/trackers.
TRACKERS = ["udp://tracker.pirateface.co:6969/announce", "http://tracker.pirateface.co:6969/announce"]


def _mark_down():
    global _down_until
    _down_until = time.monotonic() + UNREACHABLE_FOR


def request(url, timeout, *, method=None, headers=None, data=None):
    """One way to talk to the site: every request carries `User-Agent: pirateface/<version>`, and no
    redirect is ever followed (a credential is never carried to another host)."""
    return _http_open_request(url, timeout, headers=headers, policy=NO_REDIRECTS, method=method, data=data)


def _site_answer(fetch):
    """The memo policy for site answers: an answer is kept for the process, an outage never is. An outage
    (fetch raising Unreachable) starts the UNREACHABLE_FOR latch, during which uncached calls fail fast."""
    answers = {}
    sig = inspect.signature(fetch)

    @functools.wraps(fetch)
    def answer(*args, **kwargs):
        # Bind the call once, and normalize to the full signature with defaults filled in, so that the
        # same request written two ways (e.g. lookup(repo, None, accept_terms=x) vs
        # lookup(repo, accept_terms=x)) shares one cache entry.
        bound = sig.bind(*args, **kwargs)
        bound.apply_defaults()
        memo_key = tuple(sorted(bound.arguments.items()))
        if memo_key not in answers:
            if time.monotonic() < _down_until:
                raise Unreachable(f"could not reach {API}")
            try:
                answers[memo_key] = fetch(*args, **kwargs)
            except Unreachable:
                _mark_down()
                raise
        return answers[memo_key]

    return answer


def _get(url, timeout, limit=None, headers=None):
    """(HTTP status, body) of the site's answer at url; an error answer's body is b"" if it can't be read.

    Raises Unreachable when there is no answer: no connection, or rate limiting, a timeout, a redirect loop
    or a 5xx from a CDN or reverse proxy in front of the site."""
    try:
        with request(url, timeout, headers=headers) as r:
            return r.status, r.read(limit)
    except urllib.error.HTTPError as e:
        if _retryable_status(e.code):
            with e:
                pass
            raise Unreachable(f"could not reach {API}") from e
        error = e
    except Exception as e:  # http.client.HTTPException (truncated body, bad status line) is not an OSError
        raise Unreachable(f"could not reach {API}") from e
    with error:
        with contextlib.suppress(Exception):
            return error.code, error.read(limit)
        return error.code, b""


def _get_json(path, timeout, key=None, parse=json.loads):
    """parse(body) of the site's 2xx answer at path, sent as this account when key is given; None for no answer,
    an error status, or a body parse() rejects."""
    headers = None if key is None else {"Authorization": f"Bearer {key}"}
    with contextlib.suppress(Exception):
        status, body = _http_request_json(f"{API}{path}", timeout, headers=headers, policy=NO_REDIRECTS, parse=parse)
        return body if status < 400 else None
    return None


def _key_headers():
    """The Authorization header of the saved account key, or None when there is no key to send. The header
    is only attached to same-origin requests (see _authorized_get); never prompts."""
    key = _read_key()
    return {"Authorization": f"Bearer {key}"} if key else None


def _authorized_get(path, timeout, *, headers=None, limit=None, accept_terms=None):
    """(HTTP status, body) of path. When accept_terms is given, the flag is sent on the first request:
    the server records the acceptance on a match and serves the answer. A 401 is never retried (it is a
    missing or invalid key, and the parameter cannot change it).

    Authorization is only attached to requests to the same origin: a server answer that names an absolute
    or protocol-relative torrent URL (e.g. a compromised or buggy body) must never carry the key."""
    url = urllib.parse.urljoin(API, path)
    if headers and urllib.parse.urlsplit(url)[:2] != urllib.parse.urlsplit(API)[:2]:
        headers = None
    if accept_terms:
        parts = urllib.parse.urlsplit(url)
        query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        query.append(("accept_terms", accept_terms))
        url = parts._replace(query=urllib.parse.urlencode(query)).geturl()
    return _get(url, timeout, limit, headers=headers)


def _torrent(path, headers=None, accept_terms=None):
    """The .torrent at path (as the API gives it), or None: an answer that there is none (403/404/410 and
    friends) or one over MAX_TORRENT_BYTES. Raises Unreachable."""
    status, data = _authorized_get(path, 30, headers=headers, limit=MAX_TORRENT_BYTES + 1, accept_terms=accept_terms)
    return data if status < 400 and len(data) <= MAX_TORRENT_BYTES else None


VERSION = _version()


def post(key, path, data, timeout, content_type="application/json", parse=json.loads):
    """POST data to the site as this account. Returns (HTTP status, parse(body)); an error status comes back with
    the site's JSON or {"error": reason}. No answer at all raises, and so does a body parse() rejects (an empty
    one, by default)."""
    headers = {"Authorization": f"Bearer {key}", "Content-Type": content_type}
    try:
        return _http_request_json(
            f"{API}{path}", timeout, headers=headers, policy=NO_REDIRECTS, method="POST", data=data, parse=parse
        )
    except urllib.error.HTTPError as e:
        with e:
            try:
                body = json.load(e)
            except Exception:
                return e.code, {"error": e.reason}
            return e.code, body if isinstance(body, dict) else {"error": str(body) if body is not None else e.reason}
