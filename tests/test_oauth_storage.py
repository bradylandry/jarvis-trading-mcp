"""Durable OAuth client_storage wiring, fallback, production guard, and simulated restart."""
import asyncio
import hashlib
import json
import os
import secrets
import subprocess
import sys
import time
import unittest
from contextlib import asynccontextmanager

from azure.core import MatchConditions
from azure.core.exceptions import (
    ResourceExistsError,
    ResourceModifiedError,
    ResourceNotFoundError,
)
from cryptography.fernet import Fernet
from fastmcp.server.auth.oauth_proxy.models import (
    JTIMapping,
    ProxyDCRClient,
    RefreshTokenMetadata,
    UpstreamTokenSet,
)
from key_value.aio.stores.memory import MemoryStore
from key_value.aio.wrappers.encryption import FernetEncryptionWrapper
from mcp.server.auth.provider import AccessToken, RefreshToken, TokenError

from friend_mcp.oauth_storage import (
    AzureBlobSanitizationStrategy,
    AzureBlobStore,
    OAuthClientStorage,
    RefreshSerializedAzureProvider,
)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SECRET = "fake-client-secret-value-0123"
FERNET_KEY = Fernet.generate_key().decode("ascii")
FERNET_KEY_OLD = Fernet.generate_key().decode("ascii")

SIGNIN = {
    "AUTH_CLIENT_ID": "00000000-0000-0000-0000-000000000001",
    "AUTH_CLIENT_SECRET": SECRET,
    "AUTH_TENANT_ID": "00000000-0000-0000-0000-000000000002",
    "PUBLIC_BASE_URL": "http://127.0.0.1:18080",
}

CODE = (
    "import friend_mcp.server as s\n"
    "s.mcp.run = lambda **k: print('WOULD SERVE')\n"
    "s.main()\n"
)


def start(extra):
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("AUTH_", "JARVIS_", "KEY_VAULT", "ALLOW_", "OAUTH_", "CONTAINER_APP"))
    }
    env.update(
        PYTHONPATH=REPO,
        JARVIS_TRADING_TOKEN="fake",
        JARVIS_TRADING_API="http://127.0.0.1:9",
        HTTPS_PROXY="http://127.0.0.1:9",
        HTTP_PROXY="http://127.0.0.1:9",
        FASTMCP_HOME=os.path.join(REPO, ".test-fastmcp-home"),
        HOST="0.0.0.0",
    )
    env.update(extra)
    return subprocess.run(
        [sys.executable, "-c", CODE], env=env, capture_output=True, text=True, timeout=120
    )


class FakeDownloader:
    def __init__(self, data, etag):
        self._data = data
        self.properties = type("BlobProperties", (), {"etag": etag})()

    async def readall(self):
        return self._data


class FakeBlob:
    def __init__(self, blobs, name, writable=True, etags=None, metadata=None, after_download=None):
        self._blobs = blobs
        self._name = name
        self._writable = writable
        self._etags = etags if etags is not None else {}
        self._metadata = metadata if metadata is not None else {}
        self._after_download = after_download

    def _check_etag(self, etag, match_condition):
        if match_condition == MatchConditions.IfNotModified and etag is not None:
            if self._etags.get(self._name) != etag:
                raise ResourceModifiedError("etag mismatch")

    async def download_blob(self):
        if self._name not in self._blobs:
            raise ResourceNotFoundError("missing blob")
        self._etags.setdefault(self._name, "etag-0")
        downloader = FakeDownloader(self._blobs[self._name], self._etags[self._name])
        if self._after_download is not None:
            self._after_download(self._name)
        return downloader

    async def upload_blob(self, data, overwrite=True, metadata=None, etag=None, match_condition=None):
        if not self._writable:
            err = ResourceNotFoundError("read only")
            err.status_code = 403
            raise err
        self._check_etag(etag, match_condition)
        payload = data if isinstance(data, (bytes, bytearray)) else str(data).encode("utf-8")
        self._blobs[self._name] = bytes(payload)
        self._etags[self._name] = f"etag-{time.time_ns()}"
        # Azure Put Blob replaces metadata when the caller omits it.
        if metadata is None:
            self._metadata.pop(self._name, None)
        else:
            self._metadata[self._name] = dict(metadata)

    async def delete_blob(self, etag=None, match_condition=None):
        if self._name not in self._blobs:
            raise ResourceNotFoundError("missing blob")
        self._check_etag(etag, match_condition)
        del self._blobs[self._name]
        self._etags.pop(self._name, None)
        self._metadata.pop(self._name, None)


class SyncDownloader:
    def __init__(self, data, etag, metadata=None):
        self._data = data
        self.properties = type("BlobProperties", (), {"etag": etag, "metadata": metadata or {}})()

    def readall(self):
        return self._data


