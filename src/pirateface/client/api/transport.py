"""Transport plumbing: base URL, headers, auth, retry/backoff, error mapping."""

import contextlib
import functools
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

    @functools.wraps(fetch)
    def answer(*args, **kwargs):
        memo_key = (args, tuple(sorted(kwargs.items())))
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
            raise Unreachable(f"could not reach {API}") from e
        error = e
    except Exception as e:  # http.client.HTTPException (truncated body, bad status line) is not an OSError
        raise Unreachable(f"could not reach {API}") from e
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
    """The Authorization header of the saved account key, same-origin only (NO_REDIRECTS is enforced by the
    opener), or None when there is no key to send. Never prompts."""
    key = _read_key()
    return {"Authorization": f"Bearer {key}"} if key else None


def _error_message(body):
    """The site's own JSON error text ({"error": "..."}), or None when the body is not that JSON."""
    try:
        answer = json.loads(body)
    except Exception:
        return None
    if isinstance(answer, dict) and isinstance(answer.get("error"), str) and answer["error"].strip():
        return answer["error"]
    return None


def _authorized_get(path, timeout, *, headers=None, limit=None, accept_terms=None):
    """(HTTP status, body) of path. When accept_terms is given, a 403 is retried once with
    ?accept_terms=<id>: the server records the acceptance on a match and serves the answer. A 401 is not
    retried (it is a missing or invalid key, and the parameter cannot change it)."""
    url = urllib.parse.urljoin(API, path)
    status, body = _get(url, timeout, limit, headers=headers)
    if status == 403 and accept_terms:
        parts = urllib.parse.urlsplit(url)
        query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        query.append(("accept_terms", accept_terms))
        status, body = _get(
            parts._replace(query=urllib.parse.urlencode(query)).geturl(), timeout, limit, headers=headers
        )
    return status, body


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
        try:
            return e.code, json.load(e)
        except Exception:
            return e.code, {"error": e.reason}
