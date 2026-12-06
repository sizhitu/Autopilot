"""Regression tests for safe reuse of Supabase's HTTPX connection pool."""

import sys
from pathlib import Path
from types import ModuleType


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "trading_tool"))

import supabase_client  # noqa: E402


def test_shared_httpx_client_is_lazy_and_singleton(monkeypatch):
    created = []
    shared = object()

    monkeypatch.setattr(supabase_client, "_SHARED_HTTPX_CLIENT", None)
    monkeypatch.setattr(
        supabase_client,
        "_new_httpx_client",
        lambda: created.append(shared) or shared,
    )

    assert supabase_client._SHARED_HTTPX_CLIENT is None
    first = supabase_client._get_shared_httpx_client()
    second = supabase_client._get_shared_httpx_client()

    assert first is shared
    assert second is shared
    assert len(created) == 1


def test_user_clients_keep_jwt_state_separate_while_sharing_httpx(monkeypatch):
    shared_httpx = object()
    received_options = []

    class FakeClientOptions:
        def __init__(self, httpx_client=None):
            self.httpx_client = httpx_client

    fake_supabase = ModuleType("supabase")
    fake_supabase.ClientOptions = FakeClientOptions
    monkeypatch.setitem(sys.modules, "supabase", fake_supabase)

    class FakePostgrest:
        def __init__(self):
            self.authorization = None

        def auth(self, token):
            self.authorization = token

    class FakeClient:
        def __init__(self):
            self.postgrest = FakePostgrest()

    def fake_create_client(url, key, options=None):
        assert url == "https://example.supabase.co"
        assert key == "public-anon-key"
        received_options.append(options)
        return FakeClient()

    monkeypatch.setattr(supabase_client, "create_client", fake_create_client)
    monkeypatch.setattr(supabase_client, "SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setattr(supabase_client, "SUPABASE_ANON_KEY", "public-anon-key")
    monkeypatch.setattr(supabase_client, "SUPABASE_SERVICE_ROLE_KEY", "")
    monkeypatch.setattr(supabase_client, "_SHARED_HTTPX_CLIENT", shared_httpx)

    first = supabase_client.get_user_client("user-token-one")
    second = supabase_client.get_user_client("user-token-two")

    assert first is not second
    assert first.postgrest.authorization == "user-token-one"
    assert second.postgrest.authorization == "user-token-two"
    assert len(received_options) == 2
    assert all(option.httpx_client is shared_httpx for option in received_options)


def test_older_supabase_sdk_falls_back_without_custom_httpx(monkeypatch):
    received_options = []

    class LegacyClientOptions:
        def __init__(self, **kwargs):
            if kwargs:
                raise TypeError("custom httpx client is unsupported")

    fake_supabase = ModuleType("supabase")
    fake_supabase.ClientOptions = LegacyClientOptions
    monkeypatch.setitem(sys.modules, "supabase", fake_supabase)

    class FakeClient:
        pass

    def fake_create_client(url, key, options=None):
        received_options.append(options)
        return FakeClient()

    monkeypatch.setattr(supabase_client, "create_client", fake_create_client)
    monkeypatch.setattr(supabase_client, "_SHARED_HTTPX_CLIENT", object())

    client = supabase_client._create_supabase("https://example.supabase.co", "public-anon-key")

    assert isinstance(client, FakeClient)
    assert len(received_options) == 1
    assert isinstance(received_options[0], LegacyClientOptions)


def test_real_supabase_sdk_keeps_request_jwts_isolated_with_shared_httpx():
    import httpx
    from supabase import ClientOptions, create_client

    observed_authorization = []

    def capture_request(request):
        observed_authorization.append(request.headers.get("Authorization"))
        return httpx.Response(200, json=[])

    shared_httpx = httpx.Client(transport=httpx.MockTransport(capture_request))
    try:
        options = ClientOptions(httpx_client=shared_httpx)
        first = create_client("https://example.supabase.co", "public-anon-key", options=options)
        second = create_client("https://example.supabase.co", "public-anon-key", options=options)

        first.postgrest.auth("user-token-one")
        second.postgrest.auth("user-token-two")
        first.table("analysis_history").select("id").execute()
        second.table("analysis_history").select("id").execute()

        assert observed_authorization == [
            "Bearer user-token-one",
            "Bearer user-token-two",
        ]
    finally:
        shared_httpx.close()