class SyncFakeBlob(FakeBlob):
    def __init__(self, blobs, etags, name, writable=True, after_download=None, metadata=None):
        super().__init__(blobs, name, writable=writable, etags=etags, metadata=metadata)
        self._etags = etags
        self._after_download = after_download

    def _check_etag(self, etag, match_condition):
        if match_condition == MatchConditions.IfNotModified and etag is not None:
            if self._etags.get(self._name) != etag:
                raise ResourceModifiedError("etag mismatch")

    def download_blob(self):
        if self._name not in self._blobs:
            raise ResourceNotFoundError("missing blob")
        self._etags.setdefault(self._name, "etag-0")
        downloader = SyncDownloader(
            self._blobs[self._name],
            self._etags[self._name],
            self._metadata.get(self._name),
        )
        if self._after_download is not None:
            self._after_download(self._name)
        return downloader

    def upload_blob(self, data, overwrite=True, etag=None, match_condition=None, metadata=None):
        if not self._writable:
            err = ResourceNotFoundError("read only")
            err.status_code = 403
            raise err
        if self._name not in self._blobs and overwrite and etag is not None:
            raise ResourceNotFoundError("missing blob")
        if not overwrite and self._name in self._blobs:
            raise ResourceExistsError("blob exists")
        self._check_etag(etag, match_condition)
        payload = data if isinstance(data, (bytes, bytearray)) else str(data).encode("utf-8")
        self._blobs[self._name] = bytes(payload)
        self._etags[self._name] = f"etag-{len(self._etags)}-{time.time_ns()}"
        if metadata is None:
            self._metadata.pop(self._name, None)
        else:
            self._metadata[self._name] = dict(metadata)

    def delete_blob(self, etag=None, match_condition=None):
        if self._name not in self._blobs:
            raise ResourceNotFoundError("missing blob")
        self._check_etag(etag, match_condition)
        del self._blobs[self._name]
        self._etags.pop(self._name, None)
        self._metadata.pop(self._name, None)


class FakeBlobName:
    def __init__(self, name, metadata=None):
        self.name = name
        self.metadata = metadata or {}


class FakeContainer:
    """In-memory stand-in for an Azure Blob container."""

    def __init__(self, writable=True):
        self.blobs = {}
        self.etags = {}
        self.metadata = {}
        self.writable = writable
        self.missing = False
        self.after_download = None

    async def get_container_properties(self):
        if self.missing:
            raise ResourceNotFoundError("missing container")
        return {"name": "oauth-state"}

    def get_blob_client(self, name):
        return FakeBlob(
            self.blobs,
            name,
            writable=self.writable,
            etags=self.etags,
            metadata=self.metadata,
            after_download=self.after_download,
        )

    async def list_blobs(self, name_starts_with="", include=None):
        for name in list(self.blobs):
            if name.startswith(name_starts_with):
                yield FakeBlobName(name, self.metadata.get(name))


class SyncFakeContainer(FakeContainer):
    def get_container_properties(self):
        if self.missing:
            raise ResourceNotFoundError("missing container")
        return {"name": "oauth-state"}

    def get_blob_client(self, name):
        return SyncFakeBlob(
            self.blobs,
            self.etags,
            name,
            writable=self.writable,
            after_download=self.after_download,
            metadata=self.metadata,
        )

    def list_blobs(self, name_starts_with="", include=None):
        for name in list(self.blobs):
            if name.startswith(name_starts_with):
                yield FakeBlobName(name, self.metadata.get(name))


class LoopBoundContainer(FakeContainer):
    """Async fake that fails if used from a second event loop."""

    def __init__(self):
        super().__init__()
        self.loop = None

    def _check(self):
        loop = asyncio.get_running_loop()
        if self.loop is None:
            self.loop = loop
        elif self.loop is not loop:
            raise RuntimeError("attached to a different loop")

    async def get_container_properties(self):
        self._check()
        return await super().get_container_properties()

    def get_blob_client(self, name):
        blob = super().get_blob_client(name)
        original_download = blob.download_blob
        original_upload = blob.upload_blob

        async def download_blob():
            self._check()
            return await original_download()

        async def upload_blob(data, overwrite=True):
            self._check()
            return await original_upload(data, overwrite=overwrite)

        blob.download_blob = download_blob
        blob.upload_blob = upload_blob
        return blob


class FakeVerifier:
    async def verify_token(self, token: str):
        return AccessToken(
            token=token,
            client_id=SIGNIN["AUTH_CLIENT_ID"],
            scopes=["api://00000000-0000-0000-0000-000000000001/read"],
            expires_at=int(time.time()) + 3600,
        )


class FakeOAuthClient:
    async def refresh_token(self, url=None, refresh_token=None, scope=None, **kwargs):
        await asyncio.sleep(0.05)
        return {
            "access_token": "entra-access-refreshed",
            "refresh_token": "entra-refresh-refreshed",
            "expires_in": 3600,
            "token_type": "Bearer",
            "scope": "api://00000000-0000-0000-0000-000000000001/read",
        }

    async def aclose(self):
        return None


def provider_with_storage(storage):
    provider = RefreshSerializedAzureProvider(
        client_id=SIGNIN["AUTH_CLIENT_ID"],
        client_secret=SIGNIN["AUTH_CLIENT_SECRET"],
        tenant_id=SIGNIN["AUTH_TENANT_ID"],
        required_scopes=["read"],
        base_url=SIGNIN["PUBLIC_BASE_URL"],
        client_storage=storage,
    )
    provider.set_mcp_path("/mcp")
    provider._token_validator = FakeVerifier()

    @asynccontextmanager
    async def fake_upstream():
        client = FakeOAuthClient()
        try:
            yield client
        finally:
            await client.aclose()

    provider._upstream_oauth_client = fake_upstream
    return provider


