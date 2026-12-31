"""Durable OAuth client_storage wiring, fallback, production guard, and simulated restart."""
import os
import subprocess
import sys
import unittest

from azure.core.exceptions import ResourceExistsError, ResourceNotFoundError
from cryptography.fernet import Fernet
from fastmcp.server.auth.oauth_proxy.models import ProxyDCRClient, UpstreamTokenSet
from fastmcp.server.auth.providers.azure import AzureProvider
from key_value.aio.stores.memory import MemoryStore
from key_value.aio.wrappers.encryption import FernetEncryptionWrapper

from friend_mcp.oauth_storage import AzureBlobStore, OAuthClientStorage

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SECRET = "fake-client-secret-value-0123"
FERNET_KEY = Fernet.generate_key().decode("ascii")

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
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("AUTH_", "JARVIS_", "KEY_VAULT", "ALLOW_", "OAUTH_"))}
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
    return subprocess.run([sys.executable, "-c", CODE], env=env, capture_output=True,
                          text=True, timeout=120)


def provider_with_storage(storage):
    return AzureProvider(
        client_id=SIGNIN["AUTH_CLIENT_ID"],
        client_secret=SIGNIN["AUTH_CLIENT_SECRET"],
        tenant_id=SIGNIN["AUTH_TENANT_ID"],
        required_scopes=["read"],
        base_url=SIGNIN["PUBLIC_BASE_URL"],
        client_storage=storage,
    )


class FakeDownloader:
    def __init__(self, data):
        self._data = data

    async def readall(self):
        return self._data


class FakeBlob:
    def __init__(self, blobs, name):
        self._blobs = blobs
        self._name = name

    async def download_blob(self):
        if self._name not in self._blobs:
            raise ResourceNotFoundError("missing blob")
        return FakeDownloader(self._blobs[self._name])

    async def upload_blob(self, data, overwrite=True):
        payload = data if isinstance(data, (bytes, bytearray)) else str(data).encode("utf-8")
        self._blobs[self._name] = bytes(payload)

    async def delete_blob(self):
        if self._name not in self._blobs:
            raise ResourceNotFoundError("missing blob")
        del self._blobs[self._name]


class FakeContainer:
    """In-memory stand-in for an Azure Blob container."""

    def __init__(self):
        self.blobs = {}
        self.created = False
        self.fail_properties = False

    async def create_container(self):
        if self.created:
            raise ResourceExistsError("exists")
        self.created = True

    async def get_container_properties(self):
        if self.fail_properties or not self.created:
            raise ResourceNotFoundError("missing container")
        return {"name": "oauth-state"}

    def get_blob_client(self, name):
        return FakeBlob(self.blobs, name)


class OAuthStorageBuildTests(unittest.TestCase):
    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in list(os.environ) if k.startswith("OAUTH_")}
        for k in list(os.environ):
            if k.startswith("OAUTH_"):
                os.environ.pop(k, None)

    def tearDown(self):
        for k in list(os.environ):
            if k.startswith("OAUTH_"):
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
        self.assertIn("OAUTH_REQUIRE_DURABLE_STORAGE", str(cm.exception))
        self.assertIn("OAUTH_STORAGE_ACCOUNT", str(cm.exception))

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
        self.assertIn("unreachable", str(cm.exception))
        self.assertIn("will not fall back", str(cm.exception))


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
        self.assertIn("OAUTH_REQUIRE_DURABLE_STORAGE", out)

    def test_configured_storage_without_production_flag_starts(self):
        r = start({
            **SIGNIN,
            "OAUTH_STORAGE_ACCOUNT": "stjarvismcpoauth",
            "OAUTH_STORAGE_ENCRYPTION_KEY": FERNET_KEY,
        })
        out = r.stdout + r.stderr
        self.assertEqual(r.returncode, 0, out)
        self.assertIn("WOULD SERVE", out)
        self.assertNotIn(SECRET, out)
        self.assertNotIn(FERNET_KEY, out)
        self.assertNotIn("local encrypted disk store", out)

    def test_production_unreachable_storage_refuses_without_fallback(self):
        r = start({
            **SIGNIN,
            "OAUTH_STORAGE_ACCOUNT": "stjarvismcpoauth",
            "OAUTH_STORAGE_ENCRYPTION_KEY": FERNET_KEY,
            "OAUTH_REQUIRE_DURABLE_STORAGE": "1",
        })
        out = r.stdout + r.stderr
        self.assertNotEqual(r.returncode, 0, out)
        self.assertNotIn("WOULD SERVE", out)
        self.assertIn("unreachable", out)
        self.assertNotIn("local encrypted disk store", out)
        self.assertNotIn(FERNET_KEY, out)


