"""Typed answers and the exceptions the client raises."""

import enum
from dataclasses import dataclass


class Status(enum.Enum):
    """What the site said about a repo. FOUND carries the site's entry; the other three are answers with no
    entry. All four are kept as one typed value, never as a dict/enum union the caller has to discriminate."""

    FOUND = "found"
    NOT_LISTED = "not listed"  # a 404
    LICENSE_REQUIRED = "licence terms to accept first"  # the site's own JSON 401/403
    UNUSABLE = "an answer this client cannot use"  # any other 4xx, or JSON that isn't an entry


@dataclass(frozen=True)
class SiteAnswer:
    """One lookup's typed result: `status` discriminates, `entry` is the site's entry only when `status` is
    Status.FOUND. Any other combination is not constructed.

    `error` is the site's own JSON error text on a LICENSE_REQUIRED answer, or None when the body was not
    parseable; `license_status` is the HTTP status of that answer (401 or 403); `terms_url` is any license or
    terms URL carried by that JSON body."""

    status: Status
    entry: dict | None = None
    error: str | None = None
    license_status: int | None = None
    terms_url: str | None = None

    @property
    def found(self):
        return self.status is Status.FOUND

    @property
    def not_listed(self):
        return self.status is Status.NOT_LISTED

    @property
    def license_required(self):
        return self.status is Status.LICENSE_REQUIRED

    @property
    def unusable(self):
        return self.status is Status.UNUSABLE


class Unreachable(Exception):
    """pirateface.co didn't answer: distinct from "this repo isn't listed"."""


class Unreadable(Exception):
    """The site answered, and the answer could not be read. Not an outage: it is never kept as an answer
    and never marks the client down. Distinct from Unreachable on purpose, because _site_answer treats
    every Unreachable as a dead site."""


class LicenseRequired(Exception):
    """The site refused because the license terms are not accepted yet: a 401 (no/invalid key) or a 403
    (not accepted with ?accept_terms=). Carries the status, the site's JSON error text when it had one,
    and any license/terms URL from that JSON body."""

    def __init__(self, status, error, terms_url=None):
        super().__init__(error or f"the site refused the request (HTTP {status})")
        self.status = status
        self.error = error
        self.terms_url = terms_url
