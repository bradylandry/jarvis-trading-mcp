"""Durable encrypted client_storage for FastMCP OAuth proxy providers.

Self-contained helper: classes with static methods, no dependency on this
server's tools or token plumbing, so vault-mcp can reuse the same module.

FastMCP 3.4.7 keeps upstream tokens, refresh tokens, token mappings, and
dynamically registered clients in an encrypted FileTreeStore on local disk when
the provider is built without client_storage. That disk is ephemeral on Azure
Container Apps, so every restart, redeploy, or replica replacement drops every
sign-in.

py-key-value-aio 0.4.6 (pinned by FastMCP 3.4.7) has no Azure Blob store.
This module implements a small Blob-backed AsyncKeyValue store, wraps it with
FernetEncryptionWrapper, and authenticates with DefaultAzureCredential
(the Container App managed identity). Azure Files is not used: SMB locking is
a poor fit for this store, and SQLite must never sit on a Files share.

JWT signing still derives from AUTH_CLIENT_SECRET. That secret must stay
unchanged. Durable storage uses OAUTH_STORAGE_ENCRYPTION_KEY, plus optional
OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS during rotation.

Production never falls back to the local disk store or to memory. Missing,
unwritable, or undecryptable Blob storage refuses to start.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import sys
import time
import uuid
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from typing import Any, SupportsFloat

from azure.core import MatchConditions
from azure.core.exceptions import ResourceNotFoundError
from azure.identity import DefaultAzureCredential as SyncDefaultAzureCredential
from azure.identity.aio import DefaultAzureCredential
from azure.storage.blob import BlobServiceClient
from azure.storage.blob.aio import BlobServiceClient as AsyncBlobServiceClient
from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from fastmcp.server.auth.providers.azure import AzureProvider
from key_value.aio.protocols.key_value import AsyncKeyValue
from key_value.aio.wrappers.encryption import FernetEncryptionWrapper
from mcp.server.auth.provider import RefreshToken, TokenError

logger = logging.getLogger(__name__)

_ACCOUNT_RE = re.compile(r"^[a-z0-9]{3,24}$")
_CONTAINER_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,61}[a-z0-9])$")
_TRUE = frozenset({"1", "true", "yes"})
_FALSE = frozenset({"0", "false", "no"})
_BLOB_SAFE_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_BLOB_MAX_LEN = 200
_PROBE_BLOB = "_meta/startup-probe"
_CANARY_BLOB = "_meta/encryption-canary.json"
_CANARY_PAYLOAD = {"canary": "jarvis-oauth-storage", "v": 1}
_CLIENT_COLLECTION = "mcp-oauth-proxy-clients"
_REFRESH_LOCK_LIMIT = 256
_KEY_METADATA = "oauth_key"


class AzureBlobSanitizationStrategy:
    """Map collection names and keys onto Blob-safe path segments.

    Vendored instead of importing key_value.aio._utils.sanitization, which is
    not a public API. Unlike the library default, keys that start with H_ or
    S_ are hashed rather than rejected: FastMCP issues token_urlsafe IDs that
    can begin with those prefixes.
    """

    @staticmethod
    def sanitize(value: str) -> str:
        if AzureBlobSanitizationStrategy.is_safe(value):
            return value
        return "H_" + hashlib.sha256(value.encode("utf-8")).hexdigest()

    @staticmethod
    def validate(value: str) -> None:
        if not value:
            raise ValueError("Blob store keys cannot be empty")

    @staticmethod
    def is_safe(value: str) -> bool:
        if not value or len(value) > _BLOB_MAX_LEN:
            return False
        if value.startswith(("H_", "S_")):
            return False
        return bool(_BLOB_SAFE_RE.fullmatch(value))


class AzureBlobStore:
    """Async key-value store backed by one blob per collection/key.

    Blob name: ``{collection}/{key}.json``. Auth is DefaultAzureCredential
    unless a container client is injected (tests). The container must already
    exist; this store does not create it.
    """

    def __init__(
        self,
        *,
        account_name: str | None = None,
        container_name: str | None = None,
        credential: Any = None,
        endpoint: str | None = None,
        container_client: Any = None,
        default_collection: str | None = None,
    ) -> None:
        self._account_name = account_name
        self._container_name = container_name
        self._credential = credential
        self._endpoint = endpoint
        self._container_client = container_client
        self._service_client = None
        self._default_collection = default_collection or "default_collection"
        self._setup_lock = asyncio.Lock()
        self._setup_complete = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._owns_client = container_client is None
        if self._owns_client:
            if not account_name or not container_name:
                raise ValueError("account_name and container_name are required")
            if credential is None:
                raise ValueError("credential is required when container_client is not provided")

    def _collection(self, collection: str | None) -> str:
        return collection or self._default_collection

    def _blob_name(self, *, collection: str, key: str) -> str:
        AzureBlobSanitizationStrategy.validate(collection)
        AzureBlobSanitizationStrategy.validate(key)
        return (
            f"{AzureBlobSanitizationStrategy.sanitize(collection)}/"
            f"{AzureBlobSanitizationStrategy.sanitize(key)}.json"
        )

    async def setup(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is not None and self._loop is not loop:
            raise RuntimeError("Blob store is attached to a different loop")
        if self._setup_complete:
            return
        async with self._setup_lock:
            if self._loop is not None and self._loop is not loop:
                raise RuntimeError("Blob store is attached to a different loop")
            if self._setup_complete:
                return
            self._loop = loop
            if self._container_client is None:
                account_url = self._endpoint or f"https://{self._account_name}.blob.core.windows.net"
                service = AsyncBlobServiceClient(
                    account_url=account_url,
                    credential=self._credential,
                    retry_total=2,
                )
                self._service_client = service
                self._container_client = service.get_container_client(self._container_name)
            await self._container_client.get_container_properties()
            self._setup_complete = True

    def _encode(self, value: Mapping[str, Any], ttl: SupportsFloat | None) -> bytes:
        expires_at = (time.time() + float(ttl)) if ttl is not None else None
        return json.dumps(
            {"value": dict(value), "created_at": time.time(), "expires_at": expires_at},
            separators=(",", ":"),
        ).encode("utf-8")

    def _decode(self, payload: bytes | str) -> tuple[dict[str, Any] | None, float | None]:
        raw = payload.decode("utf-8") if isinstance(payload, (bytes, bytearray)) else str(payload)
        data = json.loads(raw)
        expires_at = data.get("expires_at")
        if expires_at is not None and float(expires_at) <= time.time():
            return None, None
        ttl = None if expires_at is None else max(0.0, float(expires_at) - time.time())
        value = data.get("value")
        if not isinstance(value, dict):
            return None, None
        return value, ttl

    async def _read_blob(self, name: str) -> tuple[bytes, str | None] | None:
        blob = self._container_client.get_blob_client(name)
        try:
            downloader = await blob.download_blob()
            payload = await downloader.readall()
        except ResourceNotFoundError:
            return None
        raw = payload if isinstance(payload, (bytes, bytearray)) else str(payload).encode("utf-8")
        props = getattr(downloader, "properties", None)
        etag = getattr(props, "etag", None) if props is not None else None
        return raw, etag

    async def _delete_if_unchanged(self, name: str, etag: str | None) -> None:
        if not etag:
            return
        blob = self._container_client.get_blob_client(name)
        try:
            await blob.delete_blob(etag=etag, match_condition=MatchConditions.IfNotModified)
        except ResourceNotFoundError:
            return
        except Exception as exc:
            if type(exc).__name__ == "ResourceModifiedError":
                return
            raise

    async def get(self, key: str, *, collection: str | None = None) -> dict[str, Any] | None:
        await self.setup()
        collection = self._collection(collection)
        name = self._blob_name(collection=collection, key=key)
        read = await self._read_blob(name)
        if read is None:
            return None
        payload, etag = read
        value, _ttl = self._decode(payload)
        if value is None:
            await self._delete_if_unchanged(name, etag)
            return None
        return value

    async def ttl(
        self, key: str, *, collection: str | None = None
    ) -> tuple[dict[str, Any] | None, float | None]:
        await self.setup()
        collection = self._collection(collection)
        name = self._blob_name(collection=collection, key=key)
        read = await self._read_blob(name)
        if read is None:
            return None, None
        payload, etag = read
        value, ttl = self._decode(payload)
        if value is None:
            await self._delete_if_unchanged(name, etag)
            return None, None
        return value, ttl

    async def put(
        self,
        key: str,
        value: Mapping[str, Any],
        *,
        collection: str | None = None,
        ttl: SupportsFloat | None = None,
    ) -> None:
        await self.setup()
        collection = self._collection(collection)
        blob = self._container_client.get_blob_client(self._blob_name(collection=collection, key=key))
        await blob.upload_blob(
            self._encode(value, ttl),
            overwrite=True,
            metadata={_KEY_METADATA: base64.b64encode(key.encode("utf-8")).decode("ascii")},
        )

    async def delete(self, key: str, *, collection: str | None = None) -> bool:
        await self.setup()
        collection = self._collection(collection)
        blob = self._container_client.get_blob_client(self._blob_name(collection=collection, key=key))
        try:
            await blob.delete_blob()
        except ResourceNotFoundError:
            return False
        return True

    async def get_many(
        self, keys: Sequence[str], *, collection: str | None = None
    ) -> list[dict[str, Any] | None]:
        return [await self.get(key, collection=collection) for key in keys]

    async def ttl_many(
        self, keys: Sequence[str], *, collection: str | None = None
    ) -> list[tuple[dict[str, Any] | None, float | None]]:
        return [await self.ttl(key, collection=collection) for key in keys]

    async def put_many(
        self,
        keys: Sequence[str],
        values: Sequence[Mapping[str, Any]],
        *,
        collection: str | None = None,
        ttl: SupportsFloat | None = None,
    ) -> None:
        for key, value in zip(keys, values, strict=True):
            await self.put(key, value, collection=collection, ttl=ttl)

    async def delete_many(self, keys: Sequence[str], *, collection: str | None = None) -> int:
        deleted = 0
        for key in keys:
            if await self.delete(key, collection=collection):
                deleted += 1
        return deleted

    async def keys(self, collection: str | None = None, *, limit: int | None = None) -> list[str]:
        await self.setup()
        collection = self._collection(collection)
        prefix = f"{AzureBlobSanitizationStrategy.sanitize(collection)}/"
        found: list[str] = []
        async for blob in self._container_client.list_blobs(
            name_starts_with=prefix, include=["metadata"]
        ):
            name = blob.name if hasattr(blob, "name") else str(blob)
            if not name.endswith(".json"):
                continue
            metadata = getattr(blob, "metadata", None) or {}
            encoded = metadata.get(_KEY_METADATA)
            if not encoded:
                continue
            found.append(base64.b64decode(encoded).decode("utf-8"))
            if limit is not None and len(found) >= limit:
                break
        return found


class RefreshSerializedAzureProvider(AzureProvider):
    """AzureProvider that serializes refresh-token exchange per refresh token.

    FastMCP rotates refresh tokens by deleting the old JTI mapping after
    issuing a new pair. Without a lock, two overlapping refreshes can both
    observe the old mapping and both succeed. This lock is in-process: a
    rolling deploy with two replicas can still overlap, which is why the
    Container App stays at max replicas 1.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._refresh_exchange_locks: OrderedDict[str, asyncio.Lock] = OrderedDict()
        self._refresh_exchange_guard = asyncio.Lock()

    async def _lock_for_refresh(self, token: str) -> asyncio.Lock:
        token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
        async with self._refresh_exchange_guard:
            lock = self._refresh_exchange_locks.get(token_hash)
            if lock is None:
                lock = asyncio.Lock()
                self._refresh_exchange_locks[token_hash] = lock
                self._evict_unlocked_refresh_locks()
            else:
                self._refresh_exchange_locks.move_to_end(token_hash)
            return lock

    def _evict_unlocked_refresh_locks(self) -> None:
        """Drop the oldest unlocked locks. A held lock stays until its exchange finishes."""
        if len(self._refresh_exchange_locks) <= _REFRESH_LOCK_LIMIT:
            return
        for token_hash, lock in list(self._refresh_exchange_locks.items()):
            if len(self._refresh_exchange_locks) <= _REFRESH_LOCK_LIMIT:
                return
            if not lock.locked():
                del self._refresh_exchange_locks[token_hash]

    async def exchange_refresh_token(
        self,
        client: Any,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> Any:
        lock = await self._lock_for_refresh(refresh_token.token)
        async with lock:
            current = await self.load_refresh_token(client, refresh_token.token)
            if current is None:
                raise TokenError("invalid_grant", "Invalid refresh token")
            return await super().exchange_refresh_token(client, current, scopes)


class OAuthClientStorage:
    """Build encrypted durable client_storage from process environment."""

    ACCOUNT_ENV = "OAUTH_STORAGE_ACCOUNT"
    CONTAINER_ENV = "OAUTH_STORAGE_CONTAINER"
    KEY_ENV = "OAUTH_STORAGE_ENCRYPTION_KEY"
    PREVIOUS_KEY_ENV = "OAUTH_STORAGE_ENCRYPTION_KEY_PREVIOUS"
    REQUIRE_ENV = "OAUTH_REQUIRE_DURABLE_STORAGE"
    CONTAINER_APP_ENV = "CONTAINER_APP_NAME"
    DEFAULT_CONTAINER = "oauth-state"
    # Same ASCII set deploy.sh strips under LC_ALL=C. Not Python's Unicode strip().
    ASCII_WHITESPACE = " \t\n\r\v\f"

    @staticmethod
    def strip_ascii(value: str) -> str:
        """Strip the shared ASCII whitespace set from both ends."""
        return value.strip(OAuthClientStorage.ASCII_WHITESPACE)

    @staticmethod
    def env_value(name: str) -> str:
        """Return an ASCII-stripped env var, treating missing and whitespace as empty."""
        return OAuthClientStorage.strip_ascii(os.environ.get(name) or "")

    @staticmethod
    def parse_bool_flag(name: str) -> bool:
        """Parse a boolean env flag. Unrecognized values refuse to start."""
        raw = OAuthClientStorage.env_value(name)
        if not raw:
            return False
        lowered = raw.lower()
        if lowered in _TRUE:
            return True
        if lowered in _FALSE:
            return False
        raise SystemExit(
            f"refusing to start: {name} must be one of 1/true/yes/0/false/no"
        )

    @staticmethod
    def on_container_app() -> bool:
        """True when Azure Container Apps has injected CONTAINER_APP_NAME."""
        return bool(OAuthClientStorage.env_value(OAuthClientStorage.CONTAINER_APP_ENV))

    @staticmethod
    def require_durable() -> bool:
        """True when production or Container Apps demands durable OAuth storage."""
        return OAuthClientStorage.parse_bool_flag(OAuthClientStorage.REQUIRE_ENV) or (
            OAuthClientStorage.on_container_app()
        )

    @staticmethod
    def any_storage_env_set() -> bool:
        """True when any durable-storage setting is present."""
        return bool(
            OAuthClientStorage.env_value(OAuthClientStorage.ACCOUNT_ENV)
            or OAuthClientStorage.env_value(OAuthClientStorage.CONTAINER_ENV)
            or OAuthClientStorage.env_value(OAuthClientStorage.KEY_ENV)
            or OAuthClientStorage.env_value(OAuthClientStorage.PREVIOUS_KEY_ENV)
        )

    @staticmethod
    def fernet_bundle(encryption_key: str, previous_key: str = "") -> MultiFernet:
        """Encrypt with the current key; decrypt with current then previous."""
        fernets = [Fernet(encryption_key.encode("ascii"))]
        if previous_key:
            fernets.append(Fernet(previous_key.encode("ascii")))
        return MultiFernet(fernets)

    @staticmethod
    def wrap(
        store: AsyncKeyValue, encryption_key: str, previous_key: str = ""
    ) -> FernetEncryptionWrapper:
        """Encrypt values at rest. Undecryptable entries are treated as missing."""
        return FernetEncryptionWrapper(
            key_value=store,
            fernet=OAuthClientStorage.fernet_bundle(encryption_key, previous_key),
            raise_on_decryption_error=False,
        )

    @staticmethod
    def azure_blob_store(account_name: str, container_name: str) -> AzureBlobStore:
        """Azure Blob backend authenticated with async DefaultAzureCredential."""
        return AzureBlobStore(
            account_name=account_name,
            container_name=container_name,
            credential=DefaultAzureCredential(),
        )

    # Canonical urlsafe Fernet key: 32 bytes, optional padding, last data
    # character limited to the bits a 32-byte payload can encode.
    FERNET_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]=?$")

    @staticmethod
    def validate_fernet_key(encryption_key: str, env_name: str) -> None:
        """Refuse a key that is not a canonical Fernet key. Does not include the key in the error."""
        key = OAuthClientStorage.strip_ascii(encryption_key)
        if OAuthClientStorage.FERNET_KEY_RE.fullmatch(key) is None:
            raise SystemExit(f"refusing to start: {env_name} is not a valid Fernet key")
        try:
            Fernet(key.encode("ascii"))
        except (ValueError, TypeError):
            raise SystemExit(f"refusing to start: {env_name} is not a valid Fernet key") from None

    @staticmethod
    def _fail_probe(exc: BaseException) -> None:
        status = getattr(exc, "status_code", None)
        logger.error(
            "durable OAuth storage probe failed: %s status=%s",
            type(exc).__name__,
            status,
        )
        raise SystemExit(
            "refusing to start: durable OAuth storage probe failed "
            f"({type(exc).__name__}"
            + (f", status {status}" if status is not None else "")
            + "); production will not fall back to local disk or memory"
        ) from exc

    @staticmethod
    def _encrypt_canary(fernet: MultiFernet) -> bytes:
        token = fernet.encrypt(json.dumps(_CANARY_PAYLOAD, separators=(",", ":")).encode("utf-8"))
        wrapped = {
            "__encrypted_data__": base64.b64encode(token).decode("ascii"),
            "__encryption_version__": 1,
        }
        return json.dumps(wrapped, separators=(",", ":")).encode("utf-8")

    @staticmethod
    def _decrypt_canary(fernet: MultiFernet, payload: bytes) -> None:
        wrapped = json.loads(payload.decode("utf-8"))
        token = base64.b64decode(wrapped["__encrypted_data__"], validate=True)
        decoded = json.loads(fernet.decrypt(token).decode("utf-8"))
        if decoded != _CANARY_PAYLOAD:
            raise ValueError("canary payload mismatch")

    @staticmethod
    def probe(
        account_name: str,
        container_name: str,
        encryption_key: str,
        previous_key: str = "",
        *,
        container_client: Any = None,
    ) -> None:
        """Write/read/delete a probe blob and verify the encryption canary.

        Uses the sync SDK so the later async store is not bound to a short-lived
        event loop. A wrong key or a read-only role fails startup.
        """
        fernet = OAuthClientStorage.fernet_bundle(encryption_key, previous_key)
        credential = None
        service = None
        try:
            if container_client is None:
                credential = SyncDefaultAzureCredential()
                service = BlobServiceClient(
                    account_url=f"https://{account_name}.blob.core.windows.net",
                    credential=credential,
                    retry_total=1,
                )
                container_client = service.get_container_client(container_name)
            container_client.get_container_properties()

            probe_name = f"{_PROBE_BLOB}-{uuid.uuid4().hex}"
            probe_blob = container_client.get_blob_client(probe_name)
            marker = b"oauth-storage-probe"
            probe_blob.upload_blob(marker, overwrite=True)
            read_back = probe_blob.download_blob().readall()
            if read_back != marker:
                raise ValueError("probe blob readback mismatch")
            probe_blob.delete_blob()

            canary_blob = container_client.get_blob_client(_CANARY_BLOB)
            try:
                existing = canary_blob.download_blob().readall()
            except ResourceNotFoundError:
                try:
                    canary_blob.upload_blob(
                        OAuthClientStorage._encrypt_canary(fernet), overwrite=False
                    )
                except Exception:
                    existing = canary_blob.download_blob().readall()
                    OAuthClientStorage._decrypt_canary(fernet, existing)
            else:
                # Verify only. The canary is rewritten after re-encrypt finishes.
                OAuthClientStorage._decrypt_canary(fernet, existing)
        except SystemExit:
            raise
        except Exception as exc:
            OAuthClientStorage._fail_probe(exc)
        finally:
            if credential is not None:
                credential.close()
            if service is not None:
                service.close()

    @staticmethod
    def _sync_container(account_name: str, container_name: str, container_client: Any = None):
        """Return a sync container client and the resources to close."""
        if container_client is not None:
            return container_client, None, None
        credential = SyncDefaultAzureCredential()
        service = BlobServiceClient(
            account_url=f"https://{account_name}.blob.core.windows.net",
            credential=credential,
            retry_total=1,
        )
        return service.get_container_client(container_name), credential, service

    @staticmethod
    def _close_sync(credential: Any, service: Any) -> None:
        if credential is not None:
            credential.close()
        if service is not None:
            service.close()

    @staticmethod
    def _decode_store_blob(payload: bytes) -> dict[str, Any] | None:
        try:
            data = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        return data

    @staticmethod
    def _blob_etag(downloader: Any) -> str | None:
        props = getattr(downloader, "properties", None)
        etag = getattr(props, "etag", None) if props is not None else None
        return etag

    @staticmethod
    def _blob_metadata(downloader: Any) -> dict[str, str]:
        props = getattr(downloader, "properties", None)
        metadata = getattr(props, "metadata", None) if props is not None else None
        if not isinstance(metadata, dict):
            return {}
        return {str(key): str(value) for key, value in metadata.items()}

    @staticmethod
    def cleanup_expired(
        account_name: str | None = None,
        container_name: str | None = None,
        *,
        container_client: Any = None,
    ) -> int:
        """Delete expired blobs with the sync SDK. Client registrations stay.

        Uses the sync client so startup never binds the async Blob session to a
        temporary event loop. Expiry lives on the store document, outside the
        ciphertext, so cleanup does not need the Fernet key.
        """
        account = account_name or OAuthClientStorage.env_value(OAuthClientStorage.ACCOUNT_ENV)
        container = container_name or (
            OAuthClientStorage.env_value(OAuthClientStorage.CONTAINER_ENV)
            or OAuthClientStorage.DEFAULT_CONTAINER
        )
        client, credential, service = OAuthClientStorage._sync_container(
            account, container, container_client
        )
        removed = 0
        keep_prefix = f"{AzureBlobSanitizationStrategy.sanitize(_CLIENT_COLLECTION)}/"
        try:
            for blob in client.list_blobs():
                name = blob.name if hasattr(blob, "name") else str(blob)
                if name.startswith("_meta/") or name.startswith(keep_prefix):
                    continue
                blob_client = client.get_blob_client(name)
                try:
                    downloader = blob_client.download_blob()
                    payload = downloader.readall()
                except Exception as exc:
                    if type(exc).__name__ == "ResourceNotFoundError":
                        continue
                    raise
                data = OAuthClientStorage._decode_store_blob(payload)
                if data is None:
                    logger.warning("skipping corrupt OAuth storage blob during cleanup")
                    continue
                expires_at = data.get("expires_at")
                try:
                    expired = expires_at is not None and float(expires_at) <= time.time()
                except (TypeError, ValueError):
                    logger.warning("skipping corrupt OAuth storage blob during cleanup")
                    continue
                if expired:
                    etag = OAuthClientStorage._blob_etag(downloader)
                    if not etag:
                        continue
                    try:
                        blob_client.delete_blob(
                            etag=etag, match_condition=MatchConditions.IfNotModified
                        )
                    except Exception as exc:
                        if type(exc).__name__ in {
                            "ResourceNotFoundError",
                            "ResourceModifiedError",
                        }:
                            continue
                        raise
                    removed += 1
        finally:
            OAuthClientStorage._close_sync(credential, service)
        return removed

    @staticmethod
    def reencrypt(
        encryption_key: str,
        previous_key: str,
        account_name: str | None = None,
        container_name: str | None = None,
        *,
        container_client: Any = None,
    ) -> int:
        """Rewrite every encrypted entry under the current key only.

        Run while PREVIOUS is still configured. Removing PREVIOUS before this
        finishes makes unread entries undecryptable and forces sign-in again.
        """
        if not previous_key:
            return 0
        account = account_name or OAuthClientStorage.env_value(OAuthClientStorage.ACCOUNT_ENV)
        container = container_name or (
            OAuthClientStorage.env_value(OAuthClientStorage.CONTAINER_ENV)
            or OAuthClientStorage.DEFAULT_CONTAINER
        )
        reader = OAuthClientStorage.fernet_bundle(encryption_key, previous_key)
        writer = OAuthClientStorage.fernet_bundle(encryption_key)
        client, credential, service = OAuthClientStorage._sync_container(
            account, container, container_client
        )
        rewritten = 0
        skipped = 0
        conflicts = 0
        try:
            for blob in client.list_blobs():
                name = blob.name if hasattr(blob, "name") else str(blob)
                if name.startswith("_meta/"):
                    continue
                outcome = OAuthClientStorage._reencrypt_blob(
                    client.get_blob_client(name), reader, writer
                )
                if outcome == "rewritten":
                    rewritten += 1
                elif outcome == "skipped":
                    skipped += 1
                elif outcome == "conflict":
                    conflicts += 1
            if skipped:
                logger.warning(
                    "OAuth storage re-encrypt skipped %d undecryptable or corrupt blobs",
                    skipped,
                )
            if conflicts:
                logger.warning(
                    "OAuth storage re-encrypt left %d blobs unchanged after concurrent updates; canary stays on the previous key",
                    conflicts,
                )
            else:
                OAuthClientStorage._rewrite_canary_after_pass(client, reader, writer)
        finally:
            OAuthClientStorage._close_sync(credential, service)
        return rewritten

    @staticmethod
    def _reencrypt_blob(blob_client: Any, reader: MultiFernet, writer: MultiFernet) -> str:
        """Rewrite one blob under the current key. Make up to 3 attempts on a 412."""
        for _attempt in range(3):
            try:
                downloader = blob_client.download_blob()
                payload = downloader.readall()
            except Exception as exc:
                if type(exc).__name__ == "ResourceNotFoundError":
                    return "missing"
                raise
            data = OAuthClientStorage._decode_store_blob(payload)
            if data is None:
                return "skipped"
            value = data.get("value")
            if not isinstance(value, dict) or "__encrypted_data__" not in value:
                return "ignored"
            encrypted = value["__encrypted_data__"]
            if not isinstance(encrypted, str):
                return "skipped"
            try:
                token = base64.b64decode(encrypted, validate=True)
                plain = reader.decrypt(token)
            except (InvalidToken, ValueError, TypeError):
                return "skipped"
            new_token = writer.encrypt(plain)
            data["value"] = {
                "__encrypted_data__": base64.b64encode(new_token).decode("ascii"),
                "__encryption_version__": value.get("__encryption_version__", 1),
            }
            etag = OAuthClientStorage._blob_etag(downloader)
            metadata = OAuthClientStorage._blob_metadata(downloader)
            try:
                if etag:
                    blob_client.upload_blob(
                        json.dumps(data, separators=(",", ":")).encode("utf-8"),
                        overwrite=True,
                        etag=etag,
                        match_condition=MatchConditions.IfNotModified,
                        metadata=metadata,
                    )
                else:
                    blob_client.upload_blob(
                        json.dumps(data, separators=(",", ":")).encode("utf-8"),
                        overwrite=True,
                        metadata=metadata,
                    )
            except Exception as exc:
                if type(exc).__name__ == "ResourceNotFoundError":
                    return "missing"
                if type(exc).__name__ == "ResourceModifiedError":
                    continue
                raise
            return "rewritten"
        return "conflict"

    @staticmethod
    def _canary_on_current_key(writer: MultiFernet, payload: bytes) -> bool:
        try:
            OAuthClientStorage._decrypt_canary(writer, payload)
        except Exception:
            return False
        return True

    @staticmethod
    def _rewrite_canary_after_pass(client: Any, reader: MultiFernet, writer: MultiFernet) -> None:
        """Rewrite the canary under the current key after a complete data pass."""
        canary = client.get_blob_client(_CANARY_BLOB)
        for _attempt in range(3):
            try:
                downloader = canary.download_blob()
                existing = downloader.readall()
            except Exception as exc:
                if type(exc).__name__ != "ResourceNotFoundError":
                    raise
                try:
                    canary.upload_blob(
                        OAuthClientStorage._encrypt_canary(writer), overwrite=False
                    )
                    return
                except Exception as create_exc:
                    if type(create_exc).__name__ not in {
                        "ResourceExistsError",
                        "ResourceModifiedError",
                    }:
                        raise
                    continue
            OAuthClientStorage._decrypt_canary(reader, existing)
            if OAuthClientStorage._canary_on_current_key(writer, existing):
                return
            etag = OAuthClientStorage._blob_etag(downloader)
            try:
                if etag:
                    canary.upload_blob(
                        OAuthClientStorage._encrypt_canary(writer),
                        overwrite=True,
                        etag=etag,
                        match_condition=MatchConditions.IfNotModified,
                    )
                else:
                    canary.upload_blob(
                        OAuthClientStorage._encrypt_canary(writer), overwrite=True
                    )
                return
            except Exception as upload_exc:
                if type(upload_exc).__name__ not in {
                    "ResourceExistsError",
                    "ResourceModifiedError",
                    "ResourceNotFoundError",
                }:
                    raise
        try:
            current = canary.download_blob().readall()
        except Exception as exc:
            if type(exc).__name__ == "ResourceNotFoundError":
                logger.warning(
                    "OAuth storage re-encrypt canary stays on the previous key"
                )
                return
            raise
        if not OAuthClientStorage._canary_on_current_key(writer, current):
            logger.warning(
                "OAuth storage re-encrypt canary stays on the previous key"
            )

    @staticmethod
    def build(*, probe: bool | None = None, container_client: Any = None) -> AsyncKeyValue | None:
        """Return encrypted Blob storage, or None to keep FastMCP's local disk store.

        None is allowed only when durable storage is not required. Production
        and Container Apps refuse that fallback. A failed probe refuses to
        start instead of substituting memory or local disk.
        """
        account = OAuthClientStorage.env_value(OAuthClientStorage.ACCOUNT_ENV)
        container = (
            OAuthClientStorage.env_value(OAuthClientStorage.CONTAINER_ENV)
            or OAuthClientStorage.DEFAULT_CONTAINER
        )
        encryption_key = OAuthClientStorage.env_value(OAuthClientStorage.KEY_ENV)
        previous_key = OAuthClientStorage.env_value(OAuthClientStorage.PREVIOUS_KEY_ENV)
        require = OAuthClientStorage.require_durable()
        should_probe = require if probe is None else probe

        if not OAuthClientStorage.any_storage_env_set():
            if require:
                raise SystemExit(
                    "refusing to start: durable OAuth storage is required but not "
                    "configured; set OAUTH_STORAGE_ACCOUNT and OAUTH_STORAGE_ENCRYPTION_KEY"
                )
            warning = (
                "OAuth client storage is using FastMCP's local encrypted disk store; "
                "sign-ins will not survive a container restart or replica replacement. "
                "Set OAUTH_STORAGE_ACCOUNT and OAUTH_STORAGE_ENCRYPTION_KEY for durable "
                "Azure Blob storage."
            )
            logger.warning(warning)
            print(warning, file=sys.stderr)
            return None

        missing: list[str] = []
        if not account:
            missing.append(OAuthClientStorage.ACCOUNT_ENV)
        if not encryption_key:
            missing.append(OAuthClientStorage.KEY_ENV)
        if missing:
            raise SystemExit(
                "refusing to start: durable OAuth storage is half set; missing "
                + ", ".join(missing)
            )

        if not _ACCOUNT_RE.fullmatch(account):
            raise SystemExit(
                "refusing to start: OAUTH_STORAGE_ACCOUNT must be 3-24 lowercase letters or digits"
            )
        if not _CONTAINER_RE.fullmatch(container):
            raise SystemExit(
                "refusing to start: OAUTH_STORAGE_CONTAINER must be 3-63 lowercase letters, "
                "digits, or hyphens, and cannot start or end with a hyphen"
            )
        OAuthClientStorage.validate_fernet_key(encryption_key, OAuthClientStorage.KEY_ENV)
        if previous_key:
            OAuthClientStorage.validate_fernet_key(
                previous_key, OAuthClientStorage.PREVIOUS_KEY_ENV
            )

        logger.info(
            "OAuth client storage: encrypted Azure Blob %s / %s",
            account,
            container,
        )
        storage = OAuthClientStorage.wrap(
            OAuthClientStorage.azure_blob_store(account, container),
            encryption_key,
            previous_key,
        )
        if should_probe:
            OAuthClientStorage.probe(
                account,
                container,
                encryption_key,
                previous_key,
                container_client=container_client,
            )
            try:
                OAuthClientStorage.cleanup_expired(
                    account, container, container_client=container_client
                )
                if previous_key:
                    OAuthClientStorage.reencrypt(
                        encryption_key,
                        previous_key,
                        account,
                        container,
                        container_client=container_client,
                    )
            except SystemExit:
                raise
            except Exception as exc:
                OAuthClientStorage._fail_probe(exc)
        return storage
