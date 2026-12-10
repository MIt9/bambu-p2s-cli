# Vendored from https://github.com/heyixuan2/bambu-studio-ai
# License: MIT
# Copyright (c) 2026 Yixuan He
#
# Local modifications:
# - Adapted from requests to stdlib urllib.request to avoid extra external dependency

"""The one place the search adapters talk to the network.

Every request names the skill and its repository in the User-Agent, so the sites can
see who is calling and how to reach the maintainer. Transport problems of any kind
(DNS, TLS, timeouts, HTTP errors, a body that isn't JSON) become :class:`SiteError`
with a short reason an agent can repeat to the user.
"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from http import HTTPStatus

USER_AGENT = "bambu-studio-ai (+https://github.com/heyixuan2/bambu-studio-ai)"
_HEADERS = {"User-Agent": USER_AGENT, "Accept": "application/json"}
_POST_HEADERS = {**_HEADERS, "Content-Type": "application/json"}


class SiteError(RuntimeError):
    """A model site could not be searched; the message says why in a few words."""


def get_json(url: str, *, params: Mapping[str, str | int], timeout: float) -> object:
    """GET ``url`` with query ``params`` and return the decoded JSON body.

    Raises:
        SiteError: the request failed, timed out, or did not return JSON.
    """
    qs = urllib.parse.urlencode(dict(params))
    full_url = f"{url}?{qs}" if qs else url
    req = urllib.request.Request(full_url, headers=_HEADERS)
    return _send(req, timeout=timeout, accept_bad_request=False)


def post_json(url: str, *, payload: Mapping[str, object], timeout: float) -> object:
    """POST ``payload`` as JSON to ``url`` and return the decoded JSON body.

    A 400 answer with a JSON body is returned rather than raised: GraphQL servers
    report query errors that way, and the caller can then say what went wrong.

    Raises:
        SiteError: the request failed, timed out, or did not return JSON.
    """
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=_POST_HEADERS, method="POST")
    return _send(req, timeout=timeout, accept_bad_request=True)


def _send(req: urllib.request.Request, *, timeout: float, accept_bad_request: bool) -> object:
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            status = response.status
            body = response.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        if accept_bad_request and status == HTTPStatus.BAD_REQUEST:
            body = exc.read()
        else:
            raise SiteError(f"HTTP {status}") from exc
    except (urllib.error.URLError, TimeoutError, socket.timeout) as exc:
        raise SiteError(_describe(exc, timeout)) from exc

    try:
        document: object = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise SiteError(f"HTTP {status}, response was not JSON") from exc
    return document


def _describe(exc: Exception, timeout: float) -> str:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return f"no answer within {timeout:g} s"
    if isinstance(exc, urllib.error.URLError):
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            return f"no answer within {timeout:g} s"
        return "could not connect (offline, DNS or TLS problem)"
    return f"request failed: {type(exc).__name__}"
