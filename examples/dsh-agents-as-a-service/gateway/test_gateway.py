"""Unit tests for the browser-usable DSH gateway.

Everything here runs without a cluster: the Kubernetes adapter, the upstream
httpx client and the WebSocket connector are injected fakes.  The HTTP tests
drive the real ASGI app through ``httpx.ASGITransport``; the WebSocket tests
use Starlette's ``TestClient`` (which runs the lifespan) against a fake
``ws_connect`` async context manager.
"""

import asyncio
import contextlib
import hashlib
import json
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from kubernetes.client.exceptions import ApiException
from starlette.responses import Response
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from gateway import (
    Session,
    Settings,
    UserExists,
    advertises_user,
    browser_proto,
    claim_name,
    claim_user,
    condition,
    create_app,
    derive_state,
    extract_dsh_cookies,
    filtered_query,
    gateway_managed,
    parse_dsh_launch_token,
    parse_timestamp,
    rewrite_location,
    same_origin,
    sessions_running,
    token_matches,
)

TOKEN = "s3cret-token"
POD_UID = "pod-uid-1"
POD_IP = "10.0.0.7"
FQDN = "dsh-alice-sbx.test-ns.svc.cluster.local"


def dsh_response(status=200, content=b"", headers=None):
    """A MockTransport response that is a real stream (``aiter_raw`` works)."""
    return httpx.Response(status, headers=headers, stream=httpx.ByteStream(content))


# --- fakes -----------------------------------------------------------------


class FakeK8s:
    def __init__(self):
        self.claims = {}
        self.sandboxes = {}
        self.pods = {}
        self.logs = {}
        self.created = []
        self.deleted = []
        self.patches = []
        self.token_patches = []
        self.conflict_on_create = False
        self.get_claim_error = None
        self.get_sandbox_errors = []
        self.patch_error = None
        self.api_error = None

    async def get_claim(self, user):
        if self.get_claim_error is not None:
            raise self.get_claim_error
        return self.claims.get(user)

    async def check_api(self, timeout=2.0):
        if self.api_error is not None:
            raise self.api_error

    async def create_claim(self, user, token_hash, pool):
        if self.conflict_on_create:
            raise UserExists(user)
        self.created.append((user, token_hash, pool))
        self.claims.setdefault(user, {"metadata": {"name": claim_name(user)}})

    async def delete_claim(self, user):
        self.deleted.append(user)
        self.claims.pop(user, None)

    async def list_claims(self):
        return list(self.claims.values())

    async def get_sandbox(self, name):
        if self.get_sandbox_errors:
            raise self.get_sandbox_errors.pop(0)
        return self.sandboxes.get(name)

    async def patch_operating_mode(self, name, mode):
        if self.patch_error is not None:
            raise self.patch_error
        self.patches.append((name, mode))

    async def patch_token(self, user, token_hash):
        if self.patch_error is not None:
            raise self.patch_error
        self.token_patches.append((user, token_hash))
        claim = self.claims.get(user)
        if claim is not None:
            annotations = claim.setdefault("metadata", {}).setdefault("annotations", {})
            annotations["aaas.example.com/token-sha256"] = token_hash

    async def get_pod(self, name):
        return self.pods.get(name)

    async def read_pod_logs(self, name, container, tail_lines):
        return self.logs.get(name, "")


class FakeUpstream:
    """An httpx.MockTransport handler for both the handshake and the proxy."""

    def __init__(self):
        self.requests = []
        self.handshake_requests = []
        self.handshake_status = 303
        self.handshake_cookies = ["dsh-auth-a=one; Path=/; HttpOnly; SameSite=Strict"]
        self.proxy_handler = None
        self.proxy_requests = []
        # DSH agent-activity probe (POST /api/session/list).  Default: a
        # well-formed empty list, i.e. provably idle, so the pre-existing
        # sweeper tests keep suspending as before.  Set ``sessions`` to rows
        # with ``running: True`` to simulate a busy turn, or
        # ``session_list_status``/``session_list_handler`` to inject a failure.
        self.sessions = []
        self.session_list_status = 200
        self.session_list_handler = None
        self.session_list_requests = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/" and "token=" in str(request.url.query):
            self.handshake_requests.append(request)
            cookies = self.handshake_cookies
            index = min(len(self.handshake_requests) - 1, len(cookies) - 1)
            return dsh_response(
                self.handshake_status,
                headers=[
                    ("location", "/"),
                    ("set-cookie", cookies[index]),
                ],
            )
        if request.url.path == "/api/session/list":
            self.session_list_requests.append(request)
            if self.session_list_handler is not None:
                return self.session_list_handler(request)
            # The real DSH wraps the answer in its Connection RPC envelope
            # ({"type": "server-response", "result": {"ok": true, "value": ...}}).
            return dsh_response(
                self.session_list_status,
                json.dumps(
                    {
                        "type": "server-response",
                        "rpcId": "dsh-gateway-activity-probe",
                        "result": {"ok": True, "value": {"items": self.sessions}},
                    }
                ).encode(),
                {"content-type": "application/json"},
            )
        self.proxy_requests.append(request)
        if self.proxy_handler is not None:
            return self.proxy_handler(request)
        return dsh_response(200, b"hello from DSH", {"content-type": "text/plain"})


class FakeWS:
    """Async context manager matching websockets' ClientConnection subset.

    ``accept_error`` is what Starlette's ``accept`` raises once the client has
    already disconnected during the request (it waits for the ``connect``
    message and sees the disconnect instead).
    """

    def __init__(self):
        self.sent = []
        self.closed = False
        self.close_code = None
        self.subprotocol = None
        self.accept_error = None
        self._stage = 0
        self._sent_event = asyncio.Event()

    async def send(self, data):
        if self.accept_error is not None:
            raise self.accept_error
        self.sent.append(data)
        self._sent_event.set()

    async def close(self, code=1000):
        self.closed = True
        self.close_code = code

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._stage == 0:
            self._stage = 1
            return "welcome"
        if self._stage == 1:
            await self._sent_event.wait()
            self._stage = 2
            return "pong"
        raise StopAsyncIteration

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        # websockets' ClientConnection.__aexit__ closes the connection; the
        # fake must too, or a test cannot tell "closed" from "leaked".
        if not self.closed:
            await self.close()
        return False


class FakeWSConnect:
    def __init__(self):
        self.calls = []
        self.instances = []
        self.error = None
        self.accept_error = None

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.error is not None:
            raise self.error
        ws = FakeWS()
        ws.accept_error = self.accept_error
        self.instances.append(ws)
        return ws


def add_user(k8s, user="alice", token=TOKEN, ready=True, pod_name=None, suffix=""):
    """Populate the fake API objects for a Ready (or Waking) user."""
    sandbox_name = f"dsh-{user}-sbx{suffix}"
    pod_name = pod_name or sandbox_name
    k8s.claims[user] = {
        "metadata": {
            "name": claim_name(user),
            "annotations": {
                "aaas.example.com/token-sha256": hashlib.sha256(token.encode()).hexdigest()
            },
        },
        "status": {"sandbox": {"name": sandbox_name}},
    }
    k8s.sandboxes[sandbox_name] = {
        "metadata": {"name": sandbox_name, "annotations": {}},
        "spec": {},
        "status": {
            "conditions": [{"type": "Ready", "status": "True"}] if ready else [],
            "serviceFQDN": FQDN,
            "podIPs": [POD_IP],
        },
    }
    k8s.pods[pod_name] = {"metadata": {"name": pod_name, "uid": POD_UID}}
    k8s.logs[pod_name] = f"booting\ndsh web: http://10.0.0.7:3080/?token={TOKEN}-launch\n"
    return sandbox_name, pod_name


# --- browser sessions ------------------------------------------------------
#
# A browser session is an opaque server-side id.  Tests must never forge a
# cookie (or a bearer token); they mint a real session through the gateway so
# the production lookup path is exercised.


def mint_session(env, user="alice") -> tuple[str, str]:
    """Mint a server-side session for ``user``; returns ``(cookie_name, sid)``."""
    response = Response()
    sid = env.gateway.set_session(response, user)
    return env.gateway.settings.cookie_name, sid


def session_dict(env, user="alice") -> dict:
    name, sid = mint_session(env, user)
    return {name: sid}


def session_cookie(env, user="alice") -> str:
    name, sid = mint_session(env, user)
    return f"{name}={sid}"


def response_session_user(env, response) -> str:
    """The user of the server-side session a response just set."""
    cookie = response.headers["set-cookie"]
    value = cookie.split(";", 1)[0].split("=", 1)[1]
    session = env.gateway.state.sessions.get(value)
    assert session is not None, "response did not set a server-side session"
    return session.user


@pytest.fixture
def env():
    settings = Settings(
        namespace="test-ns",
        pool="test-pool",
        idle_timeout=60,
        wake_timeout=1,
        sweep_interval=3600,
        upstream_retry_delay=0,
    )
    k8s = FakeK8s()
    upstream = FakeUpstream()
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(upstream), timeout=5)
    ws_connect = FakeWSConnect()
    app = create_app(
        settings=settings,
        k8s=k8s,
        http_client=http_client,
        ws_connect=ws_connect,
    )
    return SimpleNamespace(
        app=app,
        gateway=app.state.gateway,
        settings=settings,
        k8s=k8s,
        upstream=upstream,
        ws_connect=ws_connect,
        http_client=http_client,
    )


def asgi_client(env, cookies=None):
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=env.app),
        base_url="http://gateway.test",
    )
    if cookies:
        client.cookies.update(cookies)
    return client


def stale_handshake(env):
    env.gateway.state.handshake[("alice", POD_UID, "gateway.test")] = "dsh-auth-a=stale"


def raw_scope(method, path, headers=()):
    """An ASGI HTTP scope for driving the app without an httpx client.

    ``spec_version`` matches what uvicorn 0.54 advertises (2.3), which is what
    puts ``StreamingResponse`` on its disconnect-listening path.
    """
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "server": ("gateway.test", 80),
        "client": ("10.0.0.9", 4321),
        "headers": [(b"host", b"gateway.test"), *headers],
    }


async def asgi_call(env, scope, receive):
    """Drive the app with a scripted ``receive`` and return the sent messages.

    An exception escaping the app fails the test, which is exactly how a
    ``ClientDisconnect``-induced traceback used to surface.
    """
    sent = []

    async def send(message):
        sent.append(message)

    await env.app(scope, receive, send)
    return sent


# --- pure helpers ----------------------------------------------------------


def test_condition_true_when_status_matches():
    obj = {"status": {"conditions": [{"type": "Ready", "status": "True"}]}}
    assert condition(obj, "Ready") is True


def test_condition_false_when_status_is_false():
    obj = {"status": {"conditions": [{"type": "Ready", "status": "False"}]}}
    assert condition(obj, "Ready") is False


def test_condition_false_when_type_absent():
    obj = {"status": {"conditions": [{"type": "Suspended", "status": "True"}]}}
    assert condition(obj, "Ready") is False


def test_condition_false_when_no_status():
    assert condition({}, "Ready") is False


def test_derive_state_provisioning_when_sandbox_missing():
    assert derive_state(None) == "Provisioning"


def test_derive_state_ready():
    sandbox = {"spec": {}, "status": {"conditions": [{"type": "Ready", "status": "True"}]}}
    assert derive_state(sandbox) == "Ready"


def test_derive_state_waking_when_not_yet_ready():
    sandbox = {"spec": {"operatingMode": "Running"}, "status": {"conditions": []}}
    assert derive_state(sandbox) == "Waking"


def test_derive_state_suspended():
    sandbox = {
        "spec": {"operatingMode": "Suspended"},
        "status": {"conditions": [{"type": "Suspended", "status": "True"}]},
    }
    assert derive_state(sandbox) == "Suspended"


def test_derive_state_suspending_while_mode_flipped_but_not_settled():
    sandbox = {"spec": {"operatingMode": "Suspended"}, "status": {"conditions": []}}
    assert derive_state(sandbox) == "Suspending"


def test_claim_name_and_user_roundtrip():
    assert claim_name("alice") == "dsh-alice"
    assert claim_user({"metadata": {"name": "dsh-alice"}}) == "alice"


def test_gateway_managed_requires_ownership_annotation():
    managed = {"metadata": {"annotations": {"aaas.example.com/managed-by": "dsh-gateway"}}}
    manual = {"metadata": {"name": "dsh-alice"}}
    other = {"metadata": {"annotations": {"aaas.example.com/managed-by": "someone"}}}
    assert gateway_managed(managed) is True
    assert gateway_managed(manual) is False
    assert gateway_managed(other) is False


def test_parse_dsh_launch_token_from_real_log_line():
    log = (
        "2026-10-21T10:00:00Z starting\n"
        "dsh web: http://10.244.1.7:3080/?token=abc-_123XYZ\n"
        "some later line\n"
    )
    assert parse_dsh_launch_token(log) == "abc-_123XYZ"


def test_parse_dsh_launch_token_uses_last_match():
    log = (
        "dsh web: http://10.0.0.1:3080/?token=old\n"
        "restart\n"
        "dsh web: http://10.0.0.2:3080/?token=new\n"
    )
    assert parse_dsh_launch_token(log) == "new"


@pytest.mark.parametrize(
    "log",
    ["", "no token here", "dsh web: http://10.0.0.1:3080/?token=", "dsh web: garbage"],
)
def test_parse_dsh_launch_token_returns_none_without_token(log):
    assert parse_dsh_launch_token(log) is None


def test_extract_dsh_cookies_keeps_only_dsh_auth_pairs():
    headers = [
        "dsh-auth-a=one; Path=/; HttpOnly; SameSite=Strict",
        "other=two; Path=/",
        "dsh-auth-b=three; Path=/",
    ]
    assert extract_dsh_cookies(headers) == "dsh-auth-a=one; dsh-auth-b=three"


def test_same_origin_origin_header():
    assert same_origin({"host": "gw.test", "origin": "http://gw.test"}) is True
    assert same_origin({"host": "gw.test", "origin": "http://evil.test"}) is False


def test_same_origin_referer_fallback_and_missing():
    assert same_origin({"host": "gw.test", "referer": "http://gw.test/u/a/"}) is True
    assert same_origin({"host": "gw.test"}) is False


def test_browser_proto_reads_only_the_outermost_hop():
    # oauth2-proxy and Traefik append; the left-most entry is the browser's.
    assert browser_proto({"x-forwarded-proto": "https"}) == "https"
    assert browser_proto({"x-forwarded-proto": "https, http"}) == "https"
    assert browser_proto({"x-forwarded-proto": " HTTPS "}) == "https"


