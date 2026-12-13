"""Browser-usable gateway for DeepSeek Harness Web (DSH) sandboxes.

This is the control + data plane in front of the agent-sandbox CRDs.  It is a
single teaching-friendly module with three jobs:

* **Users** -- create a ``SandboxClaim`` over a warm pool, mint a bearer token
  (only its SHA-256 is stored, as a claim annotation), report derived state,
  and delete the claim (which cascades the sandbox and its PVC).
* **Browser sessions** -- exchange a user token for an HttpOnly session cookie
  whose value is an opaque, server-side session id (the user and expiry live in
  memory) so the DSH UI can be opened in a browser at ``/u/<user>/``.  Browser
  requests authenticate with that cookie; automation can keep using
  ``Authorization: Bearer <token>``.  Sessions are revoked on logout, user
  deletion, recreate and expiry, and a cookie is never accepted as a bearer
  token (nor the other way around).
* **Reverse proxy** -- HTTP (including SSE) and WebSocket proxying to the
  sandbox's DSH Web server on ``:3080``.  DSH itself is cookie-gated: the
  gateway scrapes the launch token from the pod logs, performs the ``?token=``
  handshake server-side, caches the resulting ``dsh-auth-*`` cookie, and
  injects it upstream.  The browser never sees the launch or bearer token.

A background sweeper suspends sandboxes idle for ``IDLE_TIMEOUT`` seconds.
Suspending deletes the pod only; the PVC (and the user's state) survives.

Deliberately NOT production code: single replica, in-memory state and token
cache, no TLS termination, and launch-token discovery by log scraping.

Run locally with::

    uvicorn gateway:create_app --factory --host 0.0.0.0 --port 8080

The factory signature (``Settings``, ``Kubernetes``, an httpx client and the
websockets connector are all injectable) is what makes the test suite
cluster-free.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import html
import json
import math
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import (
    parse_qs,
    parse_qsl,
    quote,
    unquote_plus,
    urlencode,
    urlsplit,
    urlunsplit,
)

import anyio
import httpx
import websockets
from kubernetes import client as k8s_client
from kubernetes import config as k8s_config
from kubernetes.client.exceptions import ApiException
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.requests import ClientDisconnect, Request
from starlette.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket

# --- Kubernetes / DSH constants -------------------------------------------

GROUP, VERSION = "extensions.agents.x-k8s.io", "v1beta1"
CORE_GROUP = "agents.x-k8s.io"
TOKEN_ANNOTATION = "aaas.example.com/token-sha256"
# Ownership marker: the gateway shares its namespace with claims applied by
# hand (the resource-layer walkthrough in the example README).  Every claim is
# named "dsh-<user>", so without an explicit marker the sweeper cannot tell its
# own users from a claim someone created manually.
MANAGED_ANNOTATION = "aaas.example.com/managed-by"
MANAGED_BY = "dsh-gateway"
POD_NAME_ANNOTATION = "agents.x-k8s.io/pod-name"
USER_LABEL = "sandbox.users.io/dsh-user"

# RFC 1123 label: lowercase alphanumerics and "-", must start/end alphanumeric.
# The claim name is "dsh-<user>", so cap the user part to keep the claim a
# valid Kubernetes object name.
DNS1123_LABEL = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
MAX_USER_LEN = 63 - len("dsh-")

# Headers a proxy must not forward in either direction (RFC 7230 section 6.1).
HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# SSE comment line emitted when a proxied event stream goes quiet.  Comments
# start with ":" and carry no event, so EventSource readers ignore the frame.
SSE_KEEPALIVE_FRAME = b": keepalive\n\n"
# Bounded hand-off between the upstream reader and the relay loop.  Keepalive
# frames queue here too, so the bound must be larger than a normal burst to
# avoid stalling the upstream read.
SSE_QUEUE_CHUNKS = 64
# Headers the gateway owns: never forwarded from the browser, overwritten with
# the gateway's own view of the connection instead.
OWNED_REQUEST_HEADERS = HOP_BY_HOP | {
    "authorization",
    "cookie",
    "host",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-port",
    "x-forwarded-proto",
    "x-real-ip",
}

# Default session cookie names.  ``__Host-`` is only legal over HTTPS and pins
# the cookie to Path=/ with no Domain attribute; the insecure default keeps the
# example usable over plain HTTP behind a port-forward.
DEFAULT_COOKIE_NAME = "dsh_gw_session"
SECURE_COOKIE_NAME = "__Host-dsh_gw_session"

# Header prefixes a client must never be able to smuggle upstream.  The gateway
# derives its own X-Forwarded-* values from the connection; anything the browser
# sends with these names is attacker-controlled and is dropped in both the HTTP
# and WebSocket proxy paths.
FORWARDING_HEADER_PREFIXES = ("x-forwarded-", "x-auth-request-")
FORWARDING_HEADERS = frozenset({"forwarded"})

_DSH_WEB_LINE = re.compile(r"dsh web:\s+(?P<url>https?://\S+)")


class UserExists(Exception):
    """The claim already exists (a 409 from the API server)."""


class BodyTooLarge(Exception):
    """The request body exceeded ``MAX_BODY_MB``."""


class HandshakeError(Exception):
    """DSH's launch token or auth cookie could not be obtained."""


class SandboxUnavailable(Exception):
    """The sandbox is not (yet) ready to serve traffic."""


class UpstreamError(Exception):
    """The upstream DSH connection failed."""


# nginx's "client closed request": the peer went away before it could be
# answered, so no status is ever delivered.
CLIENT_CLOSED_REQUEST = 499


# --- Pure helpers (unit-testable without an app) --------------------------


def valid_user(user: str) -> bool:
    """A user is usable as a claim-name suffix (dns-1123 label, length-capped)."""
    return (
        isinstance(user, str)
        and len(user) <= MAX_USER_LEN
        and DNS1123_LABEL.fullmatch(user) is not None
    )


def claim_name(user: str) -> str:
    return f"dsh-{user}"


def claim_user(claim: dict) -> str:
    return claim["metadata"]["name"].removeprefix("dsh-")


def gateway_managed(claim: dict) -> bool:
    """True only for claims this gateway created.

    The sweeper must not suspend claims it does not own: a claim applied from
    a resource-layer manifest (e.g. ``30-claim-alice.yaml``) has the same
    ``dsh-<user>`` name but no ownership marker, and suspending it deletes a
    pod the operator is using.
    """
    annotations = (claim.get("metadata") or {}).get("annotations") or {}
    return annotations.get(MANAGED_ANNOTATION) == MANAGED_BY


def condition(obj: dict, ctype: str) -> bool:
    for c in (obj.get("status") or {}).get("conditions", []):
        if c.get("type") == ctype:
            return c.get("status") == "True"
    return False


def derive_state(sandbox: dict | None) -> str:
    """The state machine a platform shows users (mode x conditions)."""
    if sandbox is None:
        return "Provisioning"
    mode = sandbox.get("spec", {}).get("operatingMode", "Running")
    if mode == "Suspended":
        return "Suspended" if condition(sandbox, "Suspended") else "Suspending"
    return "Ready" if condition(sandbox, "Ready") else "Waking"


def advertises_user(sandbox: dict | None, container: str = "dsh-web") -> bool:
    """True when the sandbox's pod template can compose a per-user public URL.

    The image entrypoint composes ``--public-url`` from
    ``DSH_PUBLIC_SCHEME``/``DSH_PUBLIC_HOST``/``DSH_USER``. A sandbox created
    before that contract has no ``DSH_USER`` env in its pod template, so
    recreating its pod cannot advertise the gateway URL and the documented
    template rollout must patch the spec first.
    """
    pod_spec = (sandbox or {}).get("spec", {}).get("podTemplate", {}).get("spec", {}) or {}
    containers = pod_spec.get("containers") or []
    for candidate in containers:
        if (candidate or {}).get("name") != container:
            continue
        for entry in candidate.get("env") or []:
            if (entry or {}).get("name") == "DSH_USER":
                return True
    return False