async def issue_tokens(provider, client_id="client-1"):
    client = ProxyDCRClient(
        client_id=client_id,
        redirect_uris=["http://127.0.0.1:9999/callback"],
        client_name="restart-test",
    )
    await provider._client_store.put(key=client.client_id, value=client)
    upstream_id = secrets.token_urlsafe(32)
    access_jti = secrets.token_urlsafe(32)
    refresh_jti = secrets.token_urlsafe(32)
    now = time.time()
    await provider._upstream_token_store.put(
        key=upstream_id,
        value=UpstreamTokenSet(
            upstream_token_id=upstream_id,
            access_token="entra-access-token-value",
            refresh_token="entra-refresh-token-value",
            refresh_token_expires_at=now + 3600,
            expires_at=now + 3600,
            token_type="Bearer",
            scope="api://00000000-0000-0000-0000-000000000001/read",
            client_id=client.client_id,
            created_at=now,
            raw_token_data={"token_type": "Bearer"},
        ),
        ttl=3600,
    )
    await provider._jti_mapping_store.put(
        key=access_jti,
        value=JTIMapping(jti=access_jti, upstream_token_id=upstream_id, created_at=now),
        ttl=3600,
    )
    await provider._jti_mapping_store.put(
        key=refresh_jti,
        value=JTIMapping(jti=refresh_jti, upstream_token_id=upstream_id, created_at=now),
        ttl=3600,
    )
    access = provider.jwt_issuer.issue_access_token(
        client_id=client.client_id,
        scopes=["api://00000000-0000-0000-0000-000000000001/read"],
        jti=access_jti,
        expires_in=3600,
    )
    refresh = provider.jwt_issuer.issue_refresh_token(
        client_id=client.client_id,
        scopes=["api://00000000-0000-0000-0000-000000000001/read"],
        jti=refresh_jti,
        expires_in=3600,
    )
    from fastmcp.server.auth.oauth_proxy.models import _hash_token

    await provider._refresh_token_store.put(
        key=_hash_token(refresh),
        value=RefreshTokenMetadata(
            client_id=client.client_id,
            scopes=["api://00000000-0000-0000-0000-000000000001/read"],
            expires_at=int(now) + 3600,
            created_at=now,
        ),
        ttl=3600,
    )
    return client, access, refresh, access_jti, refresh_jti