def test_browser_proto_defaults_to_http_for_a_direct_path():
    # No proxy in front (the base manifest's port-forward demo) or an
    # unrecognised value: plain HTTP, trust only the Host.
    assert browser_proto({}) == "http"
    assert browser_proto({"x-forwarded-proto": ""}) == "http"
    assert browser_proto({"x-forwarded-proto": "ftp"}) == "http"
    assert browser_proto({"x-forwarded-proto": "http, https"}) == "http"


def test_rewrite_location_prefixes_absolute_paths_only():
    assert rewrite_location("/", "alice") == "/u/alice/"
    assert rewrite_location("/assets/app.js", "alice") == "/u/alice/assets/app.js"
    assert rewrite_location("http://x/absolute", "alice") == "http://x/absolute"
    assert rewrite_location("//other/path", "alice") == "//other/path"
    assert rewrite_location("/u/alice/already", "alice") == "/u/alice/already"


def test_rewrite_location_drops_launch_token():
    assert rewrite_location("/?token=secret", "alice") == "/u/alice/"


def test_filtered_query_removes_token_only():
    assert filtered_query("a=1&token=x&b=2&token=y") == "a=1&b=2"


def test_filtered_query_preserves_vite_combined_module_url():
    """DSH's ``plugins/??<specifiers>`` query must reach the upstream verbatim."""
    raw = "?@deepseek-ai/dsh-client-modules/client.js&rev=a1bf7d6a56f9"
    assert filtered_query(raw) == raw
    assert filtered_query(raw + "&token=x") == raw


def test_filtered_query_drops_an_encoded_token_parameter():
    assert filtered_query("a=1&to%6Ben=x&b=2") == "a=1&b=2"


def test_token_matches_is_timing_safe_hash_check():
    claim = {
        "metadata": {
            "annotations": {
                "aaas.example.com/token-sha256": hashlib.sha256(TOKEN.encode()).hexdigest()
            }
        }
    }
    assert token_matches(claim, TOKEN) is True
    assert token_matches(claim, "wrong") is False
    assert token_matches(claim, "") is False
    assert token_matches({"metadata": {}}, TOKEN) is False


def test_settings_from_env(monkeypatch):
    monkeypatch.setenv("NAMESPACE", "ns-x")
    monkeypatch.setenv("POOL", "pool-x")
    monkeypatch.setenv("IDLE_TIMEOUT", "7")
    monkeypatch.setenv("WAKE_TIMEOUT", "8")
    monkeypatch.setenv("DSH_PORT", "9999")
    monkeypatch.setenv("DSH_LOG_TAIL_LINES", "42")
    monkeypatch.setenv("COOKIE_NAME", "sid")
    monkeypatch.setenv("COOKIE_SECURE", "true")
    monkeypatch.setenv("COOKIE_MAX_AGE", "100")
    monkeypatch.setenv("MAX_BODY_MB", "2")
    monkeypatch.setenv("HTTP_TIMEOUT", "12.5")
    monkeypatch.setenv("AUTH_PROXY_HEADER", "X-Forwarded-User")
    monkeypatch.setenv("AUTH_RATE_LIMIT", "5")
    monkeypatch.setenv("AUTH_RATE_WINDOW", "30")
    monkeypatch.setenv("SIGNUP_INVITE_CODE", "invite-x")
    monkeypatch.setenv("UPSTREAM_HEADER_ALLOWLIST", "X-Custom, Accept")
    monkeypatch.setenv("MAX_IN_FLIGHT_PER_USER", "4")
    monkeypatch.setenv("WS_MAX_MESSAGE_BYTES", "1024")
    settings = Settings.from_env()
    assert settings.namespace == "ns-x"
    assert settings.pool == "pool-x"
    assert settings.idle_timeout == 7
    assert settings.wake_timeout == 8
    assert settings.dsh_port == 9999
    assert settings.dsh_log_tail_lines == 42
    assert settings.cookie_name == "sid"
    assert settings.cookie_secure is True
    assert settings.cookie_max_age == 100
    assert settings.max_body_bytes == 2 * 1024 * 1024
    assert settings.http_timeout == 12.5
    assert settings.auth_proxy_header == "X-Forwarded-User"
    assert settings.auth_rate_limit == 5
    assert settings.auth_rate_window == 30
    assert settings.signup_invite_code == "invite-x"
    assert settings.upstream_header_allowlist == frozenset({"x-custom", "accept"})
    assert settings.max_in_flight_per_user == 4
    assert settings.ws_max_message_bytes == 1024


def test_settings_auth_proxy_header_defaults_to_none(monkeypatch):
    monkeypatch.delenv("AUTH_PROXY_HEADER", raising=False)
    monkeypatch.setenv("ALLOW_INSECURE_COOKIES", "1")
    assert Settings.from_env().auth_proxy_header is None


def test_settings_from_env_rejects_insecure_cookies_by_default(monkeypatch):
    monkeypatch.delenv("COOKIE_SECURE", raising=False)
    monkeypatch.delenv("ALLOW_INSECURE_COOKIES", raising=False)
    with pytest.raises(RuntimeError, match="insecure session cookie"):
        Settings.from_env()


def test_settings_from_env_allows_insecure_cookies_with_the_explicit_flag(monkeypatch):
    monkeypatch.delenv("COOKIE_SECURE", raising=False)
    monkeypatch.setenv("ALLOW_INSECURE_COOKIES", "1")
    monkeypatch.delenv("COOKIE_NAME", raising=False)
    settings = Settings.from_env()
    assert settings.cookie_secure is False
    assert settings.cookie_name == "dsh_gw_session"


def test_settings_default_cookie_name_is_host_prefixed_when_secure(monkeypatch):
    monkeypatch.setenv("COOKIE_SECURE", "true")
    monkeypatch.delenv("COOKIE_NAME", raising=False)
    assert Settings.from_env().cookie_name == "__Host-dsh_gw_session"


def test_settings_explicit_cookie_name_wins(monkeypatch):
    monkeypatch.setenv("COOKIE_SECURE", "true")
    monkeypatch.setenv("COOKIE_NAME", "sid")
    assert Settings.from_env().cookie_name == "sid"


def test_settings_upstream_header_allowlist_unset_means_denylist_mode(monkeypatch):
    monkeypatch.setenv("ALLOW_INSECURE_COOKIES", "1")
    monkeypatch.delenv("UPSTREAM_HEADER_ALLOWLIST", raising=False)
    assert Settings.from_env().upstream_header_allowlist is None
    monkeypatch.setenv("UPSTREAM_HEADER_ALLOWLIST", "")
    assert Settings.from_env().upstream_header_allowlist == frozenset()


# --- Kubernetes adapter ----------------------------------------------------


@pytest.mark.asyncio
async def test_kubernetes_create_claim_body(monkeypatch):
    from gateway import Kubernetes

    calls = []

    async def fake_call(which, method, *args):
        calls.append((which, method, args))

    k8s = Kubernetes("test-ns")
    monkeypatch.setattr(k8s, "_call", fake_call)
    await k8s.create_claim("alice", "hash", "test-pool")

    which, method, args = calls[0]
    assert which == "crd"
    assert method == "create_namespaced_custom_object"
    body = args[4]
    assert body["metadata"]["name"] == "dsh-alice"
    assert body["metadata"]["annotations"]["aaas.example.com/token-sha256"] == "hash"
    assert body["metadata"]["annotations"]["aaas.example.com/managed-by"] == "dsh-gateway"
    assert body["spec"]["warmPoolRef"]["name"] == "test-pool"
    assert body["spec"]["additionalPodMetadata"]["labels"]["sandbox.users.io/dsh-user"] == "alice"


@pytest.mark.asyncio
async def test_kubernetes_maps_404_to_none_and_propagates_other_errors(monkeypatch):
    from gateway import Kubernetes

    k8s = Kubernetes("test-ns")
    calls = {"n": 0}

    async def fake_call(which, method, *args):
        calls["n"] += 1
        raise ApiException(status=404 if calls["n"] == 1 else 500)

    monkeypatch.setattr(k8s, "_call", fake_call)
    assert await k8s.get_claim("alice") is None
    with pytest.raises(ApiException):
        await k8s.get_claim("alice")


@pytest.mark.asyncio
async def test_kubernetes_read_pod_logs_forwards_container_and_tail(monkeypatch):
    from gateway import Kubernetes

    calls = []

    class Core:
        def read_namespaced_pod_log(self, *args, **kwargs):
            calls.append((args, kwargs))
            return "log line"

    k8s = Kubernetes("test-ns")
    monkeypatch.setattr(k8s, "_clients", lambda: (None, Core()))
    assert await k8s.read_pod_logs("pod-1", "dsh-web", 200) == "log line"
    assert calls == [(("pod-1", "test-ns"), {"container": "dsh-web", "tail_lines": 200})]


@pytest.mark.asyncio
async def test_kubernetes_get_pod_normalises_the_v1pod_model(monkeypatch):
    """CoreV1Api returns a V1Pod model; callers index it like a dict."""
    from kubernetes.client import V1ObjectMeta, V1Pod

    from gateway import Kubernetes

    async def fake_call(which, method, *args):
        return V1Pod(metadata=V1ObjectMeta(name="dsh-alice", uid="pod-uid-9"))

    k8s = Kubernetes("test-ns")
    monkeypatch.setattr(k8s, "_call", fake_call)

    pod = await k8s.get_pod("dsh-alice")

    assert isinstance(pod, dict)
    assert pod["metadata"]["uid"] == "pod-uid-9"


def test_kubernetes_clients_initialise_once_under_concurrency(monkeypatch):
    """_call runs on a worker pool: the lazy init must not hand out a None client."""
    import gateway as gw
    from gateway import Kubernetes

    created = []

    class Crd:
        def __init__(self):
            created.append("crd")

    class SlowCore:
        def __init__(self):
            time.sleep(0.05)  # widen the window between _crd and _core
            created.append("core")

    monkeypatch.setattr(gw.k8s_client, "CustomObjectsApi", Crd)
    monkeypatch.setattr(gw.k8s_client, "CoreV1Api", SlowCore)
    monkeypatch.setattr(gw.k8s_config, "load_incluster_config", lambda: None)

    k8s = Kubernetes("test-ns")
    results = []

    def worker():
        results.append(k8s._clients())

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert all(core is not None for _, core in results)
    assert created.count("core") == 1


# --- health / landing / redirect ------------------------------------------


@pytest.mark.asyncio
async def test_healthz_needs_no_auth_and_no_cluster(env):
    async with asgi_client(env) as client:
        response = await client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.asyncio
async def test_readyz_needs_no_auth_and_checks_the_cluster_api(env):
    # The fake tracks the call; readiness must be probeable without credentials.
    async with asgi_client(env) as client:
        response = await client.get("/readyz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.asyncio
async def test_readyz_is_503_when_the_cluster_api_is_unreachable(env):
    # This is the incident /readyz exists for: the gateway process is alive and
    # /healthz is green, but it cannot resolve claims, so it must leave the
    # Service endpoints instead of routing users into 500s.
    env.k8s.api_error = ConnectionError("cluster API unreachable")
    async with asgi_client(env) as client:
        response = await client.get("/readyz")
    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}