def parse_timestamp(value) -> datetime | None:
    """Parse a Kubernetes RFC 3339 timestamp, or None when it is absent."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def sessions_running(payload) -> bool | None:
    """Read DSH's ``session/list`` result: is any agent still running?

    The answer travels in DSH's Connection RPC envelope::

        {"type": "server-response", "rpcId": "...",
         "result": {"ok": true, "value": {"items": [{"running": true}, ...]}}}

    An RPC that failed (``ok: false``) is **unknown**, never "idle": the gateway
    could not ask the question, so it cannot authorize deleting the pod.
    Returns ``None`` for any shape this gateway does not understand (an older
    DSH without the field, a future envelope), which the caller must treat as
    unknown.  A well-formed empty list is a definite ``False``: no session can
    be running in a sandbox that has none.
    """
    if not isinstance(payload, dict):
        return None
    if "result" in payload:  # server-response envelope
        result = payload.get("result")
        if not isinstance(result, dict) or result.get("ok") is not True:
            return None
        payload = result.get("value")
        if not isinstance(payload, dict):
            return None
    sessions = payload.get("items", payload.get("sessions"))
    if not isinstance(sessions, list):
        return None
    return any(isinstance(row, dict) and row.get("running") is True for row in sessions)


def token_matches(claim: dict, token: str | None) -> bool:
    """Timing-safe check of a user token against the stored SHA-256."""
    want = (claim.get("metadata", {}).get("annotations") or {}).get(TOKEN_ANNOTATION, "")
    if not token or not want:
        return False
    got = hashlib.sha256(token.encode()).hexdigest()
    return secrets.compare_digest(got, want)


def parse_dsh_launch_token(logs: str) -> str | None:
    """Return the token from the last ``dsh web: http://...?token=...`` line.

    DSH prints the launch URL once at startup.  We scan the tail of the pod log
    and keep the last match so a restarted process (which prints a new token)
    wins over the stale one.
    """
    token = None
    for line in (logs or "").splitlines():
        match = _DSH_WEB_LINE.search(line)
        if not match:
            continue
        values = parse_qs(urlsplit(match.group("url")).query).get("token")
        if values and values[0]:
            token = values[0]
    return token


def extract_dsh_cookies(set_cookie_headers: list[str]) -> str:
    """Join the ``dsh-auth-*`` pairs from Set-Cookie headers into a Cookie value."""
    pairs = []
    for raw in set_cookie_headers:
        first = raw.split(";", 1)[0]
        name, sep, value = first.partition("=")
        name = name.strip()
        if sep and name.startswith("dsh-auth-"):
            pairs.append(f"{name}={value.strip()}")
    return "; ".join(pairs)


def same_origin(headers) -> bool:
    """True when Origin (or Referer) names the same authority as Host."""
    host = (headers.get("host") or "").strip().lower()
    origin = headers.get("origin")
    if origin:
        return urlsplit(origin).netloc.lower() == host
    referer = headers.get("referer")
    if referer:
        return urlsplit(referer).netloc.lower() == host
    return False


def browser_proto(headers) -> str:
    """The scheme the browser used for this request: ``http`` or ``https``.

    The gateway speaks plain HTTP to uvicorn, so ``request.url.scheme`` is
    ``http`` no matter how the browser connected.  Behind a TLS-terminating
    entry point that answer is wrong, and it is also unanswerable from the
    connection: the gateway deliberately dials the pod rather than the public
    Service, so no authority in the request names the public scheme.
    ``X-Forwarded-Proto`` is the declaration for that leg (oauth2-proxy and
    Traefik set it; ``TRUSTED_PROXY_HOPS`` already trusts the forwarding chain
    they touch).  Only its first entry is read: it is the scheme the outermost
    proxy received from the browser, and only a direct path (no proxy) makes it
    client-controlled.

    This value is forwarded to DSH as the *scheme of the public authority*, and
    only that: it must never be used to pick the gateway's own TLS handling,
    which stays keyed on the real connection (``COOKIE_SECURE``).

    It matters because DSH's ``/api`` trust fence compares ``Host`` against
    its accepted authorities **under the Origin's scheme**
    (``isTrustedApiRequest`` in dsh-client-connection).  A browser page served
    over HTTPS sends ``Origin: https://HOST``; a mismatch against the port-less
    ``DSH_TRUSTED_HOSTS`` entry is 403 for every API call, including the
    ``/api/remote.mux`` WebSocket, however correct the proxy is.
    """
    first = (headers.get("x-forwarded-proto") or "").split(",", 1)[0].strip().lower()
    return "https" if first == "https" else "http"


def strip_forwarding_header(name: str) -> bool:
    """True for client-supplied identity/forwarding headers we never forward.

    ``X-Forwarded-User`` and ``X-Auth-Request-*`` carry identities an
    authenticating proxy or the gateway itself owns; ``Forwarded`` /
    ``X-Forwarded-*`` describe the hop chain.  Forwarding any of them lets a
    browser spoof its origin, its client address (the one DSH records for
    ``X-Forwarded-For``-based rules) or a trusted SSO user upstream.
    """
    lowered = name.lower()
    if lowered in FORWARDING_HEADERS:
        return True
    return lowered.startswith(FORWARDING_HEADER_PREFIXES)


def client_identity(headers, client, trusted_hops: int = 0) -> str:
    """The rate-limit bucket for a request.

    ``headers`` may be a Starlette ``Headers`` (case-insensitive) or a plain
    ``dict`` (as the unit tests pass); the lookup normalises both.

    ``X-Forwarded-For`` is client-controlled: a caller can send any value,
    and a bogus one yields a fresh rate-limit bucket per request.  Trust it
    only for the hops an operator declares in ``TRUSTED_PROXY_HOPS``: each
    trusted proxy appends one entry, so ``parts[-trusted_hops]`` is the
    address the outermost trusted proxy saw.  With the default of 0 (no
    proxy in front of the gateway - the base manifests expose a bare
    ClusterIP) the header is ignored entirely and the socket peer is used.
    A header shorter than the declared hop count is not trusted at all:
    falling back to its first entry would hand the bucket back to the caller.
    """
    peer = getattr(client, "host", None) or "unknown"
    if trusted_hops <= 0:
        return peer
    raw = next(
        (value for key, value in headers.items() if key.lower() == "x-forwarded-for"),
        None,
    )
    forwarded = raw.strip() if isinstance(raw, str) else ""
    if not forwarded:
        return peer
    parts = [part.strip() for part in forwarded.split(",") if part.strip()]
    if len(parts) >= trusted_hops:
        return parts[-trusted_hops]
    return peer


def rewrite_location(location: str, user: str) -> str:
    """Prefix absolute-path redirects so the browser stays under ``/u/<user>/``."""
    if not location.startswith("/") or location.startswith("//"):
        return location
    parts = urlsplit(location)
    prefix = f"/u/{user}"
    if parts.path == prefix or parts.path.startswith(f"{prefix}/"):
        return location
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key != "token"
    ]
    return urlunsplit(("", "", prefix + parts.path, urlencode(query), parts.fragment))


def filtered_query(query_string: str) -> str:
    """Drop ``?token=`` before a request is sent upstream.

    The remaining query is forwarded byte-for-byte.  DSH's combined-module
    URLs look like ``plugins/??@deepseek-ai/dsh-client-modules/client.js`` —
    the raw query itself begins with ``?`` and DSH routes it verbatim.
    Re-encoding through ``parse_qsl``/``urlencode`` turns that into ``%3F…``,
    the upstream answers 404, and the client boot dies with "HTML did not
    preload @deepseek-ai/dsh-client-modules/client.js".
    """
    if not query_string:
        return ""
    kept = []
    for part in query_string.split("&"):
        if unquote_plus(part.split("=", 1)[0]) == "token":
            continue
        kept.append(part)
    return "&".join(kept)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def _env_allowlist(name: str) -> frozenset[str] | None:
    """Parse a comma-separated header allowlist; unset means "denylist mode"."""
    raw = os.environ.get(name)
    if raw is None:
        return None
    return frozenset(part.strip().lower() for part in raw.split(",") if part.strip())


# --- Settings --------------------------------------------------------------


@dataclass(frozen=True)
class Settings:
    """Runtime configuration, read from the environment by default.

    Defaults are the demo values from the example manifests.  Everything is
    injected into ``create_app`` so tests never need the environment or a
    cluster.
    """

    namespace: str = "dsh-demo"
    pool: str = "dsh-pool"
    idle_timeout: int = 60
    wake_timeout: int = 120
    dsh_port: int = 3080
    dsh_container: str = "dsh-web"
    dsh_log_tail_lines: int = 2000
    cookie_name: str = DEFAULT_COOKIE_NAME
    cookie_secure: bool = False
    cookie_max_age: int = 7 * 24 * 60 * 60
    max_body_bytes: int = 32 * 1024 * 1024
    http_timeout: float = 300.0
    sweep_interval: float = 15.0
    # Upper bound, in seconds, for the single Kubernetes API call behind
    # GET /readyz. Kept small so a dead API fails the probe quickly.
    ready_check_timeout: float = 2.0
    # Connection retries while a Ready pod is still binding its port.
    upstream_attempts: int = 3
    upstream_retry_delay: float = 1.0
    # Optional identity header (e.g. "X-Forwarded-User") set by an authenticating
    # reverse proxy such as oauth2-proxy. When configured, requests carrying a
    # valid user in this header are treated as authenticated (SSO); unset (None)
    # disables SSO entirely and the header is never trusted.
    auth_proxy_header: str | None = None
    # Abuse controls. AUTH_RATE_LIMIT applies to the unauthenticated auth routes
    # (POST /users and POST /login) per client and window; 0 disables it.
    auth_rate_limit: int = 30
    auth_rate_window: int = 60
    # Reverse proxies in front of the gateway that append to X-Forwarded-For.
    # 0 (the default) ignores the header: the socket peer is the only client
    # identity that cannot be forged. Set it to the real hop count, e.g. 1
    # behind one ingress; the header is still never trusted beyond it.
    trusted_proxy_hops: int = 0
    # Scheme the *deployment* serves browsers on, used only where no request is
    # available to carry one: the idle sweeper's DSH activity probe reports it
    # as X-Forwarded-Proto. None derives it from cookie_secure in __post_init__
    # (an HTTPS deployment is exactly one with a Secure cookie); an explicit
    # value only matters for an exotic split, e.g. Secure cookies behind an
    # HTTP loopback. It never overrides a browser request's own scheme, which
    # is browser_proto()'s job.
    browser_proto: str | None = None
    # When set, signup requires this invite code (form field ``invite`` or the
    # ``X-Signup-Invite`` header). None keeps signup open, as in the demo.
    signup_invite_code: str | None = None
    # Optional allowlist of client request headers to forward upstream. None
    # keeps the default denylist behavior; a set (possibly empty) forwards only
    # the named headers (plus the gateway's own X-Forwarded-* values).
    upstream_header_allowlist: frozenset[str] | None = None
    # Concurrent proxied requests per user before 503/1011 is returned.
    max_in_flight_per_user: int = 32
    # Largest WebSocket message accepted from DSH, in bytes. Browser-to-DSH
    # frames are bounded by the ASGI server's own WebSocket limit.
    ws_max_message_bytes: int = 16 * 1024 * 1024
    # Ask DSH whether an agent is still running before suspending an idle
    # sandbox. Browser traffic alone cannot answer that: a closed tab or a
    # sleeping laptop ends every proxied request while DSH keeps working, so
    # without this probe the sweeper would delete the pod mid-turn. Off falls
    # back to the browser-only heuristic.
    session_activity_probe: bool = True
    # Upper bound, in seconds, for one DSH session/list probe. It sits on the
    # sweeper's critical path, so it is kept well below SWEEP_INTERVAL.
    session_probe_timeout: float = 5.0
    # Idle keepalive for proxied SSE responses, in seconds.  Intermediaries
    # (Cloudflare closes a silent connection after ~100 s) and any proxy with a
    # read timeout cut an event stream that stops writing, and DSH's HMR channel
    # only writes a frame when the plugin graph changes.  A comment frame is
    # part of the SSE wire format and ignored by EventSource, so it keeps the
    # stream warm without changing what the browser sees.  0 disables it.
    sse_keepalive_interval: float = 15.0

    def __post_init__(self) -> None:
        if self.browser_proto is None:
            # Frozen dataclass: only the initializer may still write.
            object.__setattr__(self, "browser_proto", "https" if self.cookie_secure else "http")

    @classmethod
    def from_env(cls) -> Settings:
        cookie_secure = _env_bool("COOKIE_SECURE", False)
        allow_insecure = _env_bool("ALLOW_INSECURE_COOKIES", False)
        if not cookie_secure and not allow_insecure:
            raise RuntimeError(
                "refusing to start with an insecure session cookie: set "
                "COOKIE_SECURE=true behind TLS, or ALLOW_INSECURE_COOKIES=1 "
                "for a local plain-HTTP demo"
            )
        cookie_name = os.environ.get("COOKIE_NAME") or (
            SECURE_COOKIE_NAME if cookie_secure else DEFAULT_COOKIE_NAME
        )
        return cls(
            namespace=os.environ.get("NAMESPACE", "dsh-demo"),
            pool=os.environ.get("POOL", "dsh-pool"),
            idle_timeout=_env_int("IDLE_TIMEOUT", 60),
            wake_timeout=_env_int("WAKE_TIMEOUT", 120),
            dsh_port=_env_int("DSH_PORT", 3080),
            dsh_container=os.environ.get("DSH_CONTAINER", "dsh-web"),
            dsh_log_tail_lines=_env_int("DSH_LOG_TAIL_LINES", 2000),
            cookie_name=cookie_name,
            cookie_secure=cookie_secure,
            cookie_max_age=_env_int("COOKIE_MAX_AGE", 7 * 24 * 60 * 60),
            max_body_bytes=_env_int("MAX_BODY_MB", 32) * 1024 * 1024,
            http_timeout=_env_float("HTTP_TIMEOUT", 300.0),
            sweep_interval=_env_float("SWEEP_INTERVAL", 15.0),
            ready_check_timeout=_env_float("READY_CHECK_TIMEOUT", 2.0),
            auth_proxy_header=os.environ.get("AUTH_PROXY_HEADER") or None,
            auth_rate_limit=_env_int("AUTH_RATE_LIMIT", 30),
            auth_rate_window=_env_int("AUTH_RATE_WINDOW", 60),
            trusted_proxy_hops=_env_int("TRUSTED_PROXY_HOPS", 0),
            signup_invite_code=os.environ.get("SIGNUP_INVITE_CODE") or None,
            upstream_header_allowlist=_env_allowlist("UPSTREAM_HEADER_ALLOWLIST"),
            max_in_flight_per_user=_env_int("MAX_IN_FLIGHT_PER_USER", 32),
            ws_max_message_bytes=_env_int("WS_MAX_MESSAGE_BYTES", 16 * 1024 * 1024),
            session_activity_probe=_env_bool("SESSION_ACTIVITY_PROBE", True),
            session_probe_timeout=_env_float("SESSION_PROBE_TIMEOUT", 5.0),
            sse_keepalive_interval=_env_float("SSE_KEEPALIVE_INTERVAL", 15.0),
        )


# --- Kubernetes adapter ----------------------------------------------------
#
# The official Kubernetes client is synchronous.  Every call is pushed onto a
# worker thread with anyio.to_thread so it never blocks the event loop.  The
# client and its credentials are loaded lazily, on the first real call: that
# keeps ``GET /healthz`` (and importing this module) cluster-free, while
# ``GET /readyz`` pays for exactly one bounded call.


class Kubernetes:
    """Thin async wrapper over the sync CustomObjects/CoreV1 API clients."""

    def __init__(self, namespace: str = "dsh-demo"):
        self.namespace = namespace
        self._crd: k8s_client.CustomObjectsApi | None = None
        self._core: k8s_client.CoreV1Api | None = None
        # anyio.to_thread runs _call() on a worker pool, so the lazy init can be
        # entered concurrently. Serialise it: without the lock one thread can
        # observe _crd set while _core is still None and return a None client.
        self._clients_lock = threading.Lock()

    def _clients(self):
        if self._crd is None or self._core is None:
            with self._clients_lock:
                if self._crd is None or self._core is None:
                    try:
                        k8s_config.load_incluster_config()
                    except k8s_config.ConfigException:
                        k8s_config.load_kube_config()
                    self._crd = k8s_client.CustomObjectsApi()
                    self._core = k8s_client.CoreV1Api()
        return self._crd, self._core

    async def _call(self, which: str, method: str, *args, **kwargs):
        def op():
            crd, core = self._clients()
            target = crd if which == "crd" else core
            return getattr(target, method)(*args, **kwargs)

        return await anyio.to_thread.run_sync(op)

    # -- claims ------------------------------------------------------------

    async def get_claim(self, user: str) -> dict | None:
        try:
            return await self._call(
                "crd",
                "get_namespaced_custom_object",
                GROUP,
                VERSION,
                self.namespace,
                "sandboxclaims",
                claim_name(user),
            )
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise

    async def create_claim(self, user: str, token_hash: str, pool: str) -> None:
        body = {
            "apiVersion": f"{GROUP}/{VERSION}",
            "kind": "SandboxClaim",
            "metadata": {
                "name": claim_name(user),
                "annotations": {
                    TOKEN_ANNOTATION: token_hash,
                    MANAGED_ANNOTATION: MANAGED_BY,
                },
            },
            "spec": {
                "warmPoolRef": {"name": pool},
                "additionalPodMetadata": {"labels": {USER_LABEL: user}},
            },
        }
        try:
            await self._call(
                "crd",
                "create_namespaced_custom_object",
                GROUP,
                VERSION,
                self.namespace,
                "sandboxclaims",
                body,
            )
        except ApiException as exc:
            if exc.status == 409:
                raise UserExists(user) from exc
            raise

    async def delete_claim(self, user: str) -> None:
        try:
            await self._call(
                "crd",
                "delete_namespaced_custom_object",
                GROUP,
                VERSION,
                self.namespace,
                "sandboxclaims",
                claim_name(user),
            )
        except ApiException as exc:
            if exc.status != 404:  # already gone => idempotent success
                raise

    async def list_claims(self) -> list[dict]:
        result = await self._call(
            "crd",
            "list_namespaced_custom_object",
            GROUP,
            VERSION,
            self.namespace,
            "sandboxclaims",
        )
        return result.get("items", [])

    async def check_api(self, timeout: float = 2.0) -> None:
        """One bounded, cheap API call for ``GET /readyz``.

        A one-item claim list proves both that the API server is reachable and
        that the ServiceAccount can still read the CRDs the gateway needs.
        Raises on failure; the readiness handler maps that to 503.
        """
        await self._call(
            "crd",
            "list_namespaced_custom_object",
            GROUP,
            VERSION,
            self.namespace,
            "sandboxclaims",
            limit=1,
            _request_timeout=timeout,
        )

    # -- sandboxes ---------------------------------------------------------

    async def get_sandbox(self, name: str) -> dict | None:
        try:
            return await self._call(
                "crd",
                "get_namespaced_custom_object",
                CORE_GROUP,
                VERSION,
                self.namespace,
                "sandboxes",
                name,
            )
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise

    async def patch_operating_mode(self, name: str, mode: str) -> None:
        await self._call(
            "crd",
            "patch_namespaced_custom_object",
            CORE_GROUP,
            VERSION,
            self.namespace,
            "sandboxes",
            name,
            {"spec": {"operatingMode": mode}},
        )

    async def patch_token(self, user: str, token_hash: str) -> None:
        await self._call(
            "crd",
            "patch_namespaced_custom_object",
            GROUP,
            VERSION,
            self.namespace,
            "sandboxclaims",
            claim_name(user),
            {"metadata": {"annotations": {TOKEN_ANNOTATION: token_hash}}},
        )

    # -- pods and logs -----------------------------------------------------

    async def get_pod(self, name: str) -> dict | None:
        try:
            pod = await self._call("core", "read_namespaced_pod", name, self.namespace)
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise
        # CoreV1Api returns a V1Pod model while every other call in this module
        # (CRD calls, fakes in tests) yields a dict. Normalise at the boundary
        # so callers can keep using ``pod.get(...)``.
        return k8s_client.ApiClient().sanitize_for_serialization(pod)

    async def read_pod_logs(self, name: str, container: str, tail_lines: int) -> str:
        result = await self._call(
            "core",
            "read_namespaced_pod_log",
            name,
            self.namespace,
            container=container,
            tail_lines=tail_lines,
        )
        return result or ""


# --- Gateway ---------------------------------------------------------------


@dataclass(frozen=True)
class Session:
    """A browser session stored server-side, keyed by an opaque random id.

    The cookie only carries the id; the user and the expiry stay in memory, so
    a cookie can never be edited into another user's credentials and a stolen
    token is not recoverable from the browser.
    """

    user: str
    expires_at: float


@dataclass
class GatewayState:
    """In-memory, per-process state (single replica by design)."""

    last_activity: dict[str, float] = field(default_factory=dict)
    in_flight: dict[str, int] = field(default_factory=dict)
    maintenance: dict[str, bool] = field(default_factory=dict)
    # (user, pod UID, browser Host) -> "dsh-auth-a=...; dsh-auth-b=..."
    handshake: dict[tuple[str, str, str], str] = field(default_factory=dict)
    # Opaque session id -> server-side session (user + expiry).
    sessions: dict[str, Session] = field(default_factory=dict)
    # Auth rate limiting: client -> (window start, attempts in window).
    auth_rate: dict[str, tuple[float, int]] = field(default_factory=dict)
    # Sandbox names already checked for a per-user advertised URL (memo for
    # ``_ensure_sandbox_identity``; correctness does not depend on it).
    identity: set[str] = field(default_factory=set)
    # Sandbox name -> lock serializing that check/roll across requests.
    identity_locks: dict[str, asyncio.Lock] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class Gateway:
    """Route handlers plus the state machine they share."""

    def __init__(
        self,
        settings: Settings,
        k8s,
        http_client: httpx.AsyncClient,
        ws_connect,
    ):
        self.settings = settings
        self.k8s = k8s
        self.http = http_client
        self.ws_connect = ws_connect
        self.state = GatewayState()

    # -- credentials -------------------------------------------------------

    def session_for(self, sid: str | None) -> Session | None:
        """Look up a live session, dropping it when it has expired."""
        if not sid:
            return None
        session = self.state.sessions.get(sid)
        if session is None:
            return None
        if session.expires_at <= time.time():
            self.state.sessions.pop(sid, None)
            return None
        return session

    def revoke_session(self, sid: str | None) -> None:
        if sid:
            self.state.sessions.pop(sid, None)

    def revoke_sessions(self, user: str) -> None:
        for sid in [key for key, session in self.state.sessions.items() if session.user == user]:
            self.state.sessions.pop(sid, None)

    def credentials(self, headers, cookies) -> tuple[str | None, str | None]:
        """Return ``(token, session_user)``; bearer wins over the session cookie.

        A bearer token is never resolved from a cookie and a session id is never
        accepted as a bearer token.  An unknown or expired session is treated as
        anonymous (and the expired entry is dropped).
        """
        auth = headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            return auth[7:].strip(), None
        session = self.session_for(cookies.get(self.settings.cookie_name))
        if session is None:
            return None, None
        return None, session.user

    def remote_user(self, headers) -> str | None:
        """The user asserted by a trusted reverse proxy, when SSO is enabled.

        Honored only when ``auth_proxy_header`` is configured, and only when the
        value is a valid dns-1123 label — a spoofed or malformed value is never
        trusted.
        """
        name = self.settings.auth_proxy_header
        if not name:
            return None
        raw = (headers.get(name) or "").strip()
        return raw if valid_user(raw) else None

    def sso_claim_bound(self, claim: dict | None, user: str) -> bool:
        """True only for a claim this gateway minted for ``user``.

        The SSO header alone is not a credential: it is an assertion from a
        trusted hop that the proxy already authenticated this request.  What
        makes it usable here is the claim's server-side marker: ``create_claim``
        stamps ``aaas.example.com/token-sha256`` with a random token only this
        gateway ever generated, so a claim carrying it is one this gateway
        provisioned for a gateway user.  Claims without the marker (applied by
        hand from the resource-layer manifests, or created by another tool)
        are never reachable through the SSO identity header: fail closed rather
        than let any identity header select an arbitrary tenant.
        """
        if not valid_user(user) or claim is None:
            return False
        annotations = (claim.get("metadata") or {}).get("annotations") or {}
        return bool(annotations.get(TOKEN_ANNOTATION))

    def _authorized(
        self,
        claim: dict,
        token: str | None,
        session_user: str | None,
        user: str,
        remote: str | None = None,
    ) -> bool:
        if remote is not None:
            # Identity asserted by the authenticating proxy.  It still has to
            # name a claim this gateway minted (see ``sso_claim_bound``): the
            # header alone authorizes nothing, and it never falls through to
            # a bearer/cookie check for a *different* user.
            return remote == user and self.sso_claim_bound(claim, user)
        if session_user is not None:
            return session_user == user  # server-side session bound to this user
        return token_matches(claim, token)

    async def _sso_session(self, remote: str, headers, cookies, response: Response) -> dict | None:
        """Provision ``remote`` idempotently and mint/refresh a session.

        The authenticating proxy has already verified ``remote``, so it is
        trusted to NAME a user.  What authorizes that name is the claim this
        gateway minted for it: ``sso_claim_bound``.  A brand-new user is
        provisioned (claim created, token minted); a claim the gateway did not
        mint is refused (``None``) rather than adopted, because adopting it
        would let any identity header select an arbitrary tenant.  A still-valid
        session for the same user is reused untouched.  Provisioning is
        non-blocking: the sandbox is awaited by the proxy path
        (``_resolve_sandbox``), so the landing page can report "Provisioning"
        instead of stalling for ``WAKE_TIMEOUT``.

        The marker token is NEVER rotated for an existing claim: it is the
        server-side identity of that claim, and the browser authenticates with
        the gateway session cookie, not with it.  Rotating it on every visit
        would let a spoofed identity header take over a claim an operator had
        bound to a different identity.
        """
        claim = await self.k8s.get_claim(remote)
        sid = cookies.get(self.settings.cookie_name)
        session = self.session_for(sid)
        if session is not None:
            if session.user != remote:
                # A session for another identity never authorizes this user.
                self.revoke_session(sid)
            elif claim is not None and self.sso_claim_bound(claim, remote):
                return claim
        if claim is not None:
            if not self.sso_claim_bound(claim, remote):
                # Not ours: never adopt it just because the proxy said so.
                return None
            self.set_session(response, remote)
            await self._touch(remote)
            return claim
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        try:
            await self.k8s.create_claim(remote, token_hash, self.settings.pool)
        except UserExists:
            # Lost a concurrent signup race: use the winner's claim, never
            # rotate its marker.
            claim = await self.k8s.get_claim(remote)
            if claim is None or not self.sso_claim_bound(claim, remote):
                return None
        else:
            await self._touch(remote)
            claim = await self.k8s.get_claim(remote)
        self.set_session(response, remote)
        return claim

    @staticmethod
    def _mutation_from_cookie(headers, method: str, cookie_user: str | None) -> bool:
        return (
            cookie_user is not None
            and method.upper() not in SAFE_METHODS
            and not same_origin(headers)
        )

    def set_session(self, response: Response, user: str) -> str:
        """Mint an opaque server-side session and set the browser cookie."""
        sid = secrets.token_urlsafe(32)
        self.state.sessions[sid] = Session(
            user=user,
            expires_at=time.time() + self.settings.cookie_max_age,
        )
        response.set_cookie(
            self.settings.cookie_name,
            sid,
            max_age=self.settings.cookie_max_age,
            path="/",
            httponly=True,
            samesite="lax",
            secure=self.settings.cookie_secure,
        )
        return sid

    # -- abuse controls ----------------------------------------------------

    def _rate_limit(self, request: Request) -> Response | None:
        """Return a 429 response when this client is over the auth budget."""
        limit = self.settings.auth_rate_limit
        if limit <= 0:
            return None
        window = max(1, self.settings.auth_rate_window)
        key = client_identity(request.headers, request.client, self.settings.trusted_proxy_hops)
        now = time.time()
        bucket = self.state.auth_rate.get(key)
        if bucket is None or now - bucket[0] >= window:
            self.state.auth_rate[key] = (now, 1)
            return None
        start, count = bucket
        if count >= limit:
            retry_after = max(1, math.ceil(start + window - now))
            return self._error(
                429,
                "too many authentication attempts, retry shortly",
                {"Retry-After": str(retry_after)},
            )
        self.state.auth_rate[key] = (start, count + 1)
        return None

    def _invite_allowed(self, request: Request, payload: dict) -> bool:
        """Check the signup invite code, when one is configured."""
        expected = self.settings.signup_invite_code
        if expected is None:
            return True
        provided = payload.get("invite")
        if not isinstance(provided, str) or not provided:
            provided = request.headers.get("x-signup-invite", "")
        if not isinstance(provided, str) or not provided:
            return False
        return secrets.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))

    def _form_cross_origin(self, request: Request) -> bool:
        """Reject a form signup/login whose Origin/Referer contradicts Host.

        Only checked when the browser actually sent one: non-browser clients
        (automation, tests) commonly omit both headers and must keep working.
        """
        if not self._wants_form(request):
            return False
        headers = request.headers
        if not (headers.get("origin") or headers.get("referer")):
            return False
        return not same_origin(headers)

    # -- activity / maintenance -------------------------------------------

    async def _touch(self, user: str) -> None:
        async with self.state.lock:
            self.state.last_activity[user] = time.time()

    async def _acquire(self, user: str) -> bool:
        """Reserve an in-flight slot, waiting out a concurrent suspend.

        Returns False when the user already has ``MAX_IN_FLIGHT_PER_USER``
        requests in flight (an abuse guard, not a transient error) or when a
        suspend does not finish within ``WAKE_TIMEOUT``.
        """
        deadline = time.monotonic() + self.settings.wake_timeout
        cap = self.settings.max_in_flight_per_user
        while True:
            async with self.state.lock:
                if not self.state.maintenance.get(user):
                    current = self.state.in_flight.get(user, 0)
                    if cap > 0 and current >= cap:
                        return False
                    self.state.in_flight[user] = current + 1
                    self.state.last_activity[user] = time.time()
                    return True
            if time.monotonic() > deadline:
                return False
            await asyncio.sleep(0.1)

    async def _release(self, user: str) -> None:
        # Deliberately await-free: this runs from ``finally`` blocks, and the
        # slot must be freed even when a client disconnect cancels the request
        # mid-stream.  Awaiting the lock there can be interrupted before the
        # decrement, stranding the slot (the user's sandbox would then never
        # look idle again).  A plain dict update is atomic because the event
        # loop cannot switch tasks between two synchronous statements.
        self.state.in_flight[user] = max(self.state.in_flight.get(user, 1) - 1, 0)
        self.state.last_activity[user] = time.time()

    # -- sandbox / handshake helpers --------------------------------------

    async def _sandbox_of(self, claim: dict) -> dict | None:
        name = (claim.get("status") or {}).get("sandbox", {}).get("name")
        if not name:
            return None
        return await self.k8s.get_sandbox(name)

    async def wait_ready(self, user: str, timeout: int) -> dict | None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            claim = await self.k8s.get_claim(user)
            sandbox = await self._sandbox_of(claim) if claim else None
            if sandbox is not None and derive_state(sandbox) == "Ready":
                return sandbox
            await asyncio.sleep(1)
        return None

    async def _resolve_sandbox(self, user: str, claim: dict) -> tuple[dict, str]:
        sandbox = await self._sandbox_of(claim)
        if sandbox is None:
            raise SandboxUnavailable("sandbox not provisioned yet")
        sandbox = await self._ensure_sandbox_identity(user, claim, sandbox)
        if derive_state(sandbox) != "Ready":
            # Wake-on-connect: safe in ANY state, including mid-suspension.
            self._clear_handshake(user)
            try:
                await self.k8s.patch_operating_mode(sandbox["metadata"]["name"], "Running")
            except Exception as exc:
                raise SandboxUnavailable("could not wake the sandbox") from exc
            sandbox = await self.wait_ready(user, self.settings.wake_timeout)
            if sandbox is None:
                raise SandboxUnavailable("DSH is waking up, retry shortly")
            await self._touch(user)
        fqdn = (sandbox.get("status") or {}).get("serviceFQDN")
        if not fqdn:
            raise SandboxUnavailable("sandbox has no service FQDN yet")
        return sandbox, fqdn

    async def _ensure_sandbox_identity(self, user: str, claim: dict, sandbox: dict) -> dict:
        """Recreate a pod that booted before its claim so DSH can advertise its URL.

        A warm-pool spare boots DSH before any claim exists, so the container
        environment stamped at pod creation has no user: the claim's
        ``sandbox.users.io/dsh-user`` label only reaches the *running* pod, as a
        metadata patch that the kubelet does not feed back into the process.
        DSH therefore advertises its bind origin (the pod IP) instead of the
        per-user gateway URL, which makes Settings -> Remote connection show an
        unreachable address and refuses its private link and QR login.

        Suspend such a sandbox once. The caller's normal wake path recreates the
        pod from the sandbox's own pod template, which by then carries the claim
        label, so the entrypoint composes the public URL from the first boot a
        browser can observe.

        Best effort: a sandbox that already advertises the user, predates the
        ``DSH_USER`` contract, or cannot be suspended keeps serving, and the
        advertised URL stays at the bind origin until some later recreation.
        """
        name = (sandbox.get("metadata") or {}).get("name")
        if not name or name in self.state.identity:
            return sandbox
        lock = self.state.identity_locks.setdefault(name, asyncio.Lock())
        async with lock:
            if name in self.state.identity:
                return sandbox
            if not advertises_user(sandbox, self.settings.dsh_container):
                # No DSH_USER in the pod template: a sandbox created before the
                # per-user URL contract. Recreating its pod cannot help; the
                # documented template rollout patches the spec first.
                self.state.identity.add(name)
                return sandbox
            try:
                pod = await self.k8s.get_pod(self._pod_name(sandbox))
                pod_meta = (pod or {}).get("metadata") or {}
                claimed_at = parse_timestamp((claim.get("metadata") or {}).get("creationTimestamp"))
                booted_at = parse_timestamp(pod_meta.get("creationTimestamp"))
                created_after_claim = (
                    claimed_at is not None and booted_at is not None and booted_at >= claimed_at
                )
                if pod is None or claimed_at is None or booted_at is None or created_after_claim:
                    # No pod yet (its template already has the label) or a pod
                    # created after the claim: nothing to fix.
                    self.state.identity.add(name)
                    return sandbox
                print(
                    f"identity: {name} booted before its claim; recreating the pod "
                    "so DSH advertises the per-user URL",
                    flush=True,
                )
                self._clear_handshake(user)
                await self.k8s.patch_operating_mode(name, "Suspended")
                deadline = time.monotonic() + self.settings.wake_timeout
                while time.monotonic() < deadline:
                    if await self.k8s.get_pod(self._pod_name(sandbox)) is None:
                        break
                    await asyncio.sleep(0.25)
                self.state.identity.add(name)
                return await self.k8s.get_sandbox(name) or sandbox
            except Exception as exc:
                # Keep the current pod serving. The URL is cosmetic next to a
                # working workspace, and the next suspend/resume fixes it.
                print(f"identity: could not recreate {name}: {type(exc).__name__}", flush=True)
                self.state.identity.add(name)
                return sandbox

    def _pod_name(self, sandbox: dict) -> str:
        annotations = sandbox.get("metadata", {}).get("annotations") or {}
        return annotations.get(POD_NAME_ANNOTATION) or sandbox["metadata"]["name"]

    @staticmethod
    def _pod_ip(sandbox: dict) -> str | None:
        """The pod IP is the authority DSH accepts in its Host fence."""
        for entry in (sandbox.get("status") or {}).get("podIPs") or []:
            ip = entry.get("ip") if isinstance(entry, dict) else entry
            if ip:
                return ip
        return None

    def _clear_handshake(self, user: str) -> None:
        for key in [k for k in self.state.handshake if k[0] == user]:
            self.state.handshake.pop(key, None)

    async def dsh_cookie(
        self,
        user: str,
        sandbox: dict,
        fqdn: str,
        host: str,
        force: bool = False,
        proto: str = "http",
    ) -> tuple[str, tuple[str, str, str], bool]:
        """Return ``(cookie, cache_key, was_cached)``, handshaking on a miss.

        ``host``/``proto`` are the authority the *browser* used, not the
        connection the gateway dials; DSH keys its auth cookie to that
        authority, so callers reach it by taking it from the incoming request
        (``browser_proto``).  A caller that omits ``proto`` accepts the pod's
        own default (``http``), which is right only for a plain-HTTP deployment.

        Every failure raises ``HandshakeError`` with a fixed, credential-free
        message: the exception reaches the browser in the 503 body, so it must
        never carry the launch token, the handshake URL or pod details.
        """
        pod_name = self._pod_name(sandbox)
        try:
            pod = await self.k8s.get_pod(pod_name)
        except ApiException as exc:
            raise HandshakeError("could not read the DSH handshake pod") from exc
        if pod is None:
            raise HandshakeError("the DSH handshake pod is not available")
        uid = (pod.get("metadata") or {}).get("uid") or pod_name
        key = (user, uid, host)
        if not force:
            cached = self.state.handshake.get(key)
            if cached:
                return cached, key, True
        try:
            logs = await self.k8s.read_pod_logs(
                pod_name,
                self.settings.dsh_container,
                self.settings.dsh_log_tail_lines,
            )
        except ApiException as exc:
            raise HandshakeError("could not read the pod logs for the handshake") from exc
        launch_token = parse_dsh_launch_token(logs)
        if not launch_token:
            raise HandshakeError("DSH launch token not found in pod logs")
        url = f"http://{fqdn}:{self.settings.dsh_port}/?token={quote(launch_token, safe='')}"
        headers = {
            "Host": host,
            "X-Forwarded-Host": host,
            # Not the connection's own scheme: this asserts the browser-facing
            # authority, which DSH fences Host against (see ``browser_proto``).
            "X-Forwarded-Proto": proto,
        }
        try:
            response = await self.http.get(
                url,
                headers=headers,
                follow_redirects=False,
                timeout=self.settings.http_timeout,
            )
        except httpx.HTTPError as exc:
            raise HandshakeError("the DSH handshake request failed") from exc
        if response.status_code >= 400:
            raise HandshakeError("the DSH handshake returned an error status")
        cookie = extract_dsh_cookies(response.headers.get_list("set-cookie"))
        if not cookie:
            raise HandshakeError("the DSH handshake set no auth cookie")
        self.state.handshake[key] = cookie
        return cookie, key, False

    # -- DSH agent activity probe -----------------------------------------

    async def dsh_busy(
        self, user: str, sandbox: dict, fqdn: str, proto: str = "http"
    ) -> bool | None:
        """Ask DSH whether any session's agent is still running.

        Browser traffic cannot answer "is a task running?": closing the tab,
        sleeping the laptop or losing the network ends every proxied request
        (``_release`` even runs on a client disconnect) while the agent keeps
        working inside the sandbox.  Suspending on that signal deletes the pod
        and kills the turn, and DSH does not resume it on wake.

        DSH tracks the truth as ``agent.status`` (``idle`` | ``running``), which
        spans the whole driver drain interval and does not depend on a
        connected client.  ``session/list`` projects it per session as
        ``running`` and reads the persisted session list without resuming an
        agent, so it is safe to call on an idle sandbox.

        Returns ``True`` (busy), ``False`` (provably idle) or ``None``
        (unknown).  ``None`` is the fail-closed answer: a probe that cannot
        prove idleness must not authorize deleting the pod, so the sweeper
        defers the suspension to a later cycle.  This never raises.
        """
        if not self.settings.session_activity_probe:
            return False
        host = self._probe_authority(sandbox, fqdn)
        try:
            cookie, _, _ = await self.dsh_cookie(user, sandbox, fqdn, host)
            response = await self.http.post(
                f"http://{fqdn}:{self.settings.dsh_port}/api/session/list",
                # DSH's Connection carries Remote calls in an RPC envelope, and
                # the Typert gateway requires args to match the descriptor
                # exactly: ``session/list(_request, signal)`` takes ``_request``
                # (reserved, empty).  A bare {"args": {}} is rejected with
                # gateway/bad-request, which the parser reads as unknown.
                json={
                    "type": "client-request",
                    "rpcId": "dsh-gateway-activity-probe",
                    "method": "session/list",
                    "payload": {"args": {"_request": {}}},
                },
                headers={
                    "Host": host,
                    "Cookie": cookie,
                    "Content-Type": "application/json",
                    "X-Forwarded-Host": host,
                    # The probe sends no Origin, so DSH's fence only checks the
                    # Host; report the browser's scheme rather than claiming one.
                    "X-Forwarded-Proto": proto,
                },
                timeout=self.settings.session_probe_timeout,
            )
        except (HandshakeError, httpx.HTTPError, ApiException) as exc:
            # Credential-free: the message may name the failure kind only.
            print(f"activity probe for {user} failed: {type(exc).__name__}", flush=True)
            return None
        except Exception as exc:  # never let the probe break the sweeper
            print(f"activity probe for {user} errored: {type(exc).__name__}", flush=True)
            return None
        if not 200 <= response.status_code < 300:
            print(
                f"activity probe for {user}: DSH answered {response.status_code}",
                flush=True,
            )
            return None
        try:
            return sessions_running(response.json())
        except (ValueError, TypeError):
            # Non-JSON body (an auth redirect landing on HTML) is unknown, not idle.
            print(f"activity probe for {user}: unparseable DSH response", flush=True)
            return None

    def _probe_authority(self, sandbox: dict, fqdn: str) -> str:
        """The Host DSH accepts for its own bind address, same as the WS path."""
        authority = self._pod_ip(sandbox) or fqdn
        if ":" in authority and not authority.startswith("["):
            authority = f"[{authority}]"  # IPv6 literal
        return authority

    # -- landing page / health --------------------------------------------

    async def redirect_to_workspace(self, request: Request) -> Response:
        """``/u/<user>`` -> ``/u/<user>/``; DSH's relative URLs need the slash."""
        user = request.path_params["user"]
        if not valid_user(user):
            return self._error(404, "unknown user")
        target = f"/u/{user}/"
        if request.url.query:
            target = f"{target}?{request.url.query}"
        return RedirectResponse(target, status_code=308)

    async def healthz(self, request: Request) -> JSONResponse:
        """Liveness: process-only, never touches the cluster."""
        return JSONResponse({"status": "ok"})

    async def readyz(self, request: Request) -> JSONResponse:
        """Readiness: liveness plus a bounded Kubernetes API dependency check.

        ``/healthz`` stays cluster-free so a transient API outage does not get
        the pod killed. ``/readyz`` reports the dependency instead: while the
        API is unreachable the gateway cannot resolve claims or provision
        users, so it should leave the Service endpoints rather than keep
        serving 500s. ``READY_CHECK_TIMEOUT`` bounds the check.
        """
        timeout = self.settings.ready_check_timeout
        try:
            await asyncio.wait_for(self.k8s.check_api(timeout), timeout=timeout + 1.0)
        except Exception as exc:  # a probe must never raise
            # Do not echo the exception: the text can contain API URLs and
            # other cluster details that are meaningless to a probe client.
            print(f"readyz: cluster API check failed: {type(exc).__name__}", flush=True)
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return JSONResponse({"status": "ok"})

    @staticmethod
    def _sso_page(user: str, state: str) -> str:
        """Minimal SSO landing: connect to the sandbox, or offer to recreate it.

        No signup/token forms — the authenticating proxy has already identified
        the user. A "Provisioning" sandbox refreshes itself until a pod exists;
        any other state auto-connects to ``/u/<user>/`` and offers the single
        "Recreate sandbox" action.
        """
        safe_user = html.escape(user)
        path = quote(user)
        if state == "Provisioning":
            status = "Provisioning"
            body = (
                '<meta http-equiv="refresh" content="3">'
                "<p>Provisioning your sandbox… this can take a minute.</p>"
            )
        else:
            status = html.escape(state)
            confirm = (
                "onsubmit=\"return confirm('Delete this sandbox and start fresh? "
                "Your workspace data will be wiped.')\""
            )
            body = (
                f'<meta http-equiv="refresh" content="1;url=/u/{path}/">'
                "<p>Connecting to your sandbox…</p>"
                f'<form method="post" action="/recreate" {confirm}>'
                '<button type="submit">Recreate sandbox</button></form>'
            )
        return (
            '<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            "<title>DSH sandbox</title><style>"
            "body{font-family:system-ui,sans-serif;max-width:42rem;margin:3rem auto;"
            "padding:0 1rem;line-height:1.5}"
            "form{margin:1rem 0}button{padding:.4rem 1rem}"
            "</style></head><body>"
            "<h1>DeepSeek Harness sandbox</h1>"
            f"<p>Signed in as <strong>{safe_user}</strong>.</p>"
            f"<p>Sandbox status: <strong>{status}</strong>.</p>"
            f"{body}"
            "</body></html>"
        )

    async def landing(self, request: Request) -> Response:
        remote = self.remote_user(request.headers)
        if remote:
            # SSO: auto-provision + connect. A temporary response captures the
            # session cookie minted by _sso_session; the real page is rendered
            # once the sandbox state is known.
            response = HTMLResponse()
            claim = await self._sso_session(remote, request.headers, request.cookies, response)
            if claim is None:
                # The identity header names a claim this gateway did not mint
                # (hand-applied manifest, foreign tool): never adopt it.
                return self._error(
                    403,
                    "this sandbox is not managed by the gateway; sign in with a token",
                )
            sandbox = await self._sandbox_of(claim)
            page = HTMLResponse(self._sso_page(remote, derive_state(sandbox)))
            if "set-cookie" in response.headers:
                page.headers["set-cookie"] = response.headers["set-cookie"]
            return page
        _token, user = self.credentials(request.headers, request.cookies)
        session = ""
        if user:
            safe_user = html.escape(user)
            session = (
                f'<p class="session">Signed in as <strong>{safe_user}</strong>. '
                f'<a href="/u/{quote(user)}/">Open workspace</a></p>'
                '<form method="post" action="/logout">'
                '<button type="submit">Sign out</button></form>'
            )
        invite_input = (
            '<input name="invite" type="password" placeholder="invite code" required>'
            if self.settings.signup_invite_code is not None
            else ""
        )
        body = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DSH sandbox gateway</title>