class OAuthStorageBuildTests(unittest.TestCase):
    def setUp(self):
        self._saved = {
            k: os.environ.get(k)
            for k in list(os.environ)
            if k.startswith(("OAUTH_", "CONTAINER_APP"))
        }
        for k in list(os.environ):
            if k.startswith(("OAUTH_", "CONTAINER_APP")):
                os.environ.pop(k, None)

    def tearDown(self):
        for k in list(os.environ):
            if k.startswith(("OAUTH_", "CONTAINER_APP")):
                os.environ.pop(k, None)
        for k, v in self._saved.items():
            if v is not None:
                os.environ[k] = v

    def test_unconfigured_falls_back_to_default_store(self):
        self.assertIsNone(OAuthClientStorage.build(probe=False))

    def test_configured_returns_encrypted_azure_blob_store(self):
        os.environ["OAUTH_STORAGE_ACCOUNT"] = "stjarvismcpoauth"
        os.environ["OAUTH_STORAGE_ENCRYPTION_KEY"] = FERNET_KEY
        storage = OAuthClientStorage.build(probe=False)
        self.assertIsInstance(storage, FernetEncryptionWrapper)
        self.assertIsInstance(storage.key_value, AzureBlobStore)
        self.assertEqual(storage.key_value._container_name, "oauth-state")

    def test_custom_container_name(self):
        os.environ["OAUTH_STORAGE_ACCOUNT"] = "stjarvismcpoauth"
        os.environ["OAUTH_STORAGE_CONTAINER"] = "jarvis-oauth"
        os.environ["OAUTH_STORAGE_ENCRYPTION_KEY"] = FERNET_KEY
        storage = OAuthClientStorage.build(probe=False)
        self.assertEqual(storage.key_value._container_name, "jarvis-oauth")

    def test_production_flag_refuses_without_durable_storage(self):
        os.environ["OAUTH_REQUIRE_DURABLE_STORAGE"] = "1"
        with self.assertRaises(SystemExit) as cm:
            OAuthClientStorage.build()
        self.assertIn("durable OAuth storage is required", str(cm.exception))

    def test_container_app_name_requires_durable_storage(self):
        os.environ["CONTAINER_APP_NAME"] = "jarvis-trading-mcp"
        with self.assertRaises(SystemExit) as cm:
            OAuthClientStorage.build()
        self.assertIn("durable OAuth storage is required", str(cm.exception))

    def test_unrecognized_boolean_flag_refuses(self):
        os.environ["OAUTH_REQUIRE_DURABLE_STORAGE"] = "maybe"
        with self.assertRaises(SystemExit) as cm:
            OAuthClientStorage.require_durable()
        self.assertIn("OAUTH_REQUIRE_DURABLE_STORAGE", str(cm.exception))

    def test_half_set_account_without_key_refuses(self):
        os.environ["OAUTH_STORAGE_ACCOUNT"] = "stjarvismcpoauth"
        with self.assertRaises(SystemExit) as cm:
            OAuthClientStorage.build(probe=False)
        self.assertIn("OAUTH_STORAGE_ENCRYPTION_KEY", str(cm.exception))

    def test_invalid_fernet_key_refuses_without_echoing_key(self):
        os.environ["OAUTH_STORAGE_ACCOUNT"] = "stjarvismcpoauth"
        os.environ["OAUTH_STORAGE_ENCRYPTION_KEY"] = "not-a-fernet-key"
        with self.assertRaises(SystemExit) as cm:
            OAuthClientStorage.build(probe=False)
        self.assertIn("Fernet", str(cm.exception))
        self.assertNotIn("not-a-fernet-key", str(cm.exception))

    def test_production_probe_failure_does_not_fall_back(self):
        os.environ["OAUTH_STORAGE_ACCOUNT"] = "stjarvismcpoauth"
        os.environ["OAUTH_STORAGE_ENCRYPTION_KEY"] = FERNET_KEY
        os.environ["OAUTH_REQUIRE_DURABLE_STORAGE"] = "1"
        os.environ["HTTPS_PROXY"] = "http://127.0.0.1:9"
        os.environ["HTTP_PROXY"] = "http://127.0.0.1:9"
        with self.assertRaises(SystemExit) as cm:
            OAuthClientStorage.build()
        self.assertIn("probe failed", str(cm.exception))
        self.assertIn("will not fall back", str(cm.exception))

    def test_probe_write_read_delete_and_canary(self):
        container = SyncFakeContainer()
        OAuthClientStorage.probe(
            "stjarvismcpoauth",
            "oauth-state",
            FERNET_KEY,
            container_client=container,
        )
        self.assertIn("_meta/encryption-canary.json", container.blobs)
        self.assertFalse(any(name.startswith("_meta/startup-probe") for name in container.blobs))
        OAuthClientStorage.probe(
            "stjarvismcpoauth",
            "oauth-state",
            FERNET_KEY,
            container_client=container,
        )

    def test_probe_wrong_key_fails(self):
        container = SyncFakeContainer()
        OAuthClientStorage.probe(
            "stjarvismcpoauth", "oauth-state", FERNET_KEY, container_client=container
        )
        with self.assertRaises(SystemExit) as cm:
            OAuthClientStorage.probe(
                "stjarvismcpoauth",
                "oauth-state",
                FERNET_KEY_OLD,
                container_client=container,
            )
        self.assertIn("probe failed", str(cm.exception))

    def test_probe_previous_key_decrypts_canary(self):
        container = SyncFakeContainer()
        OAuthClientStorage.probe(
            "stjarvismcpoauth", "oauth-state", FERNET_KEY_OLD, container_client=container
        )
        OAuthClientStorage.probe(
            "stjarvismcpoauth",
            "oauth-state",
            FERNET_KEY,
            FERNET_KEY_OLD,
            container_client=container,
        )

    def test_probe_read_only_fails(self):
        container = SyncFakeContainer(writable=False)
        with self.assertRaises(SystemExit) as cm:
            OAuthClientStorage.probe(
                "stjarvismcpoauth", "oauth-state", FERNET_KEY, container_client=container
            )
        self.assertIn("probe failed", str(cm.exception))


class SanitizationTests(unittest.IsolatedAsyncioTestCase):
    async def test_reserved_prefix_and_token_urlsafe_keys_round_trip(self):
        store = AzureBlobStore(container_client=FakeContainer())
        keys = ["H_abc", "S_abc", secrets.token_urlsafe(32), secrets.token_urlsafe(32)]
        for key in keys:
            await store.put(key, {"k": key}, collection="mcp-jti-mappings")
            got = await store.get(key, collection="mcp-jti-mappings")
            self.assertEqual(got, {"k": key})
        self.assertTrue(AzureBlobSanitizationStrategy.sanitize("H_abc").startswith("H_"))
        self.assertNotEqual(AzureBlobSanitizationStrategy.sanitize("H_abc"), "H_abc")
        listed = await store.keys(collection="mcp-jti-mappings")
        self.assertEqual(sorted(listed), sorted(keys))
        for key in listed:
            self.assertEqual(await store.get(key, collection="mcp-jti-mappings"), {"k": key})


