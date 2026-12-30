"""Shared thread-local pooled HTTP client for outbound calls (Microsoft Graph,
Teams bot, Microsoft SSO, and the local AI server).

Each worker thread gets its own requests.Session with a keep-alive connection
pool so multi-call flows (SharePoint uploads, Teams lookups, token refreshes)
reuse TCP/TLS connections without sharing mutable Session state across threads.
Retries stay at 0 so each caller owns its retry/backoff/error handling.
"""
import threading

import requests
from requests.adapters import HTTPAdapter

_local = threading.local()

Timeout = requests.Timeout
RequestException = requests.RequestException


def get_session():
    """Return this thread's pooled requests.Session."""
    sess = getattr(_local, "session", None)
    if sess is None:
        sess = requests.Session()
        adapter = HTTPAdapter(pool_connections=10, pool_maxsize=20, max_retries=0)
        sess.mount("https://", adapter)
        sess.mount("http://", adapter)
        _local.session = sess
    return sess


def request(method, url, **kwargs):
    return get_session().request(method, url, **kwargs)


def get(url, **kwargs):
    return request("GET", url, **kwargs)


def post(url, **kwargs):
    return request("POST", url, **kwargs)


def put(url, **kwargs):
    return request("PUT", url, **kwargs)


def delete(url, **kwargs):
    return request("DELETE", url, **kwargs)