<style>
  body {{ font-family: system-ui, sans-serif; max-width: 42rem;
         margin: 3rem auto; padding: 0 1rem; line-height: 1.5; }}
  form {{ display: flex; gap: .5rem; margin: .5rem 0 1.5rem; }}
  input {{ flex: 1; padding: .4rem; }}
  button {{ padding: .4rem 1rem; }}
  code {{ background: #eee; padding: .1rem .3rem; }}
</style>
</head>
<body>
<h1>DeepSeek Harness sandboxes</h1>
{session}
<section>
<h2>Create a sandbox</h2>
<form method="post" action="/users">
  <input name="user" placeholder="username (dns-1123 label)" required>
  {invite_input}
  <button type="submit">Create</button>
</form>
</section>
<section>
<h2>Sign in with a token</h2>
<form method="post" action="/login">
  <input name="user" placeholder="username" required>
  <input name="token" placeholder="bearer token" required>
  <button type="submit">Sign in</button>
</form>
</section>
<p>Automation can use <code>Authorization: Bearer &lt;token&gt;</code>
against the JSON API. The browser session is an HttpOnly cookie.</p>
</body>
</html>"""
        return HTMLResponse(body)

    # -- JSON helpers ------------------------------------------------------

    @staticmethod
    def _error(status_code: int, message: str, headers=None) -> JSONResponse:
        return JSONResponse({"error": message}, status_code=status_code, headers=headers)

    @staticmethod
    def _wants_form(request: Request) -> bool:
        ctype = request.headers.get("content-type", "").lower()
        return ctype.startswith(("application/x-www-form-urlencoded", "multipart/form-data"))

    async def _read_payload(self, request: Request) -> dict:
        if request.headers.get("content-type", "").lower().startswith("application/json"):
            data = await self._read_body(request)
            try:
                payload = json.loads(data)
            except ValueError:
                payload = None
            return payload if isinstance(payload, dict) else {}
        form = await request.form()
        return {key: form.get(key) for key in form}

    async def _read_body(self, request: Request) -> bytes:
        limit = self.settings.max_body_bytes
        raw_length = request.headers.get("content-length")
        if raw_length:
            try:
                declared = int(raw_length)
            except ValueError:
                # An unparseable header is not a reason to reject the request:
                # the streaming loop below counts the real bytes and raises
                # BodyTooLarge (413) the moment they pass ``limit``. Skipping
                # the check only loses the early, pre-stream rejection.
                declared = None
            if declared is not None and declared > limit:
                raise BodyTooLarge
        chunks, total = [], 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > limit:
                raise BodyTooLarge
            chunks.append(chunk)
        return b"".join(chunks)

    # -- users -------------------------------------------------------------

    async def signup(self, request: Request) -> Response:
        limited = self._rate_limit(request)
        if limited is not None:
            return limited
        if self._form_cross_origin(request):
            return self._error(403, "cross-origin request rejected")
        wants_form = self._wants_form(request)
        try:
            payload = await self._read_payload(request)
        except BodyTooLarge:
            return self._error(413, "request body too large")
        if not self._invite_allowed(request, payload):
            return self._error(403, "invalid or missing invite code")
        user = payload.get("user", "")
        if not valid_user(user):
            return self._error(400, "body must be {'user': '<dns-1123 label>'}")
        if await self.k8s.get_claim(user) is not None:
            return self._error(409, "user exists")
        token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        try:
            await self.k8s.create_claim(user, token_hash, self.settings.pool)
        except UserExists:
            return self._error(409, "user exists")
        await self._touch(user)
        sandbox = await self.wait_ready(user, self.settings.wake_timeout)
        state = derive_state(sandbox)
        sandbox_name = (sandbox or {}).get("metadata", {}).get("name")
        if wants_form:
            response = RedirectResponse(f"/u/{user}/", status_code=303)
            self.set_session(response, user)
            return response
        response = JSONResponse(
            {"user": user, "token": token, "state": state, "sandbox": sandbox_name},
            status_code=201 if state == "Ready" else 202,
        )
        self.set_session(response, user)
        return response

    async def login(self, request: Request) -> Response:
        limited = self._rate_limit(request)
        if limited is not None:
            return limited
        if self._form_cross_origin(request):
            return self._error(403, "cross-origin request rejected")
        wants_form = self._wants_form(request)
        try:
            payload = await self._read_payload(request)
        except BodyTooLarge:
            return self._error(413, "request body too large")
        user = payload.get("user", "")
        token = payload.get("token", "")
        if not isinstance(user, str) or not isinstance(token, str):
            return self._error(400, "user and token are required")
        claim = await self.k8s.get_claim(user)
        # An unknown user is indistinguishable from a bad token to the client:
        # never reveal which usernames exist.
        if claim is None or not token_matches(claim, token):
            return self._error(401, "unauthorized")
        await self._touch(user)
        if wants_form:
            response = RedirectResponse(f"/u/{user}/", status_code=303)
        else:
            response = JSONResponse({"user": user, "state": "ok"})
        self.set_session(response, user)
        return response

    async def logout(self, request: Request) -> Response:
        self.revoke_session(request.cookies.get(self.settings.cookie_name))
        response = RedirectResponse("/", status_code=303)
        # Match the attributes the cookie was set with: a __Host- cookie
        # deletion that lacks Secure is rejected by browsers, leaving a stale
        # (though already revoked) cookie behind.
        response.delete_cookie(
            self.settings.cookie_name,
            path="/",
            secure=self.settings.cookie_secure,
        )
        return response

    async def get_user(self, request: Request) -> Response:
        user = request.path_params["user"]
        if not valid_user(user):
            return self._error(404, "not found")
        claim = await self.k8s.get_claim(user)
        if claim is None:
            return self._error(404, "not found")
        token, cookie_user = self.credentials(request.headers, request.cookies)
        if not self._authorized(claim, token, cookie_user, user, self.remote_user(request.headers)):
            return self._error(401, "unauthorized")
        sandbox = await self._sandbox_of(claim)
        return JSONResponse(
            {
                "user": user,
                "state": derive_state(sandbox),
                "sandbox": (sandbox or {}).get("metadata", {}).get("name"),
            }
        )

    async def delete_user(self, request: Request) -> Response:
        user = request.path_params["user"]
        if not valid_user(user):
            return self._error(404, "not found")
        claim = await self.k8s.get_claim(user)
        if claim is None:
            return self._error(404, "not found")
        token, cookie_user = self.credentials(request.headers, request.cookies)
        if not self._authorized(claim, token, cookie_user, user, self.remote_user(request.headers)):
            return self._error(401, "unauthorized")
        if self._mutation_from_cookie(request.headers, "DELETE", cookie_user):
            return self._error(403, "cross-origin request rejected")
        await self.k8s.delete_claim(user)
        self.revoke_sessions(user)
        self._clear_handshake(user)
        async with self.state.lock:
            self.state.last_activity.pop(user, None)
            self.state.in_flight.pop(user, None)
        return JSONResponse({"user": user, "note": "claim deleted; sandbox and PVC cascade"})

    async def recreate(self, request: Request) -> Response:
        """Delete and re-provision the SSO user's sandbox for a clean start.

        SSO-only: the identity comes from the trusted proxy header. Deleting the
        claim cascades to the sandbox pod and its PVC, wiping user state; we poll
        until the claim is fully gone (finalizers) before recreating to avoid a
        name-collision 409, then reconnect.
        """
        remote = self.remote_user(request.headers)
        if not remote:
            return self._error(401, "unauthorized")
        claim = await self.k8s.get_claim(remote)
        if not self.sso_claim_bound(claim, remote):
            return self._error(401, "unauthorized")
        _token, cookie_user = self.credentials(request.headers, request.cookies)
        if cookie_user is not None and cookie_user != remote:
            return self._error(401, "unauthorized")
        # Every call must be same-origin, with or without a session cookie: the
        # identity header is attached by the proxy to cross-site POSTs too, and
        # this request destroys the PVC.  (``_mutation_from_cookie`` is stricter
        # than needed here because it only guards cookie-authenticated calls.)
        if not same_origin(request.headers):
            return self._error(403, "cross-origin request rejected")
        await self.k8s.delete_claim(remote)
        self.revoke_sessions(remote)
        self._clear_handshake(remote)
        async with self.state.lock:
            self.state.last_activity.pop(remote, None)
            self.state.in_flight.pop(remote, None)
        # Wait out any finalizer so the claim name is reusable.
        for _ in range(30):
            if await self.k8s.get_claim(remote) is None:
                break
            await asyncio.sleep(1)
        response = RedirectResponse(f"/u/{remote}/", status_code=303)
        await self._sso_session(remote, request.headers, request.cookies, response)
        return response

    # -- HTTP proxy --------------------------------------------------------

    async def proxy_http(self, request: Request) -> Response:
        user = request.path_params["user"]
        if not valid_user(user):
            return self._error(404, "unknown user")
        remote = self.remote_user(request.headers)
        claim = await self.k8s.get_claim(user)
        if claim is None:
            if remote == user:
                # SSO first hit straight at a deep link: let landing bootstrap.
                return RedirectResponse("/", status_code=303)
            return self._error(404, "unknown user")
        token, cookie_user = self.credentials(request.headers, request.cookies)
        if remote == user and cookie_user != user:
            # SSO user without a valid session cookie: bootstrap, then continue.
            return RedirectResponse("/", status_code=303)
        if not self._authorized(claim, token, cookie_user, user, remote):
            return self._error(401, "unauthorized")
        if self._mutation_from_cookie(request.headers, request.method, cookie_user):
            return self._error(403, "cross-origin request rejected")

        if not await self._acquire(user):
            return self._error(503, "gateway busy, retry shortly", {"Retry-After": "5"})
        streaming = False
        try:
            sandbox, fqdn = await self._resolve_sandbox(user, claim)
            host = request.headers.get("host", "")
            proto = browser_proto(request.headers)
            cookie, _, was_cached = await self.dsh_cookie(user, sandbox, fqdn, host, proto=proto)
            body = await self._read_body(request)

            upstream = await self._send_upstream(request, user, fqdn, cookie, body)
            if upstream.status_code == 401 and was_cached:
                # The cached DSH cookie expired (pod restart, logout, ...):
                # handshake once more and replay the (already buffered) request.
                await upstream.aclose()
                cookie, _, _ = await self.dsh_cookie(
                    user, sandbox, fqdn, host, force=True, proto=proto
                )
                upstream = await self._send_upstream(request, user, fqdn, cookie, body)

            response = StreamingResponse(
                self._relay(user, upstream),
                status_code=upstream.status_code,
                headers=self._response_headers(upstream, user),
            )
            streaming = True
            return response
        except BodyTooLarge:
            return self._error(413, "request body too large")
        except (HandshakeError, SandboxUnavailable) as exc:
            return self._error(
                503,
                f"{exc}; retry shortly",
                {"Retry-After": "10"},
            )
        except UpstreamError:
            return self._error(502, "upstream unavailable")
        finally:
            if not streaming:
                await self._release(user)

    async def _send_upstream(
        self,
        request: Request,
        user: str,
        fqdn: str,
        cookie: str,
        body: bytes,
    ) -> httpx.Response:
        path = request.path_params.get("path", "")
        url = f"http://{fqdn}:{self.settings.dsh_port}/{path}"
        query = filtered_query(request.url.query)
        if query:
            url = f"{url}?{query}"

        headers = {}
        allowlist = self.settings.upstream_header_allowlist
        for key, value in request.headers.items():
            lowered = key.lower()
            if lowered in OWNED_REQUEST_HEADERS or lowered == "content-length":
                continue
            if strip_forwarding_header(lowered):
                continue  # client-supplied identity/hop-chain headers are spoofable
            if allowlist is not None and lowered not in allowlist:
                continue
            headers[key] = value
        host = request.headers.get("host", "")
        headers["host"] = host
        headers["cookie"] = cookie  # only the cached DSH auth cookie
        headers["x-forwarded-host"] = host
        proto = browser_proto(request.headers)
        headers["x-forwarded-proto"] = proto
        if request.client:
            headers["x-forwarded-for"] = request.client.host
        else:
            headers["x-forwarded-for"] = ""
        port = host.rsplit(":", 1)[1] if ":" in host else ""
        headers["x-forwarded-port"] = port or ("443" if proto == "https" else "80")

        last_error: Exception | None = None
        for attempt in range(self.settings.upstream_attempts):
            try:
                upstream_request = self.http.build_request(
                    request.method,
                    url,
                    headers=headers,
                    content=body,
                    timeout=self._stream_timeout(),
                )
                return await self.http.send(upstream_request, stream=True)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                # Retry only failures that cannot have reached the upstream;
                # replaying a timed-out POST could duplicate a mutation.
                last_error = exc
                if attempt + 1 < self.settings.upstream_attempts:
                    await asyncio.sleep(self.settings.upstream_retry_delay)
            except httpx.HTTPError as exc:
                raise UpstreamError("upstream request failed") from exc
        raise UpstreamError("upstream unavailable") from last_error

    def _stream_timeout(self) -> httpx.Timeout:
        """Proxied streams (SSE, long responses) must not hit a read timeout.

        An idle event stream would otherwise raise ``httpx.ReadTimeout`` every
        ``HTTP_TIMEOUT`` seconds and cut the browser's connection.  The relay
        is cancelled when the browser disconnects and ``_relay`` closes the
        upstream response, so an unbounded read cannot outlive the client.
        """
        return httpx.Timeout(
            connect=self.settings.http_timeout,
            read=None,
            write=self.settings.http_timeout,
            pool=self.settings.http_timeout,
        )

    def _sse_keepalive_interval(self, upstream: httpx.Response) -> float:
        """How often to punctuate this response with an SSE comment, or 0.

        Only an event stream with no declared length qualifies: a
        ``Content-Length`` response must not gain bytes, and a keepalive on a
        regular asset would corrupt it.
        """
        interval = self.settings.sse_keepalive_interval
        if interval <= 0:
            return 0.0
        content_type = upstream.headers.get("content-type", "")
        if not content_type.lower().startswith("text/event-stream"):
            return 0.0
        if "content-length" in upstream.headers:
            return 0.0
        return interval

    async def _relay_sse(self, upstream: httpx.Response, interval: float):
        """Relay an event stream, adding a comment frame when it goes quiet.

        The upstream read is never cancelled to produce a beat: cancelling
        ``aiter_raw`` would abandon a partially read chunk and corrupt the
        event stream.  A pump task feeds a bounded queue and a beat task
        appends to it, so a slow upstream delays a keepalive instead of losing
        data.  ``last`` is only touched by the pump and the beat task, both of
        which record when they last queued a frame.
        """
        queue: asyncio.Queue[object] = asyncio.Queue(maxsize=SSE_QUEUE_CHUNKS)
        end = object()
        last = time.monotonic()

        async def pump() -> None:
            nonlocal last
            try:
                async for chunk in upstream.aiter_raw():
                    await queue.put(chunk)
                    last = time.monotonic()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # relayed to _relay's handler
                await queue.put(exc)
            else:
                await queue.put(end)

        async def beat() -> None:
            nonlocal last
            while True:
                await asyncio.sleep(interval)
                if time.monotonic() - last >= interval:
                    await queue.put(SSE_KEEPALIVE_FRAME)
                    last = time.monotonic()

        tasks = [asyncio.create_task(pump()), asyncio.create_task(beat())]
        try:
            while True:
                item = await queue.get()
                if item is end:
                    return
                if isinstance(item, BaseException):
                    raise item
                yield item
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(BaseException):
                    await task

    @staticmethod
    def _response_headers(upstream: httpx.Response, user: str):
        headers = []
        for key, value in upstream.headers.multi_items():
            lowered = key.lower()
            if lowered in HOP_BY_HOP or lowered == "set-cookie":
                continue  # never leak upstream cookies to the browser
            if lowered == "location":
                value = rewrite_location(value, user)
            headers.append((key, value))
        return Headers(raw=[(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers])

    async def _relay(self, user: str, upstream: httpx.Response):
        try:
            try:
                keepalive = self._sse_keepalive_interval(upstream)
                if keepalive > 0:
                    async for chunk in self._relay_sse(upstream, keepalive):
                        yield chunk
                else:
                    async for chunk in upstream.aiter_raw():
                        yield chunk
            except httpx.HTTPError as exc:
                # The upstream stream ended abnormally (reset, network change,
                # deadline). The browser reconnects; one traceback per idle SSE
                # stream is noise, so end the response cleanly instead.
                print(f"stream for {user} ended early: {exc!r}", flush=True)
                return
        finally:
            # The slot must be freed even when this ``finally`` runs inside a
            # cancelled task: on a client disconnect Starlette cancels the
            # streaming task through an anyio cancel scope, and CancelledError
            # is a BaseException, so ``suppress(Exception)`` would let a close
            # that awaits abort the whole block before ``_release`` ran.  A
            # stranded slot keeps the user's sandbox looking busy forever.
            try:
                with contextlib.suppress(Exception):
                    await upstream.aclose()
            finally:
                await self._release(user)

    # -- WebSocket proxy ---------------------------------------------------

    async def _ws_reject(self, websocket: WebSocket, code: int) -> None:
        # A close code can only be delivered after the upgrade is accepted;
        # before accept Starlette would turn this into an HTTP 403.
        with contextlib.suppress(Exception):
            await websocket.accept()
        with contextlib.suppress(Exception):
            await websocket.close(code=code)

    async def proxy_ws(self, websocket: WebSocket) -> None:
        user = websocket.path_params["user"]
        if not valid_user(user):
            return await self._ws_reject(websocket, 4401)
        try:
            claim = await self.k8s.get_claim(user)
        except ApiException:
            # Starlette has no exception handler for WebSocket scopes, so an
            # unhandled API error would escape as a traceback and an unclean
            # close.  1011 keeps the HTTP 503 meaning on the WS channel.
            return await self._ws_reject(websocket, 1011)
        if claim is None:
            return await self._ws_reject(websocket, 4401)
        token, cookie_user = self.credentials(websocket.headers, websocket.cookies)
        if not self._authorized(
            claim, token, cookie_user, user, self.remote_user(websocket.headers)
        ):
            return await self._ws_reject(websocket, 4401)
        if cookie_user is not None and not same_origin(websocket.headers):
            return await self._ws_reject(websocket, 4401)

        if not await self._acquire(user):
            return await self._ws_reject(websocket, 1011)
        upstream_cm = None
        try:
            try:
                sandbox, fqdn = await self._resolve_sandbox(user, claim)
                host = websocket.headers.get("host", "")
                proto = browser_proto(websocket.headers)
                path = websocket.path_params.get("path", "")
                # DSH's Host fence accepts its own bind address and binds the
                # auth cookie to the request authority. websockets derives the
                # Host header from the URI and cannot be overridden, so dial the
                # pod IP (the bind address) and handshake under that same
                # authority - a cookie minted for the browser authority would be
                # rejected (401). Forward no Origin either: CSWSH is already
                # rejected by same_origin() above.
                upstream_host = self._pod_ip(sandbox) or fqdn
                if ":" in upstream_host and not upstream_host.startswith("["):
                    upstream_host = f"[{upstream_host}]"  # IPv6 literal
                authority = f"{upstream_host}:{self.settings.dsh_port}"
                cookie, _, _ = await self.dsh_cookie(user, sandbox, fqdn, authority, proto=proto)
                url = f"ws://{authority}/{path}"
                query = filtered_query(websocket.url.query)
                if query:
                    url = f"{url}?{query}"
                headers = {}
                allowlist = self.settings.upstream_header_allowlist
                for key, value in websocket.headers.items():
                    lowered = key.lower()
                    if lowered in OWNED_REQUEST_HEADERS or lowered == "origin":
                        continue
                    if lowered.startswith("sec-websocket-"):
                        continue
                    if strip_forwarding_header(lowered):
                        continue  # client-supplied identity/hop-chain headers
                    if allowlist is not None and lowered not in allowlist:
                        continue
                    headers[key] = value
                headers["cookie"] = cookie
                headers["x-forwarded-host"] = host
                headers["x-forwarded-proto"] = proto
                if websocket.client:
                    headers["x-forwarded-for"] = websocket.client.host
                subprotocols = [
                    part.strip()
                    for part in websocket.headers.get("sec-websocket-protocol", "").split(",")
                    if part.strip()
                ]
                upstream_cm = self.ws_connect(
                    url,
                    additional_headers=headers,
                    subprotocols=subprotocols or None,
                    open_timeout=self.settings.wake_timeout,
                    max_size=self.settings.ws_max_message_bytes,
                    proxy=None,
                )
                upstream = await upstream_cm.__aenter__()
            except Exception:
                return await self._ws_reject(websocket, 1011)

            try:
                await websocket.accept(subprotocol=getattr(upstream, "subprotocol", None))
            except RuntimeError:
                # The upgrade never completed (the client left while the
                # gateway was resolving the sandbox and dialing, so ``accept``
                # saw a disconnect). Nothing can be pumped and no close frame
                # can be delivered; fall through to the ``finally``, which
                # closes the upstream and releases the slot.
                return
            await self._pump(websocket, upstream)
            with contextlib.suppress(Exception):
                await websocket.close(code=self._upstream_close_code(upstream))
        finally:
            if upstream_cm is not None:
                with contextlib.suppress(Exception):
                    await upstream_cm.__aexit__(None, None, None)
            await self._release(user)

    @staticmethod
    def _upstream_close_code(upstream) -> int:
        code = getattr(upstream, "close_code", None)
        if isinstance(code, int) and 1000 <= code <= 4999 and code not in (1005, 1006):
            return code
        return 1000

    async def _pump(self, websocket: WebSocket, upstream) -> None:
        async def client_to_upstream():
            try:
                while True:
                    message = await websocket.receive()
                    if message["type"] == "websocket.disconnect":
                        return
                    if message.get("text") is not None:
                        await upstream.send(message["text"])
                    elif message.get("bytes") is not None:
                        await upstream.send(message["bytes"])
            finally:
                with contextlib.suppress(Exception):
                    await upstream.close()

        async def upstream_to_client():
            async for message in upstream:
                if isinstance(message, str):
                    await websocket.send_text(message)
                else:
                    await websocket.send_bytes(message)

        tasks = [
            asyncio.create_task(client_to_upstream()),
            asyncio.create_task(upstream_to_client()),
        ]
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        await asyncio.gather(*done, *pending, return_exceptions=True)

    # -- idle sweeper ------------------------------------------------------

    def _prune_state(self, claims: list[dict]) -> None:
        """Drop state that can no longer be reached.

        Sessions and activity clocks for a user whose claim is gone, expired
        sessions and expired rate-limit buckets would otherwise accumulate for
        the lifetime of the process.  In-flight counters are only pruned at
        zero, and a user with work in flight is always preserved.
        """
        now = time.time()
        present = set()
        for claim in claims:
            name = (claim.get("metadata") or {}).get("name") or ""
            if name.startswith("dsh-"):
                present.add(name[len("dsh-") :])
        for user in [user for user in self.state.last_activity if user not in present]:
            self.state.last_activity.pop(user, None)
        for user, count in list(self.state.in_flight.items()):
            if user not in present and count == 0:
                self.state.in_flight.pop(user, None)
        for user, flag in list(self.state.maintenance.items()):
            if user not in present and not flag:
                self.state.maintenance.pop(user, None)
        for key in [key for key in self.state.handshake if key[0] not in present]:
            self.state.handshake.pop(key, None)
        for sid, session in list(self.state.sessions.items()):
            if session.user not in present or session.expires_at <= now:
                self.state.sessions.pop(sid, None)
        window = max(1, self.settings.auth_rate_window)
        for key, (start, _count) in list(self.state.auth_rate.items()):
            if now - start >= window:
                self.state.auth_rate.pop(key, None)

    async def sweep_once(self) -> None:
        claims = await self.k8s.list_claims()
        self._prune_state(claims)
        for claim in claims:
            # Only suspend claims this gateway created.  Everything else in
            # the namespace (resource-layer claims from the README walkthrough,
            # other controllers' objects) is not ours to manage.
            if not gateway_managed(claim):
                continue
            user = claim_user(claim)
            try:
                sandbox = await self._sandbox_of(claim)
            except ApiException as exc:
                # Transient or stale (the sandbox was deleted between the claim
                # list and this read, or the API throttled us). Never suspend
                # without a fresh observation, so skip the user and retry on the
                # next cycle. Credential-free: user and failure kind only.
                print(
                    f"sweeper: could not read the sandbox for {user} "
                    f"({type(exc).__name__}); retrying next cycle",
                    flush=True,
                )
                continue
            if sandbox is None or derive_state(sandbox) != "Ready":
                continue
            async with self.state.lock:
                if self.state.maintenance.get(user):
                    continue
                if self.state.in_flight.get(user, 0) > 0:
                    continue  # requests in flight => the user is active
                idle = time.time() - self.state.last_activity.setdefault(user, time.time())
                if idle < self.settings.idle_timeout:
                    continue
                self.state.maintenance[user] = True
            try:
                # Browser idleness is necessary but not sufficient: a closed
                # tab ends every proxied request while DSH keeps running the
                # turn.  Only a definite "nothing is running" authorizes
                # deleting the pod; unknown defers to the next sweep.  The
                # probe runs outside state.lock (it makes network calls) but
                # inside the maintenance claim, so no request can slip in
                # between the check and the patch (``continue`` still runs the
                # finally below, which releases the claim).
                fqdn = (sandbox.get("status") or {}).get("serviceFQDN") or ""
                busy = await self.dsh_busy(user, sandbox, fqdn, self.settings.browser_proto)
                if busy is not False:
                    if busy:
                        print(f"keeping {user}: DSH reports a running agent", flush=True)
                    continue
                print(f"suspending {user} (idle {int(idle)}s)", flush=True)
                await self.k8s.patch_operating_mode(sandbox["metadata"]["name"], "Suspended")
                self._clear_handshake(user)
            finally:
                async with self.state.lock:
                    self.state.maintenance[user] = False

    async def sweeper_loop(self) -> None:
        while True:
            await asyncio.sleep(self.settings.sweep_interval)
            try:
                await self.sweep_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(
                    f"sweeper: transient error, retrying next cycle: {exc}",
                    flush=True,
                )


# --- Application factory ---------------------------------------------------


def _lifespan(gateway: Gateway, close_http_client: httpx.AsyncClient | None = None):
    @contextlib.asynccontextmanager
    async def lifespan(app):
        task = asyncio.create_task(gateway.sweeper_loop())
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            if close_http_client is not None:
                with contextlib.suppress(Exception):
                    await close_http_client.aclose()

    return lifespan


async def client_gone(request: Request, exc: ClientDisconnect) -> Response:
    """Answer a client that vanished mid-request instead of logging a traceback.

    Reading a request body raises ``ClientDisconnect`` when a browser reload, a
    back navigation or an ingress timeout aborts the upload.  The request never
    reached DSH, and nothing can be delivered to the peer that left, so the
    honest outcome is 499 (nginx's "client closed request").  Letting it escape
    would make Starlette's ``ServerErrorMiddleware`` log one ERROR traceback per
    aborted request, which buries real faults.  It also covers the control
    routes that read a body (signup and login), not just the proxy.
    """
    return Response(status_code=CLIENT_CLOSED_REQUEST)


async def k8s_api_error(request: Request, exc: ApiException) -> Response:
    """Answer a Kubernetes API failure with 503 instead of a bare 500.

    The gateway is the only path between the browser and the cluster, so an
    API outage, a throttle or a missing RBAC verb is a server-side
    availability problem, not a client error.  A 503 keeps ingress and
    browser retry semantics honest, and the body is a fixed message: the
    Kubernetes ``Status`` payload can name cluster objects and is never
    proxied.  The API ``status``/``reason`` is logged once, credential-free.
    """
    print(
        "gateway: kubernetes API error: "
        f"status={getattr(exc, 'status', None)} reason={getattr(exc, 'reason', None)}",
        flush=True,
    )
    return JSONResponse(
        {"error": "cluster API unavailable, retry shortly"},
        status_code=503,
        headers={"Retry-After": "10"},
    )


def create_app(
    settings: Settings | None = None,
    k8s=None,
    http_client: httpx.AsyncClient | None = None,
    ws_connect=None,
) -> Starlette:
    """Build the ASGI app.  All collaborators are injectable for tests."""
    settings = settings or Settings.from_env()
    k8s = k8s if k8s is not None else Kubernetes(settings.namespace)
    owns_http_client = http_client is None
    if http_client is None:
        http_client = httpx.AsyncClient(follow_redirects=False, timeout=settings.http_timeout)
    gateway = Gateway(settings, k8s, http_client, ws_connect or websockets.connect)
    routes = [
        Route("/healthz", gateway.healthz),
        Route("/readyz", gateway.readyz),
        Route("/", gateway.landing),
        Route("/users", gateway.signup, methods=["POST"]),
        Route("/login", gateway.login, methods=["POST"]),
        Route("/logout", gateway.logout, methods=["POST"]),
        Route("/recreate", gateway.recreate, methods=["POST"]),
        Route("/users/{user}", gateway.get_user),
        Route("/users/{user}", gateway.delete_user, methods=["DELETE"]),
        Route("/u/{user}", gateway.redirect_to_workspace),
        Route(
            "/u/{user}/{path:path}",
            gateway.proxy_http,
            methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
        ),
        WebSocketRoute("/u/{user}/{path:path}", gateway.proxy_ws),
    ]
    app = Starlette(
        routes=routes,
        exception_handlers={ClientDisconnect: client_gone, ApiException: k8s_api_error},
        lifespan=_lifespan(gateway, http_client if owns_http_client else None),
    )
    app.state.gateway = gateway
    return app
