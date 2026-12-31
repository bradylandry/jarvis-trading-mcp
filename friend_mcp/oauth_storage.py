"""Durable encrypted client_storage for FastMCP OAuth proxy providers.

Self-contained helper: a class with static methods, no dependency on this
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
unchanged. Durable storage uses a separate Fernet key,
OAUTH_STORAGE_ENCRYPTION_KEY. Keep both values stable across deploys.

Production (OAUTH_REQUIRE_DURABLE_STORAGE) never falls back to the local disk
store or to memory. Missing or unreachable Blob storage refuses to start.
"""
from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import re
import sys
from typing import Any

from cryptography.fernet import Fernet
from key_value.aio._utils.managed_entry import ManagedEntry
from key_value.aio._utils.sanitization import SanitizationStrategy
from key_value.aio.errors import InvalidKeyError
from key_value.aio.protocols.key_value import AsyncKeyValue
from key_value.aio.stores.base import BaseContextManagerStore, BaseStore
from key_value.aio.wrappers.encryption import FernetEncryptionWrapper
from typing_extensions import override

logger = logging.getLogger(__name__)

_ACCOUNT_RE = re.compile(r"^[a-z0-9]{3,24}$")
_CONTAINER_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,61}[a-z0-9])$")
_TRUE = frozenset({"1", "true", "yes"})
_BLOB_SAFE_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_BLOB_MAX_LEN = 200


class AzureBlobSanitizationStrategy(SanitizationStrategy):
    """Map collection names and keys onto Blob-safe path segments."""

    def sanitize(self, value: str) -> str:
        if self._is_safe(value):
            return value
        return "H_" + hashlib.sha256(value.encode("utf-8")).hexdigest()

    def validate(self, value: str) -> None:
        if value.startswith(("H_", "S_")):
            raise InvalidKeyError(
                f"Blob store keys cannot start with reserved prefixes 'H_' or 'S_': {value}"
            )

    def try_unsanitize(self, value: str) -> str | None:
        if value.startswith(("H_", "S_")):
            return None
        return value

    def _is_safe(self, value: str) -> bool:
        return bool(value) and len(value) <= _BLOB_MAX_LEN and bool(_BLOB_SAFE_RE.fullmatch(value))