class SimulatedRestartTests(unittest.IsolatedAsyncioTestCase):
    async def test_fresh_provider_reads_client_and_token_from_shared_store(self):
        backend = MemoryStore()
        storage_a = OAuthClientStorage.wrap(backend, FERNET_KEY)
        first = provider_with_storage(storage_a)

        client = ProxyDCRClient(
            client_id="https://claude.ai/oauth/claude-code-client-metadata",
            redirect_uris=["http://127.0.0.1:9999/callback"],
            client_name="restart-test",
        )
        token = UpstreamTokenSet(
            upstream_token_id="upstream-1",
            access_token="entra-access-token-value",
            refresh_token="entra-refresh-token-value",
            refresh_token_expires_at=None,
            expires_at=2_000_000_000.0,
            token_type="Bearer",
            scope="api://00000000-0000-0000-0000-000000000001/read",
            client_id=client.client_id,
            created_at=1_700_000_000.0,
            raw_token_data={"token_type": "Bearer"},
        )
        await first._client_store.put(key=client.client_id, value=client)
        await first._upstream_token_store.put(key=token.upstream_token_id, value=token)

        storage_b = OAuthClientStorage.wrap(backend, FERNET_KEY)
        second = provider_with_storage(storage_b)
        got_client = await second._client_store.get(key=client.client_id)
        got_token = await second._upstream_token_store.get(key=token.upstream_token_id)

        self.assertIsNotNone(got_client)
        self.assertEqual(got_client.client_name, "restart-test")
        self.assertIsNotNone(got_token)
        self.assertEqual(got_token.access_token, "entra-access-token-value")
        self.assertEqual(got_token.refresh_token, "entra-refresh-token-value")

        raw = await backend.get(
            key=client.client_id, collection="mcp-oauth-proxy-clients"
        )
        self.assertIsNotNone(raw)
        self.assertIn("__encrypted_data__", raw)
        self.assertNotIn("restart-test", str(raw))

    async def test_blob_stand_in_survives_new_store_instance(self):
        container = FakeContainer()
        first = provider_with_storage(
            OAuthClientStorage.wrap(
                AzureBlobStore(container_client=container),
                FERNET_KEY,
            )
        )
        client = ProxyDCRClient(
            client_id="client-blob",
            redirect_uris=["http://127.0.0.1:9999/callback"],
            client_name="blob-restart",
        )
        token = UpstreamTokenSet(
            upstream_token_id="upstream-blob",
            access_token="blob-access",
            refresh_token="blob-refresh",
            refresh_token_expires_at=None,
            expires_at=2_000_000_000.0,
            token_type="Bearer",
            scope="read",
            client_id=client.client_id,
            created_at=1_700_000_000.0,
        )
        await first._client_store.put(key=client.client_id, value=client)
        await first._upstream_token_store.put(key=token.upstream_token_id, value=token)

        second = provider_with_storage(
            OAuthClientStorage.wrap(
                AzureBlobStore(container_client=container),
                FERNET_KEY,
            )
        )
        got_client = await second._client_store.get(key=client.client_id)
        got_token = await second._upstream_token_store.get(key=token.upstream_token_id)
        self.assertEqual(got_client.client_name, "blob-restart")
        self.assertEqual(got_token.access_token, "blob-access")
        self.assertTrue(any(name.endswith(".json") for name in container.blobs))
        joined = b"".join(container.blobs.values())
        self.assertNotIn(b"blob-access", joined)
        self.assertNotIn(b"blob-restart", joined)


if __name__ == "__main__":
    unittest.main()