class OAuthStorageStartupTests(unittest.TestCase):
    def test_signin_without_storage_starts_and_warns(self):
        r = start(SIGNIN)
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out)
        self.assertIn("WOULD SERVE", out)
        self.assertIn("local encrypted disk store", out)
        self.assertNotIn(SECRET, out)

    def test_production_flag_without_storage_refuses(self):
        r = start({**SIGNIN, "OAUTH_REQUIRE_DURABLE_STORAGE": "1"})
        out = r.stdout + r.stderr
        self.assertNotEqual(r.returncode, 0, out)
        self.assertNotIn("WOULD SERVE", out)
        self.assertIn("durable OAuth storage is required", out)

    def test_container_app_name_without_storage_refuses(self):
        r = start({**SIGNIN, "CONTAINER_APP_NAME": "jarvis-trading-mcp"})
        out = r.stdout + r.stderr
        self.assertNotEqual(r.returncode, 0, out)
        self.assertNotIn("WOULD SERVE", out)
        self.assertIn("durable OAuth storage is required", out)

    def test_configured_storage_without_production_flag_starts(self):
        r = start(
            {
                **SIGNIN,
                "OAUTH_STORAGE_ACCOUNT": "stjarvismcpoauth",
                "OAUTH_STORAGE_ENCRYPTION_KEY": FERNET_KEY,
            }
        )
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out)
        self.assertIn("WOULD SERVE", out)
        self.assertNotIn(SECRET, out)
        self.assertNotIn(FERNET_KEY, out)
        self.assertNotIn("local encrypted disk store", out)

    def test_production_unreachable_storage_refuses_without_fallback(self):
        r = start(
            {
                **SIGNIN,
                "OAUTH_STORAGE_ACCOUNT": "stjarvismcpoauth",
                "OAUTH_STORAGE_ENCRYPTION_KEY": FERNET_KEY,
                "OAUTH_REQUIRE_DURABLE_STORAGE": "1",
            }
        )
        out = r.stdout + r.stderr
        self.assertNotEqual(r.returncode, 0, out)
        self.assertNotIn("WOULD SERVE", out)
        self.assertIn("probe failed", out)
        self.assertNotIn("local encrypted disk store", out)
        self.assertNotIn(FERNET_KEY, out)