@pytest.mark.asyncio
async def test_healthz_does_not_touch_the_cluster_at_startup():
    # No k8s injected: create_app builds the lazy Kubernetes adapter, which
    # must not load credentials until a claim/pod call actually happens.
    app = create_app(
        settings=Settings(namespace="test-ns"),
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(lambda r: dsh_response())),
        ws_connect=lambda *a, **k: None,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://gateway.test",
    ) as client:
        response = await client.get("/healthz")
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_landing_page_has_signup_and_login_forms(env):
    async with asgi_client(env) as client:
        response = await client.get("/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert 'action="/users"' in response.text
    assert 'action="/login"' in response.text
    # No invite code configured => no invite input on the landing page.
    assert 'name="invite"' not in response.text


@pytest.mark.asyncio
async def test_landing_page_shows_invite_input_only_when_configured(env):
    configure(env, signup_invite_code="let-me-in")
    async with asgi_client(env) as client:
        response = await client.get("/")
    assert response.status_code == 200
    assert 'name="invite"' in response.text


@pytest.mark.asyncio
async def test_landing_page_shows_session_when_cookie_present(env):
    async with asgi_client(env, cookies=session_dict(env)) as client:
        response = await client.get("/")
    assert "Signed in as" in response.text
    assert "/u/alice/" in response.text


@pytest.mark.asyncio
async def test_workspace_redirect_adds_trailing_slash(env):
    async with asgi_client(env) as client:
        response = await client.get("/u/alice?x=1")
    assert response.status_code == 308
    assert response.headers["location"] == "/u/alice/?x=1"


# --- signup / login / logout ----------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_user", ["Alice", "-alice", "alice-", "", "a_b", 123, None, "a" * 60])
async def test_signup_rejects_invalid_dns1123_label(env, bad_user):
    async with asgi_client(env) as client:
        response = await client.post("/users", json={"user": bad_user})
    assert response.status_code == 400
    assert env.k8s.created == []


@pytest.mark.asyncio
async def test_signup_conflict_when_claim_exists(env):
    add_user(env.k8s)
    async with asgi_client(env) as client:
        response = await client.post("/users", json={"user": "alice"})
    assert response.status_code == 409
    assert env.k8s.created == []


@pytest.mark.asyncio
async def test_signup_conflict_on_concurrent_race(env):
    env.k8s.conflict_on_create = True
    async with asgi_client(env) as client:
        response = await client.post("/users", json={"user": "alice"})
    assert response.status_code == 409


@pytest.mark.asyncio
async def test_signup_json_stores_only_hash_and_returns_token(env, monkeypatch):
    sandbox = {
        "metadata": {"name": "dsh-alice-sbx"},
        "spec": {},
        "status": {"conditions": [{"type": "Ready", "status": "True"}]},
    }

    async def ready(user, timeout):
        return sandbox

    monkeypatch.setattr(env.gateway, "wait_ready", ready)
    async with asgi_client(env) as client:
        response = await client.post("/users", json={"user": "alice"})

    assert response.status_code == 201
    body = response.json()
    assert body["user"] == "alice"
    assert body["state"] == "Ready"
    assert body["sandbox"] == "dsh-alice-sbx"
    assert body["token"]
    user, token_hash, pool = env.k8s.created[0]
    assert user == "alice"
    assert pool == "test-pool"
    assert token_hash == hashlib.sha256(body["token"].encode()).hexdigest()
    assert token_hash != body["token"]
    # The JSON API also gets a browser session cookie (HttpOnly, SameSite=Lax)
    # carrying only an opaque server-side session id, never the user/token.
    cookie = response.headers["set-cookie"]
    assert "dsh_gw_session=" in cookie
    assert f"dsh_gw_session={TOKEN}" not in cookie
    assert "HttpOnly" in cookie
    assert "SameSite=lax" in cookie
    assert response_session_user(env, response) == "alice"


@pytest.mark.asyncio
async def test_signup_returns_202_when_sandbox_not_ready(env, monkeypatch):
    async def not_ready(user, timeout):
        return None

    monkeypatch.setattr(env.gateway, "wait_ready", not_ready)
    async with asgi_client(env) as client:
        response = await client.post("/users", json={"user": "alice"})
    assert response.status_code == 202
    assert response.json()["state"] == "Provisioning"


@pytest.mark.asyncio
async def test_signup_form_redirects_and_sets_session_cookie(env, monkeypatch):
    async def not_ready(user, timeout):
        return None

    monkeypatch.setattr(env.gateway, "wait_ready", not_ready)
    async with asgi_client(env) as client:
        response = await client.post(
            "/users",
            data={"user": "bob"},
            headers={"content-type": "application/x-www-form-urlencoded"},
        )
    assert response.status_code == 303
    assert response.headers["location"] == "/u/bob/"
    assert response_session_user(env, response) == "bob"


@pytest.mark.asyncio
async def test_signup_body_limit_returns_413(env):
    env.settings = Settings(**{**env.settings.__dict__, "max_body_bytes": 8})
    env.gateway.settings = env.settings
    async with asgi_client(env) as client:
        response = await client.post(
            "/users",
            content=json.dumps({"user": "alice"}),
            headers={"content-type": "application/json"},
        )
    assert response.status_code == 413


@pytest.mark.asyncio
async def test_login_form_sets_cookie_and_redirects(env):
    add_user(env.k8s)
    async with asgi_client(env) as client:
        response = await client.post(
            "/login",
            data={"user": "alice", "token": TOKEN},
            headers={"content-type": "application/x-www-form-urlencoded"},
        )
    assert response.status_code == 303
    assert response.headers["location"] == "/u/alice/"
    assert response_session_user(env, response) == "alice"


@pytest.mark.asyncio
async def test_secure_session_cookie_uses_the_host_prefix_and_flags(env):
    configure(env, cookie_secure=True, cookie_name="__Host-dsh_gw_session")
    add_user(env.k8s)
    async with asgi_client(env) as client:
        response = await client.post(
            "/login",
            data={"user": "alice", "token": TOKEN},
            headers={"content-type": "application/x-www-form-urlencoded"},
        )
    cookie = response.headers["set-cookie"]
    assert cookie.startswith("__Host-dsh_gw_session=")
    assert "Secure" in cookie
    assert "HttpOnly" in cookie
    assert "Path=/" in cookie
    assert "SameSite=lax" in cookie
    assert "Domain=" not in cookie
    # The value is an opaque session id, not <user>:<token>.
    assert "alice" not in cookie.split(";", 1)[0]
    assert TOKEN not in cookie


@pytest.mark.asyncio
async def test_login_json_and_failures(env):
    add_user(env.k8s)
    async with asgi_client(env) as client:
        ok = await client.post("/login", json={"user": "alice", "token": TOKEN})
        bad = await client.post("/login", json={"user": "alice", "token": "nope"})
        missing = await client.post("/login", json={"user": "ghost", "token": TOKEN})
    assert ok.status_code == 200
    assert bad.status_code == 401
    # An unknown user is a 401 too: login must not reveal which users exist.
    assert missing.status_code == 401


@pytest.mark.asyncio
async def test_logout_clears_cookie_and_revokes_the_session(env):
    add_user(env.k8s)
    name, sid = mint_session(env)
    assert env.gateway.session_for(sid) is not None
    async with asgi_client(env, cookies={name: sid}) as client:
        response = await client.post("/logout")
    assert response.status_code == 303
    assert response.headers["location"] == "/"
    assert "dsh_gw_session=" in response.headers["set-cookie"]
    assert "Max-Age=0" in response.headers["set-cookie"]
    # The old sid is dead server-side, not just deleted from the browser.
    assert env.gateway.session_for(sid) is None
    async with asgi_client(env, cookies={name: sid}) as client:
        replay = await client.get("/users/alice")
    assert replay.status_code == 401


@pytest.mark.asyncio
async def test_logout_deletion_cookie_is_secure_for_the_host_prefix(env):
    """A __Host- cookie can only be cleared by a Secure deletion Set-Cookie."""
    configure(env, cookie_secure=True, cookie_name="__Host-dsh_gw_session")
    add_user(env.k8s)
    name, sid = mint_session(env)
    assert name == "__Host-dsh_gw_session"
    async with asgi_client(env, cookies={name: sid}) as client:
        response = await client.post("/logout")
    assert response.status_code == 303
    cookie = response.headers["set-cookie"]
    assert cookie.startswith("__Host-dsh_gw_session=")
    assert "Max-Age=0" in cookie
    assert "Path=/" in cookie
    assert "Secure" in cookie
    assert "Domain=" not in cookie


# --- signup invite / auth abuse controls -----------------------------------


def configure(env, **overrides):
    """Return a copy of the fixture settings with overrides applied."""
    env.settings = Settings(**{**env.settings.__dict__, **overrides})
    env.gateway.settings = env.settings
    return env


@pytest.mark.asyncio
async def test_signup_requires_invite_when_configured(env, monkeypatch):
    configure(env, signup_invite_code="invite-code")

    async def not_ready(user, timeout):
        return None

    monkeypatch.setattr(env.gateway, "wait_ready", not_ready)
    async with asgi_client(env) as client:
        missing = await client.post("/users", json={"user": "alice"})
        wrong = await client.post("/users", json={"user": "alice", "invite": "nope"})
        good = await client.post("/users", json={"user": "alice", "invite": "invite-code"})
    assert missing.status_code == 403
    assert wrong.status_code == 403
    assert good.status_code == 202
    assert [created[0] for created in env.k8s.created] == ["alice"]


@pytest.mark.asyncio
async def test_invite_is_checked_before_the_user_lookup(env):
    configure(env, signup_invite_code="invite-code")
    add_user(env.k8s)
    async with asgi_client(env) as client:
        response = await client.post("/users", json={"user": "alice"})
    # 403, not 409: an unauthenticated caller cannot probe for existing users.
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_invite_accepts_the_header_and_the_form_field(env, monkeypatch):
    configure(env, signup_invite_code="invite-code")

    async def not_ready(user, timeout):
        return None

    monkeypatch.setattr(env.gateway, "wait_ready", not_ready)
    async with asgi_client(env) as client:
        via_header = await client.post(
            "/users",
            json={"user": "alice"},
            headers={"X-Signup-Invite": "invite-code"},
        )
        via_form = await client.post(
            "/users",
            data={"user": "bob", "invite": "invite-code"},
            headers={"content-type": "application/x-www-form-urlencoded"},
        )
    assert via_header.status_code == 202
    assert via_form.status_code == 303


@pytest.mark.asyncio
async def test_form_auth_rejects_cross_origin_requests(env):
    add_user(env.k8s)
    form = {"content-type": "application/x-www-form-urlencoded"}
    async with asgi_client(env) as client:
        signup = await client.post(
            "/users", data={"user": "bob"}, headers={**form, "Origin": "http://evil.test"}
        )
        login = await client.post(
            "/login",
            data={"user": "alice", "token": TOKEN},
            headers={**form, "Origin": "http://evil.test"},
        )
        referer = await client.post(
            "/login",
            data={"user": "alice", "token": TOKEN},
            headers={**form, "Referer": "http://evil.test/login"},
        )
        same_origin = await client.post(
            "/login",
            data={"user": "alice", "token": TOKEN},
            headers={**form, "Origin": "http://gateway.test"},
        )
    assert signup.status_code == 403
    assert login.status_code == 403
    assert referer.status_code == 403
    assert same_origin.status_code == 303


@pytest.mark.asyncio
async def test_auth_rate_limit_returns_429_with_retry_after(env):
    configure(env, auth_rate_limit=2, auth_rate_window=60)
    add_user(env.k8s)
    async with asgi_client(env) as client:
        first = await client.post("/login", json={"user": "alice", "token": "nope"})
        second = await client.post("/login", json={"user": "alice", "token": "nope"})
        third = await client.post("/login", json={"user": "alice", "token": "nope"})
    assert first.status_code == 401
    assert second.status_code == 401
    assert third.status_code == 429
    assert int(third.headers["retry-after"]) >= 1


@pytest.mark.asyncio
async def test_auth_rate_limit_is_per_client_via_rightmost_forwarded_for(env):
    configure(env, auth_rate_limit=1, auth_rate_window=60, trusted_proxy_hops=1)
    add_user(env.k8s)
    async with asgi_client(env) as client:
        first = await client.post(
            "/login",
            json={"user": "alice", "token": "nope"},
            headers={"X-Forwarded-For": "1.1.1.1, 10.0.0.1"},
        )
        # A spoofed leftmost entry cannot escape the same rightmost-client bucket.
        same_client = await client.post(
            "/login",
            json={"user": "alice", "token": "nope"},
            headers={"X-Forwarded-For": "9.9.9.9, 10.0.0.1"},
        )
        other_client = await client.post(
            "/login",
            json={"user": "alice", "token": "nope"},
            headers={"X-Forwarded-For": "10.0.0.2"},
        )
    assert first.status_code == 401
    assert same_client.status_code == 429
    assert other_client.status_code == 401


@pytest.mark.asyncio
async def test_auth_rate_limit_zero_disables_it(env):
    configure(env, auth_rate_limit=0)
    add_user(env.k8s)
    async with asgi_client(env) as client:
        responses = [
            await client.post("/login", json={"user": "alice", "token": "nope"}) for _ in range(40)
        ]
    assert {response.status_code for response in responses} == {401}


@pytest.mark.asyncio
async def test_signup_is_rate_limited_before_the_body_is_read(env):
    """429 wins over parsing: an abusive client cannot even submit a body."""
    configure(env, auth_rate_limit=1, auth_rate_window=60)
    async with asgi_client(env) as client:
        # Spend the single allowed auth attempt on a login, then hit signup.
        await client.post("/login", json={"user": "alice", "token": "nope"})
        limited = await client.post("/users", content=b"not json at all")
    assert limited.status_code == 429
    assert env.k8s.created == []


# --- auth ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_user_requires_valid_bearer_or_cookie(env):
    add_user(env.k8s)
    async with asgi_client(env) as client:
        forbidden = await client.get("/users/alice", headers={"Authorization": "Bearer wrong"})
        bearer = await client.get("/users/alice", headers={"Authorization": f"Bearer {TOKEN}"})
        cookie = await client.get(
            "/users/alice",
            headers={"Cookie": session_cookie(env)},
        )
        wrong_user_cookie = await client.get(
            "/users/alice",
            headers={"Cookie": session_cookie(env, "bob")},
        )
    assert forbidden.status_code == 401
    assert bearer.status_code == 200
    assert bearer.json()["state"] == "Ready"
    assert cookie.status_code == 200
    assert wrong_user_cookie.status_code == 401


@pytest.mark.asyncio
async def test_get_user_not_found(env):
    async with asgi_client(env) as client:
        response = await client.get("/users/alice")
    assert response.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/users/Alice", "/u/Alice/", "/u/Alice"])
async def test_invalid_user_in_path_is_404(env, path):
    async with asgi_client(env) as client:
        response = await client.get(path)
    assert response.status_code == 404
    assert env.k8s.claims == {}


@pytest.mark.asyncio
async def test_delete_user_requires_auth(env):
    add_user(env.k8s)
    async with asgi_client(env) as client:
        response = await client.delete("/users/alice", headers={"Authorization": "Bearer wrong"})
    assert response.status_code == 401
    assert env.k8s.deleted == []


@pytest.mark.asyncio
async def test_delete_with_cookie_requires_same_origin(env):
    add_user(env.k8s)
    env.gateway.state.handshake[("alice", POD_UID, "gateway.test")] = "dsh-auth-a=x"
    cookies = session_dict(env)
    async with asgi_client(env, cookies=cookies) as client:
        missing = await client.delete("/users/alice")
        cross = await client.delete("/users/alice", headers={"Origin": "http://evil.test"})
        good = await client.delete("/users/alice", headers={"Origin": "http://gateway.test"})
    assert missing.status_code == 403
    assert cross.status_code == 403
    assert good.status_code == 200
    assert env.k8s.deleted == ["alice"]
    assert env.gateway.state.handshake == {}


@pytest.mark.asyncio
async def test_delete_with_bearer_does_not_need_origin(env):
    add_user(env.k8s)
    async with asgi_client(env) as client:
        response = await client.delete("/users/alice", headers={"Authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_delete_missing_claim_is_404(env):
    add_user(env.k8s)
    env.k8s.claims.clear()
    async with asgi_client(env) as client:
        response = await client.delete("/users/alice", headers={"Authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_unexpected_api_error_returns_503(env):
    add_user(env.k8s)
    env.k8s.get_claim_error = ApiException(status=500)
    async with asgi_client(env) as client:
        response = await client.get("/users/alice")
    assert response.status_code == 503
    assert response.headers["retry-after"] == "10"
    assert response.json() == {"error": "cluster API unavailable, retry shortly"}


@pytest.mark.asyncio
async def test_bearer_token_never_authorizes_another_user(env):
    add_user(env.k8s, "alice", token=TOKEN)
    add_user(env.k8s, "bob", token="bob-token")
    async with asgi_client(env) as client:
        alice_on_bob = await client.get("/users/bob", headers={"Authorization": f"Bearer {TOKEN}"})
        bob_on_alice = await client.get(
            "/users/alice", headers={"Authorization": "Bearer bob-token"}
        )
        alice_on_alice = await client.get(
            "/users/alice", headers={"Authorization": f"Bearer {TOKEN}"}
        )
    assert alice_on_bob.status_code == 401
    assert bob_on_alice.status_code == 401
    assert alice_on_alice.status_code == 200


@pytest.mark.asyncio
async def test_session_cookie_never_authorizes_another_user(env):
    add_user(env.k8s, "alice", token=TOKEN)
    add_user(env.k8s, "bob", token="bob-token")
    bob_cookie = session_cookie(env, "bob")
    async with asgi_client(env) as client:
        user = await client.get("/users/alice", headers={"Cookie": bob_cookie})
        proxy = await client.get("/u/alice/api/state", headers={"Cookie": bob_cookie})
    assert user.status_code == 401
    assert proxy.status_code == 401


@pytest.mark.asyncio
async def test_opaque_session_cookie_is_not_a_bearer_token(env):
    add_user(env.k8s)
    _name, sid = mint_session(env)
    async with asgi_client(env) as client:
        response = await client.get("/users/alice", headers={"Authorization": f"Bearer {sid}"})
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_expired_session_is_revoked_and_treated_as_anonymous(env):
    add_user(env.k8s)
    name, sid = mint_session(env)
    env.gateway.state.sessions[sid] = Session(user="alice", expires_at=time.time() - 1)
    async with asgi_client(env, cookies={name: sid}) as client:
        user = await client.get("/users/alice")
        landing = await client.get("/")
    assert user.status_code == 401
    assert "Signed in as" not in landing.text
    assert sid not in env.gateway.state.sessions


@pytest.mark.asyncio
async def test_delete_user_revokes_all_its_sessions(env):
    add_user(env.k8s)
    cookie = session_dict(env)
    other = session_dict(env)  # a second browser session for the same user
    async with asgi_client(env, cookies=cookie) as client:
        response = await client.delete("/users/alice", headers={"Origin": "http://gateway.test"})
    assert response.status_code == 200
    assert env.gateway.state.sessions == {}
    async with asgi_client(env, cookies=other) as client:
        landing = await client.get("/")
    assert "Signed in as" not in landing.text


# --- DSH handshake ---------------------------------------------------------


@pytest.mark.asyncio
async def test_proxy_handshakes_and_uses_browser_host(env):
    add_user(env.k8s)
    async with asgi_client(env, cookies=session_dict(env)) as client:
        response = await client.get("/u/alice/api/state")
    assert response.status_code == 200
    assert response.text == "hello from DSH"
    handshake = env.upstream.handshake_requests[0]
    assert handshake.url.host == FQDN
    assert handshake.url.port == 3080
    assert handshake.url.params["token"] == TOKEN + "-launch"
    assert handshake.headers["host"] == "gateway.test"
    proxy = env.upstream.proxy_requests[0]
    assert proxy.headers["cookie"] == "dsh-auth-a=one"


@pytest.mark.asyncio
async def test_dsh_cookie_is_cached_per_pod_uid_and_host(env):
    add_user(env.k8s)
    async with asgi_client(env, cookies=session_dict(env)) as client:
        first = await client.get("/u/alice/api/one")
        second = await client.get("/u/alice/api/two")
    assert first.status_code == second.status_code == 200
    assert len(env.upstream.handshake_requests) == 1
    assert len(env.upstream.proxy_requests) == 2


# --- browser-facing scheme ------------------------------------------------
#
# DSH's /api trust fence compares Host against its accepted authorities under
# the Origin's scheme, so a browser page served over TLS sends
# ``Origin: https://HOST`` and a `Host: HOST:3080` forwarded as plain HTTP is
# refused (403) for every API call and the remote.mux WebSocket.  The gateway
# must forward the scheme the browser actually used, on every path that
# reaches DSH.


@pytest.mark.asyncio
async def test_tls_requests_forward_the_browser_scheme_everywhere(env):
    add_user(env.k8s)
    tls_headers = {"X-Forwarded-Proto": "https", "Origin": "https://gateway.test"}
    async with asgi_client(env, cookies=session_dict(env)) as client:
        response = await client.get("/u/alice/api/state", headers=tls_headers)
    assert response.status_code == 200
    assert env.upstream.handshake_requests[0].headers["x-forwarded-proto"] == "https"
    assert env.upstream.proxy_requests[0].headers["x-forwarded-proto"] == "https"
    # DSH receives the browser's authority, which is the one its fence checks
    # against DSH_TRUSTED_HOSTS.
    assert env.upstream.proxy_requests[0].headers["host"] == "gateway.test"


@pytest.mark.asyncio
async def test_tls_ws_upgrade_forwards_the_browser_scheme(env):
    add_user(env.k8s)
    with TestClient(env.app) as client:
        with client.websocket_connect(
            "/u/alice/api/remote.mux",
            headers={
                "cookie": session_cookie(env),
                "origin": "http://testserver",
                # TestClient speaks ws:// but the deployment it stands for is
                # behind TLS; the proxy's declaration is what DSH's fence reads.
                "X-Forwarded-Proto": "https",
            },
        ) as ws:
            ws.send_text("hello")
            assert ws.receive_text() == "welcome"
            assert ws.receive_text() == "pong"
    headers = env.ws_connect.calls[0][1]["additional_headers"]
    assert headers["x-forwarded-proto"] == "https"
    assert env.upstream.handshake_requests[0].headers["x-forwarded-proto"] == "https"


@pytest.mark.asyncio
async def test_plain_http_demo_still_forwards_http(env):
    add_user(env.k8s)
    async with asgi_client(env, cookies=session_dict(env)) as client:
        response = await client.get("/u/alice/api/state")
    assert response.status_code == 200
    assert env.upstream.handshake_requests[0].headers["x-forwarded-proto"] == "http"
    assert env.upstream.proxy_requests[0].headers["x-forwarded-proto"] == "http"


@pytest.mark.asyncio
async def test_client_supplied_forwarded_proto_cannot_override_tls(env):
    # Only the outermost entry counts: a trailing entry the client appended
    # must not downgrade the scheme the TLS hop reported. A hand-written
    # ``Forwarded`` is still dropped outright.
    add_user(env.k8s)
    async with asgi_client(env, cookies=session_dict(env)) as client:
        response = await client.get(
            "/u/alice/api/state",
            headers={
                # One usable chain: oauth2-proxy appended over the browser's.
                "X-Forwarded-Proto": "https, http",
                "Forwarded": "proto=http",
            },
        )
    assert response.status_code == 200
    assert env.upstream.proxy_requests[0].headers["x-forwarded-proto"] == "https"
    assert "forwarded" not in env.upstream.proxy_requests[0].headers


def test_settings_derive_the_declared_scheme_from_cookie_secure():
    # The sweeper's activity probe has no browser request, so it reports the
    # deployment's declared scheme. The base demo is plain HTTP; an HTTPS
    # deployment sets COOKIE_SECURE=true, which is the same statement.
    assert Settings().browser_proto == "http"
    assert Settings(cookie_secure=False).browser_proto == "http"
    assert Settings(cookie_secure=True).browser_proto == "https"


@pytest.mark.asyncio
async def test_sweeper_activity_probe_reports_the_declared_scheme(env):
    env.gateway.settings = replace(env.settings, browser_proto="https")
    _sandbox_name, _pod_name = add_user(env.k8s)
    sandbox = env.k8s.sandboxes["dsh-alice-sbx"]
    assert await env.gateway.dsh_busy("alice", sandbox, FQDN, "https") is False
    probe = env.upstream.session_list_requests[0]
    assert probe.headers["x-forwarded-proto"] == "https"
    assert probe.headers["host"] == POD_IP


@pytest.mark.asyncio
async def test_missing_launch_token_returns_503_with_retry_after(env):
    _sandbox_name, pod_name = add_user(env.k8s)
    env.k8s.logs[pod_name] = "no token printed yet\n"
    async with asgi_client(env, cookies=session_dict(env)) as client:
        response = await client.get("/u/alice/api/state")
    assert response.status_code == 503
    assert response.headers["retry-after"] == "10"
    assert "launch token" in response.json()["error"]


@pytest.mark.asyncio
async def test_handshake_4xx_is_503(env):
    add_user(env.k8s)
    env.upstream.handshake_status = 401
    async with asgi_client(env, cookies=session_dict(env)) as client:
        response = await client.get("/u/alice/api/state")
    assert response.status_code == 503


@pytest.mark.asyncio
async def test_missing_cookie_in_handshake_is_503(env):
    add_user(env.k8s)
    env.upstream.handshake_cookies = ["other=1; Path=/"]
    async with asgi_client(env, cookies=session_dict(env)) as client:
        response = await client.get("/u/alice/api/state")
    assert response.status_code == 503


@pytest.mark.asyncio
async def test_handshake_error_never_leaks_the_launch_token_or_url(env):
    _sandbox_name, pod_name = add_user(env.k8s)
    secret = "super-secret-launch-token"
    env.k8s.logs[pod_name] = f"dsh web: http://10.0.0.7:3080/?token={secret}\n"
    env.upstream.handshake_status = 500
    async with asgi_client(env, cookies=session_dict(env)) as client:
        response = await client.get("/u/alice/api/state")
    assert response.status_code == 503
    body = response.text
    assert secret not in body
    assert FQDN not in body
    assert "10.0.0.7" not in body
    assert "dsh-auth" not in body


@pytest.mark.asyncio
async def test_pod_annotation_overrides_sandbox_name(env):
    sandbox_name, pod_name = add_user(env.k8s)
    env.k8s.sandboxes[sandbox_name]["metadata"]["annotations"]["agents.x-k8s.io/pod-name"] = (
        "custom-pod"
    )
    env.k8s.pods["custom-pod"] = {"metadata": {"uid": "other-uid"}}
    env.k8s.logs["custom-pod"] = env.k8s.logs[pod_name]
    async with asgi_client(env, cookies=session_dict(env)) as client:
        response = await client.get("/u/alice/api/state")
    assert response.status_code == 200
    assert ("alice", "other-uid", "gateway.test") in env.gateway.state.handshake


# --- HTTP proxy ------------------------------------------------------------


@pytest.mark.asyncio
async def test_proxy_strips_gateway_auth_cookie_and_hop_headers(env):
    add_user(env.k8s)

    def handler(request):
        return dsh_response(
            200,
            b"ok",
            {
                "content-type": "text/plain",
                "connection": "keep-alive",
                "set-cookie": "upstream=leak; Path=/",
            },
        )

    env.upstream.proxy_handler = handler
    headers = {
        "Authorization": f"Bearer {TOKEN}",
        "Cookie": session_cookie(env) + "; browser=1",
        "X-Forwarded-For": "1.2.3.4",
        "X-Forwarded-Proto": "https",
        "Host": "gateway.test",
        "Origin": "http://gateway.test",
    }
    async with asgi_client(env) as client:
        response = await client.get("/u/alice/api/foo?token=secret&x=1", headers=headers)

    assert response.status_code == 200
    proxy = env.upstream.proxy_requests[0]
    assert proxy.url.path == "/api/foo"
    assert proxy.url.query.decode() == "x=1"
    assert "authorization" not in proxy.headers
    assert proxy.headers["cookie"] == "dsh-auth-a=one"
    assert "browser=1" not in proxy.headers["cookie"]
    assert proxy.headers["host"] == "gateway.test"
    assert proxy.headers["origin"] == "http://gateway.test"
    assert proxy.headers["x-forwarded-for"] == "127.0.0.1"
    # X-Forwarded-Proto is the one forwarding header the client does choose,
    # because the gateway cannot observe the TLS-terminating leg; see
    # ``test_tls_requests_forward_the_browser_scheme_everywhere``. The port
    # default follows the declared scheme, not the plain-HTTP upstream dial.
    assert proxy.headers["x-forwarded-proto"] == "https"
    assert proxy.headers["x-forwarded-port"] == "443"
    # Upstream Set-Cookie and hop-by-hop headers never reach the browser.
    assert "set-cookie" not in response.headers
    assert "connection" not in response.headers


@pytest.mark.asyncio
async def test_proxy_strips_client_supplied_forwarding_and_sso_headers(env):
    add_user(env.k8s)
    headers = {
        "Authorization": f"Bearer {TOKEN}",
        "Forwarded": "for=evil.test;proto=https",
        "X-Forwarded-User": "bob",
        "X-Forwarded-Host": "evil.test",
        "X-Auth-Request-User": "bob",
        "X-Auth-Request-Email": "bob@evil.test",
        "X-Real-IP": "6.6.6.6",
        "Origin": "http://gateway.test",
    }
    async with asgi_client(env) as client:
        response = await client.get("/u/alice/api/state", headers=headers)
    assert response.status_code == 200
    proxy = env.upstream.proxy_requests[0]
    for name in (
        "forwarded",
        "x-forwarded-user",
        "x-auth-request-user",
        "x-auth-request-email",
        "x-real-ip",
    ):
        assert name not in proxy.headers
    # The gateway's own hop metadata comes from the real connection instead.
    assert proxy.headers["x-forwarded-for"] == "127.0.0.1"
    assert proxy.headers["x-forwarded-host"] == "gateway.test"


@pytest.mark.asyncio
async def test_proxy_upstream_header_allowlist_drops_unlisted_headers(env):
    configure(env, upstream_header_allowlist=frozenset({"x-custom-ok"}))
    add_user(env.k8s)
    headers = {
        "Authorization": f"Bearer {TOKEN}",
        "X-Custom-Ok": "keep",
        "X-Custom-Drop": "drop",
        "X-Forwarded-User": "bob",
        "Origin": "http://gateway.test",
    }
    async with asgi_client(env) as client:
        response = await client.get("/u/alice/api/state", headers=headers)
    assert response.status_code == 200
    proxy = env.upstream.proxy_requests[0]
    assert proxy.headers["x-custom-ok"] == "keep"
    assert "x-custom-drop" not in proxy.headers
    # Allowlisting never re-enables gateway-owned or spoofable headers.
    assert "authorization" not in proxy.headers
    assert "x-forwarded-user" not in proxy.headers
    assert "cookie" not in proxy.headers or proxy.headers["cookie"] == "dsh-auth-a=one"


@pytest.mark.asyncio
async def test_proxy_rejects_requests_over_the_per_user_in_flight_cap(env):
    configure(env, max_in_flight_per_user=1)
    add_user(env.k8s)
    env.gateway.state.in_flight["alice"] = 1
    async with asgi_client(env, cookies=session_dict(env)) as client:
        response = await client.get("/u/alice/api/state")
    assert response.status_code == 503
    assert "retry-after" in response.headers
    assert env.gateway.state.in_flight["alice"] == 1
    assert env.upstream.proxy_requests == []


@pytest.mark.asyncio
async def test_proxy_accepts_requests_below_the_per_user_in_flight_cap(env):
    configure(env, max_in_flight_per_user=2)
    add_user(env.k8s)
    env.gateway.state.in_flight["alice"] = 1
    async with asgi_client(env, cookies=session_dict(env)) as client:
        response = await client.get("/u/alice/api/state")
    assert response.status_code == 200
    assert env.gateway.state.in_flight["alice"] == 1  # the slot was released again


@pytest.mark.asyncio
async def test_proxy_rewrites_absolute_path_location(env):
    add_user(env.k8s)
    env.upstream.proxy_handler = lambda request: dsh_response(
        303,
        headers=[
            ("location", "/?token=leak&next=1"),
            ("set-cookie", "upstream=leak; Path=/"),
        ],
    )
    async with asgi_client(env, cookies=session_dict(env)) as client:
        response = await client.get("/u/alice/api/redirect", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/u/alice/?next=1"
    assert "set-cookie" not in response.headers


@pytest.mark.asyncio
async def test_proxy_refreshes_cookie_once_on_upstream_401(env):
    add_user(env.k8s)
    env.upstream.handshake_cookies = ["dsh-auth-a=new; Path=/"]
    stale_handshake(env)
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return dsh_response(401, b"expired")
        return dsh_response(200, b"fresh")

    env.upstream.proxy_handler = handler
    async with asgi_client(env, cookies=session_dict(env)) as client:
        response = await client.get("/u/alice/api/state")
    assert response.status_code == 200
    assert response.text == "fresh"
    assert len(calls) == 2
    assert len(env.upstream.handshake_requests) == 1  # only the forced refresh
    assert calls[1].headers["cookie"] == "dsh-auth-a=new"


@pytest.mark.asyncio
async def test_proxy_does_not_refresh_401_without_cached_cookie(env):
    add_user(env.k8s)
    env.upstream.proxy_handler = lambda request: dsh_response(401, b"no")
    async with asgi_client(env, cookies=session_dict(env)) as client:
        response = await client.get("/u/alice/api/state")
    assert response.status_code == 401
    assert len(env.upstream.proxy_requests) == 1


@pytest.mark.asyncio
async def test_proxy_upstream_connection_error_is_502(env):
    add_user(env.k8s)

    def handler(request):
        raise httpx.ConnectError("boom", request=request)

    env.upstream.proxy_handler = handler
    async with asgi_client(env, cookies=session_dict(env)) as client:
        response = await client.get("/u/alice/api/state")
    assert response.status_code == 502
    assert env.gateway.state.in_flight["alice"] == 0


@pytest.mark.asyncio
async def test_proxy_body_limit_returns_413(env):
    add_user(env.k8s)
    env.gateway.settings = Settings(**{**env.settings.__dict__, "max_body_bytes": 4})
    async with asgi_client(env) as client:
        response = await client.post(
            "/u/alice/api/echo",
            content=b"too large",
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
    assert response.status_code == 413
    assert env.gateway.state.in_flight["alice"] == 0


@pytest.mark.asyncio
async def test_proxy_rejects_body_when_content_length_is_malformed(env):
    """An unparseable Content-Length must not bypass the streaming cap.

    The header check only saves a stream; when it cannot be parsed the counting
    loop still enforces ``max_body_bytes`` (and nothing reaches DSH).
    """
    add_user(env.k8s)
    env.gateway.settings = Settings(**{**env.settings.__dict__, "max_body_bytes": 4})
    messages = [{"type": "http.request", "body": b"too large", "more_body": False}]

    async def receive():
        return messages.pop(0)

    sent = await asgi_call(
        env,
        raw_scope(
            "POST",
            "/u/alice/api/echo",
            headers=[
                (b"origin", b"http://gateway.test"),
                (b"cookie", session_cookie(env).encode()),
                (b"content-type", b"application/json"),
                (b"content-length", b"not-a-number"),
            ],
        ),
        receive,
    )
    starts = [message for message in sent if message["type"] == "http.response.start"]
    assert [start["status"] for start in starts] == [413]
    assert env.upstream.proxy_requests == []
    assert env.gateway.state.in_flight["alice"] == 0


@pytest.mark.asyncio
async def test_proxy_client_disconnect_mid_body_returns_499(env):
    """An aborted upload is answered 499 quietly and never reaches DSH."""
    add_user(env.k8s)
    messages = [
        {"type": "http.request", "body": b"partial", "more_body": True},
        {"type": "http.disconnect"},
    ]

    async def receive():
        return messages.pop(0)

    sent = await asgi_call(
        env,
        raw_scope(
            "POST",
            "/u/alice/api/echo",
            headers=[
                (b"origin", b"http://gateway.test"),
                (b"cookie", session_cookie(env).encode()),
                (b"content-type", b"application/json"),
            ],
        ),
        receive,
    )
    starts = [message for message in sent if message["type"] == "http.response.start"]
    assert [start["status"] for start in starts] == [499]
    assert env.upstream.proxy_requests == []
    assert env.gateway.state.in_flight["alice"] == 0


@pytest.mark.asyncio
async def test_signup_client_disconnect_mid_body_returns_499(env):
    """Body-reading control routes get the same treatment, not just the proxy."""
    messages = [
        {"type": "http.request", "body": b'{"user": "ali', "more_body": True},
        {"type": "http.disconnect"},
    ]

    async def receive():
        return messages.pop(0)

    sent = await asgi_call(
        env,
        raw_scope("POST", "/users", headers=[(b"content-type", b"application/json")]),
        receive,
    )
    starts = [message for message in sent if message["type"] == "http.response.start"]
    assert [start["status"] for start in starts] == [499]
    assert env.k8s.claims == {}


@pytest.mark.asyncio
async def test_proxy_client_disconnect_mid_stream_frees_slot(env):
    """Closing an open SSE-style stream frees the slot without a traceback."""
    add_user(env.k8s)
    first_chunk = asyncio.Event()

    class SlowStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"chunk-one"
            first_chunk.set()
            await asyncio.Event().wait()  # the upstream stream stays open

    env.upstream.proxy_handler = lambda request: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, stream=SlowStream()
    )
    messages = [{"type": "http.request", "body": b"", "more_body": False}]

    async def receive():
        if messages:
            return messages.pop(0)
        await first_chunk.wait()
        return {"type": "http.disconnect"}

    sent = await asgi_call(
        env,
        raw_scope(
            "GET",
            "/u/alice/api/stream",
            headers=[(b"cookie", session_cookie(env).encode())],
        ),
        receive,
    )
    starts = [message for message in sent if message["type"] == "http.response.start"]
    assert [start["status"] for start in starts] == [200]
    assert env.gateway.state.in_flight["alice"] == 0


@pytest.mark.asyncio
async def test_release_frees_slot_even_when_cancelled(env):
    """A cancelled request must still return its in-flight slot.

    Starlette cancels the streaming task through an anyio cancel scope when the
    client disconnects, and the cancellation can land inside ``_relay``'s
    ``finally``.  Waiting for ``state.lock`` there would strand the slot, which
    keeps the sandbox looking busy forever.
    """
    env.gateway.state.in_flight["alice"] = 1
    await env.gateway.state.lock.acquire()
    try:
        task = asyncio.create_task(env.gateway._release("alice"))
        await asyncio.sleep(0)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    finally:
        env.gateway.state.lock.release()
    assert env.gateway.state.in_flight["alice"] == 0


@pytest.mark.asyncio
async def test_proxy_client_disconnect_survives_cancelled_upstream_close(env):
    """A cancellation that lands inside ``upstream.aclose()`` must not skip the release.

    CancelledError is a BaseException, so ``contextlib.suppress(Exception)``
    around the close would let it escape before ``_release`` ran.  A real
    network close awaits, which is where the cancel scope delivers it.
    """
    add_user(env.k8s)
    first_chunk = asyncio.Event()

    class ClosingStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"chunk-one"
            first_chunk.set()
            await asyncio.Event().wait()

        async def aclose(self):
            await asyncio.sleep(0)  # a checkpoint for the cancel scope

    env.upstream.proxy_handler = lambda request: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, stream=ClosingStream()
    )
    messages = [{"type": "http.request", "body": b"", "more_body": False}]

    async def receive():
        if messages:
            return messages.pop(0)
        await first_chunk.wait()
        return {"type": "http.disconnect"}

    sent = await asgi_call(
        env,
        raw_scope(
            "GET",
            "/u/alice/api/stream",
            headers=[(b"cookie", session_cookie(env).encode())],
        ),
        receive,
    )
    starts = [message for message in sent if message["type"] == "http.response.start"]
    assert [start["status"] for start in starts] == [200]
    assert env.gateway.state.in_flight["alice"] == 0


@pytest.mark.asyncio
async def test_proxy_wakes_suspended_sandbox(env, monkeypatch):
    sandbox_name, _ = add_user(env.k8s, ready=False)
    env.k8s.sandboxes[sandbox_name]["spec"]["operatingMode"] = "Suspended"
    env.upstream.proxy_handler = lambda request: dsh_response(200, b"awake")

    async def ready(user, timeout):
        env.k8s.sandboxes[sandbox_name]["spec"]["operatingMode"] = "Running"
        env.k8s.sandboxes[sandbox_name]["status"] = {
            "conditions": [{"type": "Ready", "status": "True"}],
            "serviceFQDN": FQDN,
        }
        return env.k8s.sandboxes[sandbox_name]

    monkeypatch.setattr(env.gateway, "wait_ready", ready)
    async with asgi_client(env, cookies=session_dict(env)) as client:
        response = await client.get("/u/alice/api/state")
    assert response.status_code == 200
    assert ("dsh-alice-sbx", "Running") in env.k8s.patches


@pytest.mark.asyncio
async def test_proxy_wake_timeout_returns_503(env, monkeypatch):
    sandbox_name, _ = add_user(env.k8s, ready=False)
    env.k8s.sandboxes[sandbox_name]["spec"]["operatingMode"] = "Suspended"

    async def never(user, timeout):
        return None

    monkeypatch.setattr(env.gateway, "wait_ready", never)
    async with asgi_client(env, cookies=session_dict(env)) as client:
        response = await client.get("/u/alice/api/state")
    assert response.status_code == 503
    assert response.headers["retry-after"] == "10"


@pytest.mark.asyncio
async def test_proxy_unknown_user_is_404(env):
    async with asgi_client(env) as client:
        response = await client.get("/u/ghost/api/state")
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_proxy_requires_auth(env):
    add_user(env.k8s)
    async with asgi_client(env) as client:
        response = await client.get("/u/alice/api/state")
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_proxy_cookie_mutation_requires_same_origin(env):
    add_user(env.k8s)
    cookies = session_dict(env)
    async with asgi_client(env, cookies=cookies) as client:
        cross = await client.post(
            "/u/alice/api/mutate", headers={"Origin": "http://evil.test"}, content=b"{}"
        )
        good = await client.post(
            "/u/alice/api/mutate",
            headers={"Origin": "http://gateway.test"},
            content=b"{}",
        )
    assert cross.status_code == 403
    assert good.status_code == 200


def test_stream_timeout_leaves_read_unbounded(env):
    timeout = env.gateway._stream_timeout()
    assert timeout.read is None
    assert timeout.connect == env.settings.http_timeout


@pytest.mark.asyncio
async def test_proxied_requests_use_the_stream_timeout(env, monkeypatch):
    from starlette.requests import Request

    captured = {}
    real_build = env.gateway.http.build_request

    def spy_build(method, url, **kwargs):
        captured.update(kwargs)
        return real_build(method, url, **kwargs)

    monkeypatch.setattr(env.gateway.http, "build_request", spy_build)
    scope = {
        "type": "http",
        "method": "GET",
        "scheme": "http",
        "path": "/u/alice/events",
        "raw_path": b"/u/alice/events",
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"gateway.test")],
        "client": ("127.0.0.1", 4321),
        "server": ("gateway.test", 80),
        "path_params": {"user": "alice", "path": "events"},
    }
    response = await env.gateway._send_upstream(Request(scope), "alice", FQDN, "dsh-auth-a=1", b"")
    await response.aclose()

    assert captured["timeout"].read is None


@pytest.mark.asyncio
async def test_relay_ends_cleanly_when_the_upstream_stream_breaks(env):
    class Broken:
        closed = False
        # A plain (non-SSE) upstream, so the relay takes its passthrough path.
        headers = httpx.Headers()

        async def aiter_raw(self):
            yield b"chunk"
            raise httpx.ReadTimeout("upstream went quiet")

        async def aclose(self):
            self.closed = True

    upstream = Broken()
    chunks = [chunk async for chunk in env.gateway._relay("alice", upstream)]

    assert chunks == [b"chunk"]
    assert upstream.closed is True
    assert env.gateway.state.in_flight["alice"] == 0


# --- WebSocket proxy -------------------------------------------------------


def test_ws_unauthenticated_closes_4401(env):
    with TestClient(env.app) as client:
        with client.websocket_connect("/u/alice/api/remote.mux") as ws:
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_text()
    assert exc.value.code == 4401


def test_ws_kubernetes_api_error_closes_1011(env):
    add_user(env.k8s)
    env.k8s.get_claim_error = ApiException(status=503)
    with TestClient(env.app) as client:
        with client.websocket_connect("/u/alice/api/remote.mux") as ws:
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_text()
    assert exc.value.code == 1011


def test_ws_cookie_cross_origin_closes_4401(env):
    add_user(env.k8s)
    with TestClient(env.app) as client:
        with client.websocket_connect(
            "/u/alice/api/remote.mux",
            headers={
                "cookie": session_cookie(env),
                "origin": "http://evil.test",
            },
        ) as ws:
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_text()
    assert exc.value.code == 4401


def test_ws_bridges_frames_and_injects_cookie(env):
    add_user(env.k8s)
    with TestClient(env.app) as client:
        with client.websocket_connect(
            "/u/alice/api/remote.mux?token=secret&x=1",
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as ws:
            ws.send_text("hello")
            assert ws.receive_text() == "welcome"
            assert ws.receive_text() == "pong"

    url, kwargs = env.ws_connect.calls[0]
    # DSH's Host fence: dial the pod IP (its bind address) and never forward
    # the browser's Host/Origin, which would make the upgrade 403.
    assert url.startswith(f"ws://{POD_IP}:3080/api/remote.mux")
    assert "token=secret" not in url
    assert "x=1" in url
    headers = kwargs["additional_headers"]
    assert "authorization" not in headers
    assert headers["cookie"] == "dsh-auth-a=one"
    assert "host" not in headers
    assert "origin" not in headers
    assert env.ws_connect.instances[0].sent == ["hello"]


def test_ws_cookie_same_origin_bridges_frames(env):
    add_user(env.k8s)
    with TestClient(env.app) as client:
        with client.websocket_connect(
            "/u/alice/api/remote.mux",
            headers={
                "cookie": session_cookie(env),
                "origin": "http://testserver",
            },
        ) as ws:
            ws.send_text("hello")
            assert ws.receive_text() == "welcome"
            assert ws.receive_text() == "pong"

    headers = env.ws_connect.calls[0][1]["additional_headers"]
    assert headers["cookie"] == "dsh-auth-a=one"
    assert "origin" not in headers


def test_ws_handshake_failure_closes_1011(env):
    _, pod_name = add_user(env.k8s)
    env.k8s.logs[pod_name] = "token not ready\n"
    with TestClient(env.app) as client:
        with client.websocket_connect(
            "/u/alice/api/remote.mux",
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as ws:
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_text()
    assert exc.value.code == 1011


@pytest.mark.asyncio
async def test_ws_accept_failure_releases_slot_and_closes_upstream(env):
    """A failed upgrade must not leave the slot held or the upstream lazy."""
    add_user(env.k8s)
    env.ws_connect.accept_error = RuntimeError(
        "Cannot call 'accept' once the WebSocket has been closed."
    )

    class _Recorder:
        def __init__(self):
            self.sent = []

        async def __call__(self, message):
            self.sent.append(message)

    recorder = _Recorder()

    async def receive():
        return {"type": "websocket.disconnect", "code": 1000}

    await env.app(
        {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "scheme": "ws",
            "path": "/u/alice/api/remote.mux",
            "raw_path": b"/u/alice/api/remote.mux",
            "query_string": b"",
            "root_path": "",
            "headers": [(b"host", b"gateway.test"), (b"authorization", f"Bearer {TOKEN}".encode())],
            "client": ("10.0.0.9", 4321),
            "server": ("gateway.test", 80),
            "subprotocols": [],
            "state": {},
        },
        receive,
        recorder,
    )

    assert env.gateway.state.in_flight["alice"] == 0
    # The gateway could not tell the client anything (accept failed), so the
    # upstream must not be left open: it is closed on the way out.
    assert env.ws_connect.instances[0].closed is True


@pytest.mark.asyncio
async def test_sweeper_logs_api_error_and_retries(env, capsys):
    """A transient API read failure is logged and retried, never "idle"."""
    busy_sweepable(env, running=False)
    env.k8s.get_sandbox_errors.append(ApiException(status=503, reason="throttled"))

    await env.gateway.sweep_once()

    # No suspend without a fresh observation, and the maintenance claim is
    # never taken (so the user is not stranded behind a stale flag).
    assert env.k8s.patches == []
    assert env.gateway.state.maintenance.get("alice") in (None, False)
    output = capsys.readouterr().out
    assert "sweeper: could not read the sandbox for alice" in output
    assert "ApiException" in output

    # The next cycle sees the sandbox again and proceeds normally.
    await env.gateway.sweep_once()
    assert env.k8s.patches == [("dsh-alice-sbx", "Suspended")]


def test_ws_upstream_connect_failure_closes_1011(env):
    add_user(env.k8s)
    env.ws_connect.error = RuntimeError("cannot connect")
    with TestClient(env.app) as client:
        with client.websocket_connect(
            "/u/alice/api/remote.mux",
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as ws:
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_text()
    assert exc.value.code == 1011


def test_ws_strips_client_supplied_forwarding_and_sso_headers(env):
    add_user(env.k8s)
    with TestClient(env.app) as client:
        with client.websocket_connect(
            "/u/alice/api/remote.mux",
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "Forwarded": "for=evil.test",
                "X-Forwarded-User": "bob",
                "X-Auth-Request-User": "bob",
            },
        ) as ws:
            ws.send_text("hello")
            assert ws.receive_text() == "welcome"
            assert ws.receive_text() == "pong"
    headers = env.ws_connect.calls[0][1]["additional_headers"]
    assert "forwarded" not in headers
    assert "x-forwarded-user" not in headers
    assert "x-auth-request-user" not in headers
    assert headers["cookie"] == "dsh-auth-a=one"


def test_ws_per_user_in_flight_cap_closes_1011(env):
    configure(env, max_in_flight_per_user=1)
    add_user(env.k8s)
    env.gateway.state.in_flight["alice"] = 1
    with TestClient(env.app) as client:
        with client.websocket_connect(
            "/u/alice/api/remote.mux",
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as ws:
            with pytest.raises(WebSocketDisconnect) as exc:
                ws.receive_text()
    assert exc.value.code == 1011
    assert env.ws_connect.calls == []


def test_ws_passes_the_default_max_message_size(env):
    add_user(env.k8s)
    with TestClient(env.app) as client:
        with client.websocket_connect(
            "/u/alice/api/remote.mux",
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as ws:
            ws.send_text("hello")
            assert ws.receive_text() == "welcome"
            assert ws.receive_text() == "pong"
    assert env.ws_connect.calls[0][1]["max_size"] == 16 * 1024 * 1024


def test_ws_max_message_size_is_configurable(env):
    configure(env, ws_max_message_bytes=2048)
    add_user(env.k8s)
    with TestClient(env.app) as client:
        with client.websocket_connect(
            "/u/alice/api/remote.mux",
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as ws:
            ws.send_text("hello")
            assert ws.receive_text() == "welcome"
            assert ws.receive_text() == "pong"
    assert env.ws_connect.calls[0][1]["max_size"] == 2048


# --- idle sweeper ----------------------------------------------------------


def ready_claim(user="alice"):
    return {
        "metadata": {
            "name": claim_name(user),
            "annotations": {"aaas.example.com/managed-by": "dsh-gateway"},
        },
        "status": {"sandbox": {"name": f"dsh-{user}-sbx"}},
    }


def ready_sandbox(user="alice"):
    return {
        "metadata": {"name": f"dsh-{user}-sbx"},
        "spec": {},
        "status": {"conditions": [{"type": "Ready", "status": "True"}]},
    }


def busy_sweepable(env, user="alice", running=True, idle=True):
    """A gateway-managed, Ready sandbox the activity probe can actually reach.

    ``ready_claim``/``ready_sandbox`` omit the pod, its logs and the Service
    FQDN, so the DSH handshake cannot run and the probe fails closed.  These
    tests need a fully resolvable sandbox: ``running`` controls what DSH
    reports for its sessions.
    """
    k8s = env.k8s
    sandbox_name, _pod = add_user(k8s, user)
    k8s.claims[user]["metadata"]["annotations"]["aaas.example.com/managed-by"] = "dsh-gateway"
    if idle:
        env.gateway.state.last_activity[user] = time.time() - env.settings.idle_timeout - 10
    env.upstream.sessions = [{"sessionId": "s1", "running": running}]
    return sandbox_name


@pytest.mark.asyncio
async def test_sweeper_skips_claim_it_does_not_own(env):
    """A hand-applied claim (e.g. README 30-claim-alice.yaml) must not be swept.

    The gateway shares the namespace with the resource-layer walkthrough; those
    claims are named dsh-<user> too, but carry no ownership annotation.  The
    sweeper used to suspend them 60s after first sighting, deleting the pod that
    README step 3 port-forwards to.
    """
    env.k8s.claims["alice"] = {
        "metadata": {"name": claim_name("alice")},
        "status": {"sandbox": {"name": "dsh-alice-sbx"}},
    }
    env.k8s.sandboxes["dsh-alice-sbx"] = ready_sandbox()

    # The sweeper never starts an idle clock for a claim it does not own...
    await env.gateway.sweep_once()
    assert "alice" not in env.gateway.state.last_activity

    # ...and does not suspend it even when it looks long-idle.
    env.gateway.state.last_activity["alice"] = time.time() - env.settings.idle_timeout - 10
    await env.gateway.sweep_once()
    assert env.k8s.patches == []
    assert env.upstream.session_list_requests == []


@pytest.mark.asyncio
async def test_sweeper_suspends_idle_ready_sandbox(env):
    """Idle browser + DSH reports no running agent => suspend."""
    sandbox_name = busy_sweepable(env, running=False)
    env.gateway.state.handshake[("alice", POD_UID, "10.0.0.7")] = "dsh-auth-a=x"

    await env.gateway.sweep_once()

    assert env.k8s.patches == [(sandbox_name, "Suspended")]
    assert len(env.upstream.session_list_requests) == 1
    assert env.gateway.state.handshake == {}
    assert env.gateway.state.maintenance["alice"] is False


@pytest.mark.asyncio
async def test_sweeper_skips_in_flight_request(env):
    env.k8s.claims["alice"] = ready_claim()
    env.k8s.sandboxes["dsh-alice-sbx"] = ready_sandbox()
    env.gateway.state.last_activity["alice"] = time.time() - 1000
    env.gateway.state.in_flight["alice"] = 1

    await env.gateway.sweep_once()

    assert env.k8s.patches == []


@pytest.mark.asyncio
async def test_sweeper_skips_recently_active_user(env):
    env.k8s.claims["alice"] = ready_claim()
    env.k8s.sandboxes["dsh-alice-sbx"] = ready_sandbox()
    env.gateway.state.last_activity["alice"] = time.time()

    await env.gateway.sweep_once()

    assert env.k8s.patches == []


@pytest.mark.asyncio
async def test_sweeper_skips_sandbox_not_ready(env):
    env.k8s.claims["alice"] = ready_claim()
    env.k8s.sandboxes["dsh-alice-sbx"] = {
        "metadata": {"name": "dsh-alice-sbx"},
        "spec": {},
        "status": {"conditions": []},
    }
    env.gateway.state.last_activity["alice"] = time.time() - 1000

    await env.gateway.sweep_once()

    assert env.k8s.patches == []


@pytest.mark.asyncio
async def test_sweeper_survives_transient_api_error(env):
    busy_sweepable(env, running=False)
    env.k8s.patch_error = ApiException(status=500)

    with pytest.raises(ApiException):
        await env.gateway.sweep_once()

    # The per-user maintenance flag must be released even on failure.
    assert env.gateway.state.maintenance["alice"] is False


@pytest.mark.asyncio
async def test_sweeper_prunes_orphan_and_expired_state(env):
    now = time.time()
    # No claim for "ghost": every per-user entry is orphaned.
    env.gateway.state.last_activity["ghost"] = now
    env.gateway.state.in_flight["ghost"] = 0
    env.gateway.state.maintenance["ghost"] = False
    env.gateway.state.handshake[("ghost", POD_UID, "gateway.test")] = "dsh-auth-a=x"
    _ghost_name, ghost_sid = mint_session(env, "ghost")
    env.gateway.state.auth_rate["1.2.3.4"] = (now - 3600, 5)
    # A user with requests still in flight is preserved even without a claim.
    env.gateway.state.in_flight["busy"] = 2
    # A live claim keeps its user's current session...
    env.k8s.claims["alice"] = ready_claim()
    env.k8s.sandboxes["dsh-alice-sbx"] = ready_sandbox()
    env.gateway.state.last_activity["alice"] = now
    _alice_name, alice_sid = mint_session(env, "alice")
    # ...but an expired session is pruned even for a live user.
    _old_name, expired_sid = mint_session(env, "alice")
    env.gateway.state.sessions[expired_sid] = Session(user="alice", expires_at=now - 1)

    await env.gateway.sweep_once()

    assert "ghost" not in env.gateway.state.last_activity
    assert "ghost" not in env.gateway.state.in_flight
    assert "ghost" not in env.gateway.state.maintenance
    assert ("ghost", POD_UID, "gateway.test") not in env.gateway.state.handshake
    assert ghost_sid not in env.gateway.state.sessions
    assert env.gateway.state.auth_rate == {}
    assert env.gateway.state.in_flight["busy"] == 2
    assert alice_sid in env.gateway.state.sessions
    assert expired_sid not in env.gateway.state.sessions


# --- DSH agent activity probe ----------------------------------------------
#
# Browser idleness alone must never authorize deleting the pod: closing the
# tab releases every in-flight slot (``_release`` runs even on a client
# disconnect) while DSH keeps running the turn.  The sweeper therefore consults
# DSH's own ``agent.status`` projection and only suspends on a definite "idle".


@pytest.mark.asyncio
async def test_sweeper_skips_running_agent_after_browser_closed(env):
    """The reported bug: idle browser + a running agent must not be suspended."""
    busy_sweepable(env, running=True)
    # The browser is gone: nothing is in flight and the idle clock is expired.
    assert env.gateway.state.in_flight.get("alice", 0) == 0

    await env.gateway.sweep_once()

    assert env.k8s.patches == []
    assert len(env.upstream.session_list_requests) == 1
    assert env.gateway.state.maintenance["alice"] is False


@pytest.mark.asyncio
async def test_sweeper_skips_when_any_session_is_running(env):
    """One busy session is enough, even when the others are idle."""
    busy_sweepable(env, running=False)
    env.upstream.sessions = [
        {"sessionId": "s1", "running": False},
        {"sessionId": "s2", "running": True},
    ]

    await env.gateway.sweep_once()

    assert env.k8s.patches == []


@pytest.mark.asyncio
async def test_sweeper_suspends_empty_session_list(env):
    """A sandbox with no sessions at all is provably idle, not unknown."""
    busy_sweepable(env, running=False)
    env.upstream.sessions = []

    await env.gateway.sweep_once()

    assert env.k8s.patches == [("dsh-alice-sbx", "Suspended")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "configure",
    [
        pytest.param(lambda up: setattr(up, "session_list_status", 500), id="http-500"),
        pytest.param(lambda up: setattr(up, "session_list_status", 401), id="http-401"),
        pytest.param(lambda up: setattr(up, "handshake_status", 500), id="handshake-fails"),
        pytest.param(
            lambda up: setattr(up, "session_list_handler", lambda _r: dsh_response(200, b"<html>")),
            id="non-json-body",
        ),
        pytest.param(
            lambda up: setattr(up, "session_list_handler", lambda _r: dsh_response(200, b"{}")),
            id="no-sessions-field",
        ),
        pytest.param(
            # The real DSH answer when the envelope or args are wrong.
            lambda up: setattr(
                up,
                "session_list_handler",
                lambda _r: dsh_response(
                    200,
                    json.dumps(
                        {
                            "type": "server-response",
                            "rpcId": "invalid-request",
                            "result": {
                                "ok": False,
                                "error": {"code": "gateway/bad-request"},
                            },
                        }
                    ).encode(),
                ),
            ),
            id="rpc-error-envelope",
        ),
    ],
)
async def test_sweeper_fails_closed_when_probe_is_unknown(env, configure):
    """Unknown activity must not authorize a suspend: defer to the next sweep."""
    busy_sweepable(env, running=False)
    configure(env.upstream)

    await env.gateway.sweep_once()

    assert env.k8s.patches == []
    # The maintenance claim is always released, so the user is not stranded.
    assert env.gateway.state.maintenance["alice"] is False
    assert env.gateway.state.in_flight.get("alice", 0) == 0


@pytest.mark.asyncio
async def test_sweeper_fails_closed_when_probe_raises(env):
    """An unexpected exception in the probe is also unknown, never "idle"."""
    busy_sweepable(env, running=False)

    def boom(_request):
        raise RuntimeError("mock blew up")

    env.upstream.session_list_handler = boom

    await env.gateway.sweep_once()

    assert env.k8s.patches == []
    assert env.gateway.state.maintenance["alice"] is False


@pytest.mark.asyncio
async def test_sweeper_probe_disabled_restores_browser_only_behavior(env):
    """SESSION_ACTIVITY_PROBE=false is the documented escape hatch."""
    busy_sweepable(env, running=True)
    env.gateway.settings = replace(env.settings, session_activity_probe=False)

    await env.gateway.sweep_once()

    assert env.k8s.patches == [("dsh-alice-sbx", "Suspended")]
    assert env.upstream.session_list_requests == []


@pytest.mark.asyncio
async def test_sweeper_does_not_probe_an_active_or_owned_sandbox(env):
    """The probe is a network call: skip it until the cheap checks pass."""
    # Recently active: no probe.
    busy_sweepable(env, running=True, idle=False)
    await env.gateway.sweep_once()
    assert env.upstream.session_list_requests == []

    # In flight: no probe.
    env.gateway.state.last_activity["alice"] = time.time() - 1000
    env.gateway.state.in_flight["alice"] = 1
    await env.gateway.sweep_once()
    assert env.upstream.session_list_requests == []

    # Not owned by the gateway: no probe.
    env.gateway.state.in_flight["alice"] = 0
    env.k8s.claims["alice"]["metadata"]["annotations"].pop("aaas.example.com/managed-by")
    await env.gateway.sweep_once()
    assert env.upstream.session_list_requests == []


@pytest.mark.asyncio
async def test_probe_reuses_cached_handshake_cookie(env):
    """A steady-state probe must not re-scrape pod logs on every sweep.

    A busy agent is never suspended, so the cached cookie survives across
    sweeps and only the first one pays for the ``pods/log`` scrape.
    """
    busy_sweepable(env, running=True)
    await env.gateway.sweep_once()
    env.gateway.state.last_activity["alice"] = time.time() - 1000
    await env.gateway.sweep_once()

    assert len(env.upstream.handshake_requests) == 1
    assert len(env.upstream.session_list_requests) == 2


@pytest.mark.asyncio
async def test_probe_posts_session_list_with_args_envelope(env):
    """Remote calls travel as POST /api/session/list with an ``args`` object."""
    busy_sweepable(env, running=False)

    await env.gateway.sweep_once()

    (request,) = env.upstream.session_list_requests
    assert request.method == "POST"
    assert json.loads(request.content) == {
        "type": "client-request",
        "rpcId": "dsh-gateway-activity-probe",
        "method": "session/list",
        "payload": {"args": {"_request": {}}},
    }
    # The probe authenticates with the gateway-minted DSH cookie, never a token.
    assert request.headers["cookie"].startswith("dsh-auth-")
    assert "token=" not in str(request.url)


def test_sessions_running_reads_the_running_flag():
    def envelope(items):
        return {
            "type": "server-response",
            "rpcId": "x",
            "result": {"ok": True, "value": {"items": items}},
        }

    assert sessions_running(envelope([{"running": True}])) is True
    assert sessions_running(envelope([{"running": False}])) is False
    assert sessions_running(envelope([])) is False
    assert sessions_running(envelope([{"running": False}, {"running": True}])) is True

    # A failed RPC means the question was not answered: unknown, not idle.
    # (A real DSH rejects a malformed envelope with gateway/bad-request.)
    assert sessions_running({"result": {"ok": False, "error": {"code": "x"}}}) is None
    # Shapes this gateway does not understand are unknown, never "idle".
    assert sessions_running({}) is None
    assert sessions_running({"result": {"ok": True}}) is None
    assert sessions_running({"items": "nope"}) is None
    assert sessions_running("nope") is None
    assert sessions_running([{"running": True}]) is None
    assert sessions_running(None) is None


# --- security regressions (audit fixes) ------------------------------------


def unbound_claim(user="bob"):
    """A claim applied by hand (resource-layer manifest): no gateway marker."""
    return {"metadata": {"name": claim_name(user)}, "status": {}}


def test_settings_trusted_proxy_hops_defaults_to_zero(monkeypatch):
    monkeypatch.delenv("TRUSTED_PROXY_HOPS", raising=False)
    with monkeypatch.context() as patch:
        patch.setenv("COOKIE_SECURE", "true")
        assert Settings.from_env().trusted_proxy_hops == 0


def test_client_identity_ignores_forwarded_for_without_trusted_proxies():
    from gateway import client_identity

    peer = SimpleNamespace(host="203.0.113.9")
    headers = {"X-Forwarded-For": "1.1.1.1"}
    assert client_identity(headers, peer) == "203.0.113.9"
    assert client_identity({"X-Forwarded-For": "2.2.2.2"}, peer, 0) == "203.0.113.9"


def test_client_identity_uses_the_declared_hop_count():
    from gateway import client_identity

    peer = SimpleNamespace(host="203.0.113.9")
    assert client_identity({"X-Forwarded-For": "1.1.1.1, 10.0.0.1"}, peer, 1) == "10.0.0.1"
    assert client_identity({"X-Forwarded-For": "1.1.1.1, 10.0.0.1"}, peer, 2) == "1.1.1.1"
    # A header shorter than the declared hop count is never trusted.
    assert client_identity({"X-Forwarded-For": "1.1.1.1"}, peer, 2) == "203.0.113.9"
    assert client_identity({}, peer, 1) == "203.0.113.9"


@pytest.mark.asyncio
async def test_sso_landing_refuses_a_claim_the_gateway_never_minted(env):
    enable_sso(env)
    env.k8s.claims["alice"] = unbound_claim("alice")
    async with asgi_client(env) as client:
        landing = await client.get("/", headers={"X-Forwarded-User": "alice"})
    assert landing.status_code == 403
    assert env.k8s.created == []
    assert env.k8s.token_patches == []
    assert landing.headers.get("set-cookie") is None


@pytest.mark.asyncio
async def test_sso_proxy_refuses_an_unbound_claim(env):
    enable_sso(env)
    env.k8s.claims["alice"] = unbound_claim("alice")
    async with asgi_client(env) as client:
        # The proxy path alone must not authorize the header against a foreign
        # claim (it bootstraps to the landing page, which refuses the claim).
        response = await client.get("/u/alice/api/state", headers={"X-Forwarded-User": "alice"})
    assert response.status_code == 303
    assert response.headers["location"] == "/"
    assert env.upstream.proxy_requests == []
    assert env.gateway.state.sessions == {}
    assert env.upstream.requests == []


@pytest.mark.asyncio
async def test_sso_header_does_not_authorize_another_users_claim(env):
    enable_sso(env)
    add_user(env.k8s)  # alice's claim, minted for alice
    async with asgi_client(env) as client:
        users = await client.get("/users/alice", headers={"X-Forwarded-User": "bob"})
        landing = await client.get("/", headers={"X-Forwarded-User": "bob"})
    # bob has no claim of his own yet: landing provisions one, /users/alice is
    # never authorized by bob's header.
    assert users.status_code == 401
    assert landing.status_code == 200
    assert [c[0] for c in env.k8s.created] == ["bob"]


@pytest.mark.asyncio
async def test_recreate_requires_same_origin_without_a_cookie(env):
    """The identity header alone must not let a cross-site POST wipe the PVC."""
    enable_sso(env)
    add_user(env.k8s)
    async with asgi_client(env) as client:
        response = await client.post("/recreate", headers={"X-Forwarded-User": "alice"})
    assert response.status_code == 403
    assert env.k8s.deleted == []
    assert env.k8s.created == []


@pytest.mark.asyncio
async def test_rate_limit_cannot_be_escaped_by_rotating_forwarded_for(env):
    configure(env, auth_rate_limit=2, auth_rate_window=60)
    add_user(env.k8s)
    async with asgi_client(env) as client:
        codes = [
            (
                await client.post(
                    "/login",
                    json={"user": "alice", "token": "nope"},
                    headers={"X-Forwarded-For": f"10.9.0.{i}"},
                )
            ).status_code
            for i in range(5)
        ]
    assert codes == [401, 401, 429, 429, 429]


@pytest.mark.asyncio
async def test_proxy_never_forwards_the_forwarded_header(env):
    add_user(env.k8s)
    async with asgi_client(env) as client:
        await client.get(
            "/u/alice/api/state",
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "Forwarded": "for=6.6.6.6;proto=https",
            },
        )
    proxy = env.upstream.proxy_requests[0]
    assert "forwarded" not in proxy.headers
    assert proxy.headers["x-forwarded-for"] == "127.0.0.1"


@pytest.mark.asyncio
async def test_proxy_allowlist_still_injects_the_dsh_auth_cookie(env):
    """The allowlist narrows client headers; gateway-owned ones are never dropped."""
    configure(env, upstream_header_allowlist=frozenset())
    add_user(env.k8s)
    async with asgi_client(env) as client:
        response = await client.get(
            "/u/alice/api/state", headers={"Authorization": f"Bearer {TOKEN}"}
        )
    assert response.status_code == 200
    proxy = env.upstream.proxy_requests[0]
    assert proxy.headers["cookie"] == "dsh-auth-a=one"
    assert proxy.headers["host"] == "gateway.test"


@pytest.mark.asyncio
async def test_handshake_error_never_contains_pod_log_text(env):
    add_user(env.k8s)
    env.k8s.logs = {"dsh-alice-sbx": "boot\ndsh web: http://10.0.0.7:3080/?token=SECRET-LAUNCH\n"}
    env.upstream.handshake_status = 500
    async with asgi_client(env) as client:
        response = await client.get("/u/alice/", headers={"Authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 503
    assert "SECRET-LAUNCH" not in response.text
    assert "token" not in response.text.lower().replace("retry shortly", "")


def test_preflight_checks_every_shipped_sso_network_policy():
    """The preflight must verify all three policies the variant ships."""
    script = (Path(__file__).resolve().parent.parent / "scripts" / "preflight-sso.sh").read_text()
    for policy in ("dsh-gateway-ingress", "oauth2-proxy-ingress", "oauth2-proxy-egress"):
        assert policy in script


def test_sandbox_template_disables_the_service_account_token():
    """A tenant pod must never carry a token that can read pods/log."""
    template = (
        Path(__file__).resolve().parent.parent / "manifests" / "base" / "10-sandboxtemplate.yaml"
    ).read_text()
    assert "automountServiceAccountToken: false" in template


# --- SSO (reverse-proxy identity) ------------------------------------------


def enable_sso(env, header="X-Forwarded-User"):
    """Flip an env into SSO mode: the gateway trusts the named identity header."""
    return configure(env, auth_proxy_header=header)


def test_remote_user_none_when_sso_disabled(env):
    assert env.gateway.remote_user({"X-Forwarded-User": "alice"}) is None


def test_remote_user_returns_valid_and_rejects_invalid(env):
    enable_sso(env)
    g = env.gateway
    assert g.remote_user({"X-Forwarded-User": "alice"}) == "alice"
    assert g.remote_user({"X-Forwarded-User": "  bob "}) == "bob"
    assert g.remote_user({"X-Forwarded-User": "UPPER"}) is None
    assert g.remote_user({"X-Forwarded-User": "bad name"}) is None
    assert g.remote_user({"X-Forwarded-User": ""}) is None
    assert g.remote_user({}) is None


@pytest.mark.asyncio
async def test_k8s_forbidden_on_a_claim_read_is_503_not_500(env):
    """A missing RBAC verb on sandboxclaims used to escape as an unhandled 500."""
    enable_sso(env)
    add_user(env.k8s)
    env.k8s.get_claim_error = ApiException(status=403)
    async with asgi_client(env) as client:
        response = await client.get("/", headers={"X-Forwarded-User": "alice"})
    assert response.status_code == 503
    assert response.headers["retry-after"] == "10"
    assert response.json() == {"error": "cluster API unavailable, retry shortly"}


@pytest.mark.asyncio
async def test_sso_landing_new_user_shows_provisioning(env):
    enable_sso(env)
    async with asgi_client(env) as client:
        response = await client.get("/", headers={"X-Forwarded-User": "alice"})
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]
    assert "Signed in as <strong>alice</strong>" in response.text
    assert "Provisioning" in response.text
    assert "Recreate sandbox" not in response.text
    assert response_session_user(env, response) == "alice"
    assert [c[0] for c in env.k8s.created] == ["alice"]
    assert env.k8s.token_patches == []


@pytest.mark.asyncio
async def test_sso_landing_ready_connects_and_offers_recreate_only(env):
    enable_sso(env)
    add_user(env.k8s)
    async with asgi_client(env, cookies=session_dict(env)) as client:
        response = await client.get("/", headers={"X-Forwarded-User": "alice"})
    assert response.status_code == 200
    assert "Signed in as <strong>alice</strong>" in response.text
    assert "Recreate sandbox" in response.text
    # No signup/token forms for SSO users.
    assert 'action="/users"' not in response.text
    assert 'action="/login"' not in response.text
    # Auto-connects to the workspace.
    assert "url=/u/alice/" in response.text
    assert env.k8s.created == []
    assert env.k8s.token_patches == []


@pytest.mark.asyncio
async def test_sso_landing_never_rotates_the_claim_marker_when_session_missing(env):
    """The token-hash annotation is the claim's identity: visiting must not rotate it.

    A spoofed identity header could otherwise rewrite a claim an operator bound
    to another identity.
    """
    enable_sso(env)
    add_user(env.k8s)
    before = env.k8s.claims["alice"]["metadata"]["annotations"]["aaas.example.com/token-sha256"]
    async with asgi_client(env) as client:
        response = await client.get("/", headers={"X-Forwarded-User": "alice"})
    assert response.status_code == 200
    assert "Recreate sandbox" in response.text
    assert response_session_user(env, response) == "alice"
    assert env.k8s.token_patches == []
    assert env.k8s.created == []
    after = env.k8s.claims["alice"]["metadata"]["annotations"]["aaas.example.com/token-sha256"]
    assert after == before


@pytest.mark.asyncio
async def test_sso_landing_reuses_a_valid_session_for_the_remote_user(env):
    enable_sso(env)
    add_user(env.k8s)
    name, sid = mint_session(env)
    async with asgi_client(env, cookies={name: sid}) as client:
        response = await client.get("/", headers={"X-Forwarded-User": "alice"})
    assert response.status_code == 200
    assert "Recreate sandbox" in response.text
    # Untouched: no cookie is re-issued and no token is rotated.
    assert "set-cookie" not in response.headers
    assert [p[0] for p in env.k8s.token_patches] == []
    assert env.gateway.state.sessions[sid].user == "alice"


@pytest.mark.asyncio
async def test_sso_landing_revokes_a_foreign_session(env):
    enable_sso(env)
    add_user(env.k8s)
    bob_name, bob_sid = mint_session(env, "bob")
    async with asgi_client(env, cookies={bob_name: bob_sid}) as client:
        response = await client.get("/", headers={"X-Forwarded-User": "alice"})
    assert response.status_code == 200
    # A session for another identity is never reused and is revoked server-side.
    assert bob_sid not in env.gateway.state.sessions
    assert response_session_user(env, response) == "alice"


@pytest.mark.asyncio
async def test_recreate_revokes_the_old_session_and_mints_a_new_one(env):
    enable_sso(env)
    add_user(env.k8s)
    name, sid = mint_session(env)
    async with asgi_client(env, cookies={name: sid}) as client:
        response = await client.post(
            "/recreate",
            headers={"X-Forwarded-User": "alice", "Origin": "http://gateway.test"},
        )
    assert response.status_code == 303
    assert sid not in env.gateway.state.sessions
    new_sid = response.headers["set-cookie"].split(";", 1)[0].split("=", 1)[1]
    assert env.gateway.state.sessions[new_sid].user == "alice"


@pytest.mark.asyncio
async def test_recreate_deletes_and_reprovisions(env):
    enable_sso(env)
    add_user(env.k8s)
    async with asgi_client(env) as client:
        response = await client.post(
            "/recreate",
            headers={"X-Forwarded-User": "alice", "Origin": "http://gateway.test"},
        )
    assert response.status_code == 303
    assert response.headers["location"] == "/u/alice/"
    assert env.k8s.deleted == ["alice"]
    assert [c[0] for c in env.k8s.created] == ["alice"]
    assert response_session_user(env, response) == "alice"


@pytest.mark.asyncio
async def test_recreate_requires_sso(env):
    add_user(env.k8s)
    async with asgi_client(env) as client:
        response = await client.post("/recreate", headers={"X-Forwarded-User": "alice"})
    assert response.status_code == 401
    assert env.k8s.deleted == []


@pytest.mark.asyncio
async def test_recreate_rejects_cross_origin(env):
    enable_sso(env)
    add_user(env.k8s)
    async with asgi_client(env, cookies=session_dict(env)) as client:
        response = await client.post(
            "/recreate",
            headers={"X-Forwarded-User": "alice", "Origin": "http://evil.test"},
        )
    assert response.status_code == 403
    assert env.k8s.deleted == []


@pytest.mark.asyncio
async def test_sso_get_user_authorizes_via_header(env):
    enable_sso(env)
    add_user(env.k8s)
    async with asgi_client(env) as client:
        response = await client.get("/users/alice", headers={"X-Forwarded-User": "alice"})
    assert response.status_code == 200
    assert response.json()["user"] == "alice"


@pytest.mark.asyncio
async def test_sso_proxy_redirects_to_bootstrap_without_session(env):
    enable_sso(env)
    add_user(env.k8s)
    async with asgi_client(env) as client:
        response = await client.get("/u/alice/", headers={"X-Forwarded-User": "alice"})
    assert response.status_code == 303
    assert response.headers["location"] == "/"


@pytest.mark.asyncio
async def test_sso_proxy_redirects_to_bootstrap_when_claim_missing(env):
    enable_sso(env)
    async with asgi_client(env) as client:
        response = await client.get("/u/alice/", headers={"X-Forwarded-User": "alice"})
    assert response.status_code == 303
    assert response.headers["location"] == "/"


@pytest.mark.asyncio
async def test_spoofed_header_ignored_when_sso_disabled(env):
    add_user(env.k8s)
    async with asgi_client(env) as client:
        response = await client.get("/u/alice/", headers={"X-Forwarded-User": "alice"})
    assert response.status_code == 401


# --- SSE keepalive ---------------------------------------------------------


class TimedSSE(httpx.AsyncByteStream):
    """An SSE body that pauses between frames, so the relay goes idle."""

    def __init__(self, frames, pause=0.2):
        self.frames = frames
        self.pause = pause

    async def __aiter__(self):
        for index, frame in enumerate(self.frames):
            if index:
                await asyncio.sleep(self.pause)
            yield frame


def env_with(env, **settings_overrides):
    """A second app over the same fakes, for a setting the fixture fixes."""
    settings = replace(env.settings, **settings_overrides)
    app = create_app(
        settings=settings,
        k8s=env.k8s,
        http_client=env.http_client,
        ws_connect=env.ws_connect,
    )
    return SimpleNamespace(
        app=app,
        gateway=app.state.gateway,
        settings=settings,
        k8s=env.k8s,
        upstream=env.upstream,
        ws_connect=env.ws_connect,
        http_client=env.http_client,
    )


@pytest.mark.asyncio
async def test_sse_relay_keeps_an_idle_stream_alive(env):
    """A silent event stream is punctuated, without disturbing its frames."""
    add_user(env.k8s)
    idle = env_with(env, sse_keepalive_interval=0.05)
    idle.upstream.proxy_handler = lambda request: httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        stream=TimedSSE([b"data: one\n\n", b"data: two\n\n"]),
    )
    async with asgi_client(idle, cookies=session_dict(idle)) as client:
        response = await client.get("/u/alice/plugins/events")
    assert response.status_code == 200
    assert response.content.startswith(b"data: one\n\n")
    assert b": keepalive\n\n" in response.content
    assert response.content.endswith(b"data: two\n\n")


@pytest.mark.asyncio
async def test_sse_keepalive_never_touches_a_non_sse_body(env):
    """Only event streams are punctuated; a binary body stays byte-exact."""
    add_user(env.k8s)
    idle = env_with(env, sse_keepalive_interval=0.05)
    idle.upstream.proxy_handler = lambda request: httpx.Response(
        200,
        headers={"content-type": "application/octet-stream"},
        stream=TimedSSE([b"first", b"second"], pause=0.1),
    )
    async with asgi_client(idle, cookies=session_dict(idle)) as client:
        response = await client.get("/u/alice/api/blob")
    assert response.content == b"firstsecond"


@pytest.mark.asyncio
async def test_sse_keepalive_zero_disables_it(env):
    add_user(env.k8s)
    quiet = env_with(env, sse_keepalive_interval=0)
    quiet.upstream.proxy_handler = lambda request: httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        stream=TimedSSE([b"data: one\n\n", b"data: two\n\n"], pause=0.1),
    )
    async with asgi_client(quiet, cookies=session_dict(quiet)) as client:
        response = await client.get("/u/alice/plugins/events")
    assert b"keepalive" not in response.content


@pytest.mark.asyncio
async def test_sse_keepalive_skips_a_content_length_body(env):
    """A declared length must not grow, even on an event-stream content type."""
    add_user(env.k8s)
    idle = env_with(env, sse_keepalive_interval=0.05)
    idle.upstream.proxy_handler = lambda request: httpx.Response(
        200,
        headers={"content-type": "text/event-stream", "content-length": "18"},
        stream=TimedSSE([b"data: one\n\n", b"data: two\n\n"], pause=0.1),
    )
    async with asgi_client(idle, cookies=session_dict(idle)) as client:
        response = await client.get("/u/alice/plugins/events")
    assert b"keepalive" not in response.content


def test_settings_sse_keepalive_interval(monkeypatch):
    monkeypatch.setenv("ALLOW_INSECURE_COOKIES", "1")
    monkeypatch.delenv("SSE_KEEPALIVE_INTERVAL", raising=False)
    assert Settings.from_env().sse_keepalive_interval == 15.0
    monkeypatch.setenv("SSE_KEEPALIVE_INTERVAL", "2.5")
    assert Settings.from_env().sse_keepalive_interval == 2.5


# --- per-user advertised URL ----------------------------------------------


def sandbox_with_user_env(
    user="alice", booted_at="2026-12-01T00:00:00Z", claimed_at="2026-12-02T00:00:00Z"
):
    """A claimed sandbox whose pod template carries the per-user URL contract."""
    sandbox_name, pod_name = f"dsh-{user}-sbx", f"dsh-{user}-sbx"
    return {
        "metadata": {"name": sandbox_name, "annotations": {}},
        "spec": {
            "podTemplate": {
                "spec": {
                    "containers": [
                        {
                            "name": "dsh-web",
                            "env": [
                                {"name": "DSH_PUBLIC_URL", "value": ""},
                                {
                                    "name": "DSH_USER",
                                    "valueFrom": {
                                        "fieldRef": {
                                            "fieldPath": "metadata.labels['sandbox.users.io/dsh-user']"
                                        }
                                    },
                                },
                            ],
                        }
                    ]
                }
            }
        },
        "status": {
            "conditions": [{"type": "Ready", "status": "True"}],
            "serviceFQDN": FQDN,
            "podIPs": [POD_IP],
        },
        "_booted_at": booted_at,
        "_claimed_at": claimed_at,
        "_pod": pod_name,
    }


def claimed(sandbox):
    """The claim that adopted ``sandbox``, with its creation time."""
    return {
        "metadata": {
            "name": claim_name("alice"),
            "annotations": {"aaas.example.com/managed-by": "dsh-gateway"},
            "creationTimestamp": sandbox["_claimed_at"],
        },
        "status": {"sandbox": {"name": sandbox["metadata"]["name"]}},
    }


def install_identity(env, sandbox):
    """Register the sandbox, its claim and its pre-claim pod in the fake API."""
    env.k8s.claims["alice"] = claimed(sandbox)
    env.k8s.sandboxes[sandbox["metadata"]["name"]] = sandbox
    env.k8s.pods[sandbox["_pod"]] = {
        "metadata": {
            "name": sandbox["_pod"],
            "uid": POD_UID,
            "creationTimestamp": sandbox["_booted_at"],
        },
    }
    return sandbox


def test_advertises_user_reads_only_the_matching_container():
    assert advertises_user(sandbox_with_user_env()) is True
    assert advertises_user({"spec": {}}) is False
    other = sandbox_with_user_env()
    other["spec"]["podTemplate"]["spec"]["containers"][0]["name"] = "sidecar"
    assert advertises_user(other) is False
    assert parse_timestamp("2026-12-01T00:00:00Z") < parse_timestamp("2026-12-02T00:00:00Z")
    assert parse_timestamp(None) is None
    assert parse_timestamp("not a timestamp") is None


@pytest.mark.asyncio
async def test_identity_recreates_a_pod_that_booted_before_its_claim(env):
    """The warm-pool adoption race: suspend once so DSH learns its user."""
    sandbox = install_identity(env, sandbox_with_user_env())
    suspended = []

    async def suspend(name, mode):
        suspended.append((name, mode))
        env.k8s.pods.pop(name, None)  # the controller deletes the pod

    env.k8s.patch_operating_mode = suspend

    fresh = await env.gateway._ensure_sandbox_identity("alice", claimed(sandbox), sandbox)

    assert suspended == [(sandbox["metadata"]["name"], "Suspended")]
    assert fresh is not None
    # Memoized: a later request neither re-reads the pod nor suspends again.
    again = await env.gateway._ensure_sandbox_identity("alice", claimed(sandbox), sandbox)
    assert again is not None
    assert suspended == [(sandbox["metadata"]["name"], "Suspended")]


@pytest.mark.asyncio
async def test_identity_skips_a_pod_created_after_its_claim(env):
    """A cold-provisioned or already-recreated pod already knows its user."""
    sandbox = install_identity(env, sandbox_with_user_env(booted_at="2026-12-03T00:00:00Z"))
    env.k8s.patch_operating_mode = AsyncMock()

    await env.gateway._ensure_sandbox_identity("alice", claimed(sandbox), sandbox)

    env.k8s.patch_operating_mode.assert_not_awaited()


@pytest.mark.asyncio
async def test_identity_skips_a_sandbox_without_the_user_contract(env):
    """A sandbox created before DSH_USER exists needs the template rollout, not a roll."""
    sandbox = {
        "metadata": {"name": "dsh-alice-sbx"},
        "spec": {},
        "status": {"conditions": [{"type": "Ready", "status": "True"}], "serviceFQDN": FQDN},
    }
    env.k8s.sandboxes["dsh-alice-sbx"] = sandbox
    claim = {"metadata": {"name": claim_name("alice"), "creationTimestamp": "2026-12-02T00:00:00Z"}}
    env.k8s.patch_operating_mode = AsyncMock()

    assert await env.gateway._ensure_sandbox_identity("alice", claim, sandbox) is sandbox
    env.k8s.patch_operating_mode.assert_not_awaited()


@pytest.mark.asyncio
async def test_identity_never_fails_a_request_when_the_roll_fails(env):
    """A refused suspend keeps the current pod serving instead of erroring."""
    sandbox = install_identity(env, sandbox_with_user_env())
    env.k8s.patch_error = ApiException(status=409, reason="conflict")

    assert await env.gateway._ensure_sandbox_identity("alice", claimed(sandbox), sandbox) is sandbox
    # The failed attempt is memoized too, so a broken roll cannot retry per request.
    assert sandbox["metadata"]["name"] in env.gateway.state.identity