class AzureBlobStore(BaseContextManagerStore, BaseStore):
    """Async key-value store backed by one blob per collection/key.

    Blob name: ``{collection}/{key}.json``. The body is the serialized
    ManagedEntry. Auth is DefaultAzureCredential unless a container client is
    injected (tests).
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
        sanitizer = AzureBlobSanitizationStrategy()
        self._account_name = account_name
        self._container_name = container_name
        self._credential = credential
        self._endpoint = endpoint
        self._container_client = container_client
        self._service_client = None
        client_provided = container_client is not None
        if not client_provided:
            if not account_name or not container_name:
                raise ValueError("account_name and container_name are required")
            if credential is None:
                raise ValueError("credential is required when container_client is not provided")
        super().__init__(
            default_collection=default_collection,
            collection_sanitization_strategy=sanitizer,
            key_sanitization_strategy=sanitizer,
            client_provided_by_user=client_provided,
            stable_api=True,
        )

    def _blob_name(self, *, collection: str, key: str) -> str:
        sanitized_collection, sanitized_key = self._sanitize_collection_and_key(
            collection=collection, key=key
        )
        return f"{sanitized_collection}/{sanitized_key}.json"

    @override
    async def _setup(self) -> None:
        from azure.core.exceptions import ResourceExistsError

        if self._container_client is None:
            from azure.storage.blob.aio import BlobServiceClient

            account_url = self._endpoint or f"https://{self._account_name}.blob.core.windows.net"
            service = BlobServiceClient(
                account_url=account_url,
                credential=self._credential,
                retry_total=2,
            )
            self._service_client = service
            await self._exit_stack.enter_async_context(service)
            if self._credential is not None and hasattr(self._credential, "close"):
                self._exit_stack.push_async_callback(self._credential.close)
            self._container_client = service.get_container_client(self._container_name)

        with contextlib.suppress(ResourceExistsError):
            await self._container_client.create_container()

        # Fail closed: a missing or unauthorized container must not look like an empty store.
        await self._container_client.get_container_properties()

    @override
    async def _get_managed_entry(self, *, key: str, collection: str) -> ManagedEntry | None:
        from azure.core.exceptions import ResourceNotFoundError

        blob = self._container_client.get_blob_client(self._blob_name(collection=collection, key=key))
        try:
            downloader = await blob.download_blob()
            payload = await downloader.readall()
        except ResourceNotFoundError:
            return None
        json_value = payload.decode("utf-8") if isinstance(payload, (bytes, bytearray)) else str(payload)
        managed_entry: ManagedEntry = self._serialization_adapter.load_json(json_str=json_value)
        if managed_entry.is_expired:
            with contextlib.suppress(ResourceNotFoundError):
                await blob.delete_blob()
            return None
        return managed_entry

    @override
    async def _put_managed_entry(
        self,
        *,
        key: str,
        collection: str,
        managed_entry: ManagedEntry,
    ) -> None:
        json_value: str = self._serialization_adapter.dump_json(
            entry=managed_entry, key=key, collection=collection
        )
        blob = self._container_client.get_blob_client(self._blob_name(collection=collection, key=key))
        await blob.upload_blob(json_value.encode("utf-8"), overwrite=True)

    @override
    async def _delete_managed_entry(self, *, key: str, collection: str) -> bool:
        from azure.core.exceptions import ResourceNotFoundError

        blob = self._container_client.get_blob_client(self._blob_name(collection=collection, key=key))
        try:
            await blob.delete_blob()
        except ResourceNotFoundError:
            return False
        return True


class OAuthClientStorage:
    """Build encrypted durable client_storage from process environment."""

    ACCOUNT_ENV = "OAUTH_STORAGE_ACCOUNT"
    CONTAINER_ENV = "OAUTH_STORAGE_CONTAINER"
    KEY_ENV = "OAUTH_STORAGE_ENCRYPTION_KEY"
    REQUIRE_ENV = "OAUTH_REQUIRE_DURABLE_STORAGE"
    DEFAULT_CONTAINER = "oauth-state"

    @staticmethod
    def env_value(name: str) -> str:
        """Return a stripped env var, treating missing and whitespace as empty."""
        return (os.environ.get(name) or "").strip()

    @staticmethod
    def require_durable() -> bool:
        """True when the production flag demands durable OAuth storage."""
        return OAuthClientStorage.env_value(OAuthClientStorage.REQUIRE_ENV).lower() in _TRUE

    @staticmethod
    def any_storage_env_set() -> bool:
        """True when any durable-storage setting is present."""
        return bool(
            OAuthClientStorage.env_value(OAuthClientStorage.ACCOUNT_ENV)
            or OAuthClientStorage.env_value(OAuthClientStorage.CONTAINER_ENV)
            or OAuthClientStorage.env_value(OAuthClientStorage.KEY_ENV)
        )

    @staticmethod
    def wrap(store: AsyncKeyValue, encryption_key: str) -> FernetEncryptionWrapper:
        """Encrypt values at rest with the configured Fernet key."""
        return FernetEncryptionWrapper(
            key_value=store,
            fernet=Fernet(encryption_key.encode("ascii")),
            raise_on_decryption_error=True,
        )

    @staticmethod
    def azure_blob_store(account_name: str, container_name: str) -> AzureBlobStore:
        """Azure Blob backend authenticated with async DefaultAzureCredential."""
        from azure.identity.aio import DefaultAzureCredential

        return AzureBlobStore(
            account_name=account_name,
            container_name=container_name,
            credential=DefaultAzureCredential(),
        )

    @staticmethod
    def validate_fernet_key(encryption_key: str) -> None:
        """Refuse a key Fernet cannot load. Does not include the key in the error."""
        try:
            Fernet(encryption_key.encode("ascii"))
        except (ValueError, TypeError):
            raise SystemExit(
                "refusing to start: OAUTH_STORAGE_ENCRYPTION_KEY is not a valid Fernet key"
            ) from None

    @staticmethod
    def probe(account_name: str, container_name: str) -> None:
        """Confirm the Blob container is reachable. Production must not start on a dead backend.

        Uses the sync SDK so the later async store is not bound to a short-lived event loop.
        """
        from azure.identity import DefaultAzureCredential
        from azure.storage.blob import BlobServiceClient

        credential = DefaultAzureCredential()
        try:
            service = BlobServiceClient(
                account_url=f"https://{account_name}.blob.core.windows.net",
                credential=credential,
                retry_total=1,
            )
            service.get_container_client(container_name).get_container_properties()
        except Exception as exc:
            raise SystemExit(
                "refusing to start: durable OAuth storage is unreachable; "
                "production will not fall back to local disk or memory"
            ) from exc
        finally:
            credential.close()
            close = getattr(service, "close", None) if "service" in locals() else None
            if close is not None:
                close()

    @staticmethod
    def build(*, probe: bool | None = None) -> AsyncKeyValue | None:
        """Return encrypted Blob storage, or None to keep FastMCP's local disk store.

        None is allowed only when durable storage is not required. Production
        refuses that fallback. When durable storage is configured, a failed
        probe refuses to start instead of substituting memory or local disk.
        """
        account = OAuthClientStorage.env_value(OAuthClientStorage.ACCOUNT_ENV)
        container = (
            OAuthClientStorage.env_value(OAuthClientStorage.CONTAINER_ENV)
            or OAuthClientStorage.DEFAULT_CONTAINER
        )
        encryption_key = OAuthClientStorage.env_value(OAuthClientStorage.KEY_ENV)
        require = OAuthClientStorage.require_durable()
        should_probe = require if probe is None else probe

        if not OAuthClientStorage.any_storage_env_set():
            if require:
                raise SystemExit(
                    "refusing to start: OAUTH_REQUIRE_DURABLE_STORAGE is set but durable "
                    "OAuth storage is not configured; set OAUTH_STORAGE_ACCOUNT and "
                    "OAUTH_STORAGE_ENCRYPTION_KEY"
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
        OAuthClientStorage.validate_fernet_key(encryption_key)

        logger.info(
            "OAuth client storage: encrypted Azure Blob %s / %s",
            account,
            container,
        )
        storage = OAuthClientStorage.wrap(
            OAuthClientStorage.azure_blob_store(account, container),
            encryption_key,
        )
        if should_probe:
            OAuthClientStorage.probe(account, container)
        return storage