class SimulatedRestartTests(unittest.IsolatedAsyncioTestCase):
    async def test_provider_b_validates_access_and_refresh_from_provider_a(self):
        backend = MemoryStore()
        first = provider_with_storage(OAuthClientStorage.wrap(backend, FERNET_KEY))
        client, access, refresh, access_jti, refresh_jti = await issue_tokens(first)

        second = provider_with_storage(OAuthClientStorage.wrap(backend, FERNET_KEY))
        loaded = await second.load_access_token(access)
        self.assertIsNotNone(loaded)
        mapping = await second._jti_mapping_store.get(key=access_jti)
        self.assertIsNotNone(mapping)
        refresh_meta = await second.load_refresh_token(client, refresh)
        self.assertIsNotNone(refresh_meta)
        self.assertEqual(refresh_meta.client_id, client.client_id)

        refreshed = await second.exchange_refresh_token(
            client,
            RefreshToken(
                token=refresh,
                client_id=client.client_id,
                scopes=refresh_meta.scopes,
                expires_at=refresh_meta.expires_at,
            ),
            refresh_meta.scopes,
        )
        self.assertTrue(refreshed.access_token)
        self.assertTrue(refreshed.refresh_token)
        self.assertNotEqual(refreshed.refresh_token, refresh)
        self.assertIsNone(await second._jti_mapping_store.get(key=refresh_jti))
        self.assertIsNotNone(await second.load_access_token(refreshed.access_token))

    async def test_expired_mapping_is_not_valid_after_restart(self):
        backend = MemoryStore()
        first = provider_with_storage(OAuthClientStorage.wrap(backend, FERNET_KEY))
        client, access, refresh, access_jti, _refresh_jti = await issue_tokens(first)
        await first._jti_mapping_store.put(
            key=access_jti,
            value=JTIMapping(
                jti=access_jti,
                upstream_token_id="gone",
                created_at=time.time(),
            ),
            ttl=0.01,
        )
        await asyncio.sleep(0.05)
        second = provider_with_storage(OAuthClientStorage.wrap(backend, FERNET_KEY))
        self.assertIsNone(await second.load_access_token(access))

    async def test_previous_key_still_decrypts_after_rotation(self):
        backend = MemoryStore()
        first = provider_with_storage(OAuthClientStorage.wrap(backend, FERNET_KEY_OLD))
        _client, access, _refresh, _ajti, _rjti = await issue_tokens(first)
        second = provider_with_storage(
            OAuthClientStorage.wrap(backend, FERNET_KEY, FERNET_KEY_OLD)
        )
        loaded = await second.load_access_token(access)
        self.assertIsNotNone(loaded)

    async def test_wrong_key_does_not_raise_on_read(self):
        backend = MemoryStore()
        first = provider_with_storage(OAuthClientStorage.wrap(backend, FERNET_KEY_OLD))
        _client, access, _refresh, _ajti, _rjti = await issue_tokens(first)
        second = provider_with_storage(OAuthClientStorage.wrap(backend, FERNET_KEY))
        self.assertIsNone(await second.load_access_token(access))

    async def test_blob_stand_in_survives_new_store_instance(self):
        container = FakeContainer()
        first = provider_with_storage(
            OAuthClientStorage.wrap(AzureBlobStore(container_client=container), FERNET_KEY)
        )
        client, access, refresh, _ajti, _rjti = await issue_tokens(first, client_id="client-blob")
        second = provider_with_storage(
            OAuthClientStorage.wrap(AzureBlobStore(container_client=container), FERNET_KEY)
        )
        self.assertIsNotNone(await second.load_access_token(access))
        self.assertIsNotNone(await second.load_refresh_token(client, refresh))
        joined = b"".join(container.blobs.values())
        self.assertNotIn(b"entra-access-token-value", joined)

    async def test_concurrent_refresh_only_one_succeeds(self):
        backend = MemoryStore()
        provider = provider_with_storage(OAuthClientStorage.wrap(backend, FERNET_KEY))
        client, _access, refresh, _ajti, _rjti = await issue_tokens(provider)
        meta = await provider.load_refresh_token(client, refresh)
        token = RefreshToken(
            token=refresh,
            client_id=client.client_id,
            scopes=meta.scopes,
            expires_at=meta.expires_at,
        )

        async def once():
            try:
                return await provider.exchange_refresh_token(client, token, meta.scopes)
            except TokenError:
                return None

        results = await asyncio.gather(once(), once())
        successes = [r for r in results if r is not None]
        self.assertEqual(len(successes), 1)

    async def test_cleanup_removes_expired_codes_not_clients(self):
        container = FakeContainer()
        store = AzureBlobStore(container_client=container)
        await store.put("client-keep", {"client_id": "client-keep"}, collection="mcp-oauth-proxy-clients")
        await store.put(
            "code-expired",
            {"code": "code-expired"},
            collection="mcp-authorization-codes",
            ttl=0.01,
        )
        await store.put(
            "txn-live",
            {"txn_id": "txn-live"},
            collection="mcp-oauth-transactions",
            ttl=3600,
        )
        await store.put(
            "jti-expired",
            {"jti": "jti-expired"},
            collection="mcp-jti-mappings",
            ttl=0.01,
        )
        await asyncio.sleep(0.05)
        sync = SyncFakeContainer()
        sync.blobs = dict(container.blobs)
        removed = OAuthClientStorage.cleanup_expired(container_client=sync)
        self.assertGreaterEqual(removed, 2)
        self.assertTrue(any("mcp-oauth-proxy-clients" in name for name in sync.blobs))
        self.assertFalse(any("code-expired" in name or name.endswith("code-expired.json") for name in sync.blobs))
        self.assertTrue(any("txn-live" in name for name in sync.blobs))

    async def test_reencrypt_rewrites_entries_under_the_new_key(self):
        container = FakeContainer()
        store = AzureBlobStore(container_client=container)
        wrapped_old = OAuthClientStorage.wrap(store, FERNET_KEY_OLD)
        await wrapped_old.put("client-1", {"client_name": "rotate-me"}, collection="mcp-oauth-proxy-clients")
        sync = SyncFakeContainer()
        sync.blobs = dict(container.blobs)
        sync.metadata = dict(container.metadata)
        rewritten = OAuthClientStorage.reencrypt(
            FERNET_KEY, FERNET_KEY_OLD, container_client=sync
        )
        self.assertGreaterEqual(rewritten, 1)
        container.blobs = dict(sync.blobs)
        container.metadata = dict(sync.metadata)
        fresh = AzureBlobStore(container_client=container)
        loaded = await OAuthClientStorage.wrap(fresh, FERNET_KEY).get(
            "client-1", collection="mcp-oauth-proxy-clients"
        )
        self.assertEqual(loaded["client_name"], "rotate-me")
        self.assertEqual(await fresh.keys(collection="mcp-oauth-proxy-clients"), ["client-1"])

    def test_async_store_rejects_a_second_event_loop(self):
        container = LoopBoundContainer()
        store = AzureBlobStore(container_client=container)

        async def touch():
            await store.get("missing", collection="mcp-jti-mappings")

        asyncio.run(touch())
        with self.assertRaises(RuntimeError) as cm:
            asyncio.run(touch())
        self.assertIn("different loop", str(cm.exception))
        # Startup cleanup uses the sync client and does not bind the async store.
        OAuthClientStorage.cleanup_expired(container_client=SyncFakeContainer())

    def test_build_probe_does_not_bind_the_async_store(self):
        sync = SyncFakeContainer()
        loop_store = AzureBlobStore(container_client=LoopBoundContainer())
        saved = {
            k: os.environ.get(k)
            for k in list(os.environ)
            if k.startswith(("OAUTH_", "CONTAINER_APP"))
        }
        original = OAuthClientStorage.azure_blob_store
        try:
            for k in list(os.environ):
                if k.startswith(("OAUTH_", "CONTAINER_APP")):
                    os.environ.pop(k, None)
            os.environ["OAUTH_STORAGE_ACCOUNT"] = "stjarvismcpoauth"
            os.environ["OAUTH_STORAGE_ENCRYPTION_KEY"] = FERNET_KEY
            OAuthClientStorage.azure_blob_store = staticmethod(
                lambda account, container: loop_store
            )
            storage = OAuthClientStorage.build(probe=True, container_client=sync)
        finally:
            OAuthClientStorage.azure_blob_store = original
            for k in list(os.environ):
                if k.startswith(("OAUTH_", "CONTAINER_APP")):
                    os.environ.pop(k, None)
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v

        async def touch():
            await storage.get("missing", collection="mcp-jti-mappings")

        asyncio.run(touch())
        with self.assertRaises(RuntimeError) as cm:
            asyncio.run(touch())
        self.assertIn("different loop", str(cm.exception))

    async def test_reencrypt_skips_blob_encrypted_under_a_third_key(self):
        third = Fernet.generate_key().decode("ascii")
        container = FakeContainer()
        store = AzureBlobStore(container_client=container)
        await OAuthClientStorage.wrap(store, FERNET_KEY_OLD).put(
            "client-1", {"client_name": "rotate-me"}, collection="mcp-oauth-proxy-clients"
        )
        await OAuthClientStorage.wrap(store, third).put(
            "client-lost",
            {"client_name": "third-key-secret-value"},
            collection="mcp-oauth-proxy-clients",
        )
        sync = SyncFakeContainer()
        sync.blobs = dict(container.blobs)
        with self.assertLogs("friend_mcp.oauth_storage", level="WARNING") as logs:
            rewritten = OAuthClientStorage.reencrypt(
                FERNET_KEY, FERNET_KEY_OLD, container_client=sync
            )
        self.assertGreaterEqual(rewritten, 1)
        joined = "\n".join(logs.output)
        self.assertIn("skipped 1", joined)
        self.assertNotIn("third-key-secret-value", joined)
        self.assertNotIn("client-lost", joined)
        container.blobs = dict(sync.blobs)
        loaded = await OAuthClientStorage.wrap(
            AzureBlobStore(container_client=container), FERNET_KEY
        ).get("client-1", collection="mcp-oauth-proxy-clients")
        self.assertEqual(loaded["client_name"], "rotate-me")
        lost = await OAuthClientStorage.wrap(
            AzureBlobStore(container_client=container), FERNET_KEY, FERNET_KEY_OLD
        ).get("client-lost", collection="mcp-oauth-proxy-clients")
        self.assertIsNone(lost)

    def test_probe_does_not_rewrite_canary_and_reencrypt_rewrites_it_last(self):
        container = SyncFakeContainer()
        OAuthClientStorage.probe(
            "stjarvismcpoauth", "oauth-state", FERNET_KEY_OLD, container_client=container
        )
        before = container.blobs["_meta/encryption-canary.json"]
        OAuthClientStorage.probe(
            "stjarvismcpoauth",
            "oauth-state",
            FERNET_KEY,
            FERNET_KEY_OLD,
            container_client=container,
        )
        self.assertEqual(container.blobs["_meta/encryption-canary.json"], before)
        OAuthClientStorage._decrypt_canary(
            OAuthClientStorage.fernet_bundle(FERNET_KEY_OLD), before
        )
        OAuthClientStorage.reencrypt(FERNET_KEY, FERNET_KEY_OLD, container_client=container)
        after = container.blobs["_meta/encryption-canary.json"]
        self.assertNotEqual(after, before)
        OAuthClientStorage._decrypt_canary(OAuthClientStorage.fernet_bundle(FERNET_KEY), after)
        with self.assertRaises(Exception):
            OAuthClientStorage._decrypt_canary(
                OAuthClientStorage.fernet_bundle(FERNET_KEY_OLD), after
            )

    def test_reencrypt_skips_blob_deleted_between_list_and_download(self):
        container = SyncFakeContainer()
        store_name = "mcp-oauth-proxy-clients/client-1.json"
        container.blobs[store_name] = b'{"value":{}}'
        original_list = container.list_blobs

        def list_then_delete(name_starts_with=""):
            names = list(original_list(name_starts_with))
            container.blobs.pop(store_name, None)
            return names

        container.list_blobs = list_then_delete
        rewritten = OAuthClientStorage.reencrypt(
            FERNET_KEY, FERNET_KEY_OLD, container_client=container
        )
        self.assertEqual(rewritten, 0)
        self.assertNotIn(store_name, container.blobs)

    def test_reencrypt_skips_blob_changed_after_download(self):
        container = FakeContainer()
        store = AzureBlobStore(container_client=container)

        async def seed():
            await OAuthClientStorage.wrap(store, FERNET_KEY_OLD).put(
                "client-1", {"client_name": "original"}, collection="mcp-oauth-proxy-clients"
            )

        asyncio.run(seed())
        sync = SyncFakeContainer()
        sync.blobs = dict(container.blobs)
        target = next(name for name in sync.blobs if name.endswith("client-1.json") or "client-1" in name)
        original = sync.blobs[target]

        def bump(name):
            if name == target:
                sync.etags[name] = f"etag-changed-{time.time_ns()}"

        sync.after_download = bump
        OAuthClientStorage.probe(
            "stjarvismcpoauth", "oauth-state", FERNET_KEY_OLD, container_client=sync
        )
        canary_before = sync.blobs["_meta/encryption-canary.json"]
        with self.assertLogs("friend_mcp.oauth_storage", level="WARNING") as logs:
            OAuthClientStorage.reencrypt(FERNET_KEY, FERNET_KEY_OLD, container_client=sync)
        self.assertEqual(sync.blobs[target], original)
        self.assertEqual(sync.blobs["_meta/encryption-canary.json"], canary_before)
        joined = "\n".join(logs.output)
        self.assertIn("left 1 blobs unchanged", joined)
        self.assertNotIn(target, joined)

    def test_reencrypt_retries_a_412_then_succeeds(self):
        container = FakeContainer()
        store = AzureBlobStore(container_client=container)

        async def seed():
            await OAuthClientStorage.wrap(store, FERNET_KEY_OLD).put(
                "client-1", {"client_name": "original"}, collection="mcp-oauth-proxy-clients"
            )

        asyncio.run(seed())
        sync = SyncFakeContainer()
        sync.blobs = dict(container.blobs)
        target = next(name for name in sync.blobs if "client-1" in name)
        bumps = {"n": 0}

        def bump_once(name):
            if name == target and bumps["n"] == 0:
                bumps["n"] += 1
                sync.etags[name] = "etag-changed"

        sync.after_download = bump_once
        rewritten = OAuthClientStorage.reencrypt(
            FERNET_KEY, FERNET_KEY_OLD, container_client=sync
        )
        self.assertGreaterEqual(rewritten, 1)
        container.blobs = dict(sync.blobs)
        loaded = asyncio.run(
            OAuthClientStorage.wrap(
                AzureBlobStore(container_client=container), FERNET_KEY
            ).get("client-1", collection="mcp-oauth-proxy-clients")
        )
        self.assertEqual(loaded["client_name"], "original")

    def test_reencrypt_skips_non_string_encrypted_data(self):
        container = FakeContainer()
        store = AzureBlobStore(container_client=container)

        async def seed():
            await OAuthClientStorage.wrap(store, FERNET_KEY_OLD).put(
                "client-1", {"client_name": "rotate-me"}, collection="mcp-oauth-proxy-clients"
            )

        asyncio.run(seed())
        sync = SyncFakeContainer()
        sync.blobs = dict(container.blobs)
        sync.blobs["mcp-oauth-proxy-clients/bad.json"] = json.dumps(
            {"value": {"__encrypted_data__": 123, "__encryption_version__": 1}}
        ).encode("utf-8")
        with self.assertLogs("friend_mcp.oauth_storage", level="WARNING") as logs:
            rewritten = OAuthClientStorage.reencrypt(
                FERNET_KEY, FERNET_KEY_OLD, container_client=sync
            )
        self.assertGreaterEqual(rewritten, 1)
        self.assertIn("skipped 1", "\n".join(logs.output))
        self.assertIn("mcp-oauth-proxy-clients/bad.json", sync.blobs)

    async def test_expired_get_delete_is_conditional_on_etag(self):
        container = FakeContainer()
        store = AzureBlobStore(container_client=container)
        await store.put(
            "code-1",
            {"code": "code-1"},
            collection="mcp-authorization-codes",
            ttl=0.01,
        )
        await asyncio.sleep(0.05)
        name = next(iter(container.blobs))

        def bump(blob_name):
            if blob_name == name:
                container.etags[blob_name] = "etag-changed"

        container.after_download = bump
        self.assertIsNone(await store.get("code-1", collection="mcp-authorization-codes"))
        self.assertIn(name, container.blobs)

    def test_canary_412_retries_then_warns_if_still_on_previous_key(self):
        container = SyncFakeContainer()
        OAuthClientStorage.probe(
            "stjarvismcpoauth", "oauth-state", FERNET_KEY_OLD, container_client=container
        )
        canary_name = "_meta/encryption-canary.json"
        before = container.blobs[canary_name]

        def bump(name):
            if name == canary_name:
                container.etags[name] = f"etag-changed-{time.time_ns()}"

        container.after_download = bump
        with self.assertLogs("friend_mcp.oauth_storage", level="WARNING") as logs:
            OAuthClientStorage.reencrypt(FERNET_KEY, FERNET_KEY_OLD, container_client=container)
        self.assertEqual(container.blobs[canary_name], before)
        self.assertIn("canary stays on the previous key", "\n".join(logs.output))

    def test_concurrent_canary_write_succeeds_after_reverify(self):
        container = SyncFakeContainer()
        OAuthClientStorage.probe(
            "stjarvismcpoauth", "oauth-state", FERNET_KEY_OLD, container_client=container
        )
        canary_name = "_meta/encryption-canary.json"
        writer = OAuthClientStorage.fernet_bundle(FERNET_KEY)

        def rewrite_canary(name):
            if name == canary_name:
                container.blobs[name] = OAuthClientStorage._encrypt_canary(writer)
                container.etags[name] = "etag-concurrent"

        container.after_download = rewrite_canary
        OAuthClientStorage.reencrypt(FERNET_KEY, FERNET_KEY_OLD, container_client=container)
        OAuthClientStorage._decrypt_canary(
            OAuthClientStorage.fernet_bundle(FERNET_KEY),
            container.blobs[canary_name],
        )

    def test_cleanup_skips_missing_and_corrupt_blobs(self):
        container = SyncFakeContainer()
        container.blobs["mcp-authorization-codes/corrupt.json"] = b"not-json"
        container.blobs["mcp-authorization-codes/gone.json"] = json.dumps(
            {"value": {}, "expires_at": 0}
        ).encode("utf-8")
        original_list = container.list_blobs

        def list_then_delete(name_starts_with=""):
            names = list(original_list(name_starts_with))
            container.blobs.pop("mcp-authorization-codes/gone.json", None)
            return names

        container.list_blobs = list_then_delete
        removed = OAuthClientStorage.cleanup_expired(container_client=container)
        self.assertEqual(removed, 0)
        self.assertIn("mcp-authorization-codes/corrupt.json", container.blobs)

    async def test_held_refresh_lock_is_not_evicted(self):
        provider = provider_with_storage(MemoryStore())
        held = await provider._lock_for_refresh("held-token")
        await held.acquire()
        try:
            for i in range(300):
                await provider._lock_for_refresh(f"other-{i}")
            held_hash = hashlib.sha256(b"held-token").hexdigest()
            self.assertIn(held_hash, provider._refresh_exchange_locks)
            self.assertIs(provider._refresh_exchange_locks[held_hash], held)
        finally:
            held.release()


if __name__ == "__main__":
    unittest.main()
