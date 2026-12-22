from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings
from typing import List, Optional
from enum import Enum

# Development default. Production must set CORS_ORIGINS explicitly (enforced
# by Settings._validate_production_settings).
_DEFAULT_CORS_ORIGINS = "http://localhost:3000"


class Environment(str, Enum):
    DEVELOPMENT = "development"
    STAGING = "staging"
    PRODUCTION = "production"

class Settings(BaseSettings):
    app_name: str = "Lumora API"
    app_version: str = "1.0.0"
    app_description: str = "Enterprise AI Knowledge Platform"

    # Server configuration
    host: str = "0.0.0.0"
    port: int = 8000

    # Security
    secret_key: str
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 30

    # Google OAuth
    google_client_id: str

    # Database
    database_url: Optional[str] = None

    # Document storage
    # "local" (default; development and tests) or "r2" (Cloudflare R2).
    # Selects where NEW uploads are written. Existing documents are always
    # read from the provider that owns their storage_path (see app.storage).
    document_storage_backend: str = "local"
    document_storage_path: str = "storage/documents"  # local backend only
    max_document_size_mb: int = 20

    # Cloudflare R2 (S3-compatible). Only needed when
    # DOCUMENT_STORAGE_BACKEND=r2. The two credentials are excluded from
    # repr() so they can't leak through a logged Settings object.
    r2_account_id: Optional[str] = None
    r2_access_key_id: Optional[str] = Field(default=None, repr=False)
    r2_secret_access_key: Optional[str] = Field(default=None, repr=False)
    r2_bucket_name: Optional[str] = None
    # Optional; defaults to https://<R2_ACCOUNT_ID>.r2.cloudflarestorage.com
    r2_endpoint_url: Optional[str] = None

    # Ingestion / chunking
    chunk_size: int = 1000
    chunk_overlap: int = 150

    # Embeddings
    embedding_model_name: str = "jina-embeddings-v3"
    embedding_batch_size: int = 32

    # Jina AI (remote Embeddings API; no local model is loaded)
    jina_api_key: Optional[str] = None
    jina_embedding_url: str = "https://api.jina.ai/v1/embeddings"

    # Jina AI (remote Reranker API; no local model is loaded).
    # Reuses jina_api_key above; no second key is needed.
    jina_reranker_model_name: str = "jina-reranker-v2-base-multilingual"
    jina_reranker_url: str = "https://api.jina.ai/v1/rerank"

    # Qdrant
    qdrant_url: Optional[str] = None
    qdrant_api_key: Optional[str] = None

    # External services
    openai_api_key: Optional[str] = None

    # LLM generation (Gemini)
    gemini_api_key: Optional[str] = None
    gemini_model_name: str = "gemini-3.6-flash"

    # Slack OAuth connector (all optional; the Slack feature is simply
    # unavailable until the four SLACK_* credentials below are all set).
    # Secrets use SecretStr so they never appear in a repr, log line or
    # settings validation error.
    slack_client_id: Optional[str] = None
    slack_client_secret: Optional[SecretStr] = None
    slack_redirect_uri: Optional[str] = None
    # URL-safe base64 of 32 random bytes (AES-256-GCM key) used to encrypt
    # stored Slack tokens. Never hardcode; never reuse another secret.
    slack_token_encryption_key: Optional[SecretStr] = None
    # channels:read lists public channels; groups:read lets the bot discover
    # the private channels it has been invited to (Stage 7B). Reading messages
    # (Stage 7C) needs channels:history for public and groups:history for
    # private channels: groups:read does NOT grant access to private messages.
    slack_bot_scopes: str = "channels:read,groups:read,channels:history,groups:history"

    # --- Slack message import (Stage 7C) -------------------------------------
    # Only parent messages newer than this many days are imported, and a
    # thread is revisited on every run while its parent is inside the window.
    slack_sync_history_days: int = Field(default=90, ge=1, le=3650)
    # Parent messages read per channel per run (memory/time bound).
    slack_sync_max_messages_per_channel: int = Field(default=5000, ge=1, le=100000)
    slack_sync_max_replies_per_thread: int = Field(default=1000, ge=1, le=10000)
    # Page size requested from Slack. Slack may return fewer (apps limited by
    # Slack's non-Marketplace rules get at most 15); every cursor is followed.
    slack_history_page_size: int = Field(default=200, ge=1, le=1000)
    # Minimum spacing between history/replies calls. 0 for internal apps;
    # ~60 for apps Slack limits to 1 request/minute. Retry-After is always honoured on top.
    slack_api_min_interval_seconds: float = Field(default=0.0, ge=0, le=3600)
    # Longest single Retry-After wait accepted, and retries per call after one.
    slack_rate_limit_max_wait_seconds: int = Field(default=120, ge=1, le=3600)
    slack_rate_limit_max_retries: int = Field(default=5, ge=0, le=50)
    # A run is stopped (reported as partial) after this long.
    slack_sync_max_runtime_seconds: int = Field(default=1800, ge=30, le=86400)
    # A running sync with no heartbeat for this long is treated as interrupted.
    slack_sync_stale_after_seconds: int = Field(default=300, ge=30, le=86400)
    # Where the Slack callback sends the browser afterwards. Defaults to the
    # first CORS origin (the deployed frontend).
    frontend_base_url: Optional[str] = None

    # CORS: comma-separated list of allowed browser origins (e.g. the
    # Next.js frontend). Empty in production unless explicitly set.
    cors_origins: str = _DEFAULT_CORS_ORIGINS

    # Environment
    environment: Environment = Environment.DEVELOPMENT

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        "extra": "ignore",
        "case_sensitive": False,
        # A failed validation must never echo the offending input back: it
        # would print the start of SECRET_KEY / DATABASE_URL / API keys into
        # the host's logs. Errors still name the variable that is wrong.
        "hide_input_in_errors": True,
    }

    @model_validator(mode="after")
    def _validate_production_settings(self) -> "Settings":
        """Fail fast at startup on unsafe production configuration,
        rather than at the first request that needs the setting."""
        if self.environment == Environment.PRODUCTION:
            if not self.database_url:
                raise ValueError("DATABASE_URL must be set in production")
            if len(self.secret_key) < 32:
                raise ValueError("SECRET_KEY must be at least 32 characters in production")

            # Fail at startup, naming the variables (never their values),
            # instead of on the first upload / search / chat request.
            missing = [
                name
                for name, value in (
                    ("JINA_API_KEY", self.jina_api_key),
                    ("QDRANT_URL", self.qdrant_url),
                    ("QDRANT_API_KEY", self.qdrant_api_key),
                    ("GEMINI_API_KEY", self.gemini_api_key),
                )
                if not (value or "").strip()
            ]
            if missing:
                raise ValueError(f"{', '.join(missing)} must be set in production")

            # Render Free (and similar hosts) wipe the local disk on every
            # deploy, restart and spin-down, so uploads must go to R2. The
            # R2_* credentials themselves are checked at startup by
            # app.storage.factory.validate_storage_configuration().
            if (self.document_storage_backend or "").strip().lower() != "r2":
                raise ValueError("DOCUMENT_STORAGE_BACKEND must be 'r2' in production")

            if self.cors_origins == _DEFAULT_CORS_ORIGINS:
                raise ValueError(
                    "CORS_ORIGINS must be set explicitly in production "
                    "(the deployed frontend origin, e.g. https://your-app.vercel.app)"
                )
            if "*" in self.cors_origin_list or not self.cors_origin_list:
                raise ValueError("CORS_ORIGINS must list explicit origins in production, not '*'")
        self._validate_slack_settings()
        return self

    def _validate_slack_settings(self) -> None:
        """Slack is optional, but a half-configured or malformed setup fails
        at startup. Messages name variables only, never values."""
        required = {
            "SLACK_CLIENT_ID": self.slack_client_id,
            "SLACK_CLIENT_SECRET": self.slack_client_secret,
            "SLACK_REDIRECT_URI": self.slack_redirect_uri,
            "SLACK_TOKEN_ENCRYPTION_KEY": self.slack_token_encryption_key,
        }
        provided = [name for name, value in required.items() if value]
        if not provided:
            return
        missing = [name for name, value in required.items() if not value]
        if missing:
            raise ValueError(
                "Slack is partially configured; also set: " + ", ".join(missing)
            )

        # Imported here to keep settings importable without the crypto module's deps.
        from app.security.token_crypto import CredentialCryptoError, TokenCipher

        try:
            TokenCipher.from_encoded(self.slack_token_encryption_key.get_secret_value())
        except CredentialCryptoError:
            raise ValueError(
                "SLACK_TOKEN_ENCRYPTION_KEY must be URL-safe base64 of exactly 32 bytes"
            ) from None
        if self.environment == Environment.PRODUCTION and not self.slack_redirect_uri.startswith(
            "https://"
        ):
            raise ValueError("SLACK_REDIRECT_URI must use https:// in production")

    @property
    def slack_configured(self) -> bool:
        return all(
            (
                self.slack_client_id,
                self.slack_client_secret,
                self.slack_redirect_uri,
                self.slack_token_encryption_key,
            )
        )

    @property
    def frontend_redirect_base(self) -> str:
        base = self.frontend_base_url or (
            self.cors_origin_list[0] if self.cors_origin_list else "http://localhost:3000"
        )
        return base.rstrip("/")

    @property
    def cors_origin_list(self) -> List[str]:
        # Browsers send the Origin header without a trailing slash, so a value
        # pasted as "https://app.example.com/" would otherwise never match.
        origins = (o.strip().rstrip("/") for o in self.cors_origins.split(","))
        return [o for o in origins if o]

    def get_database_url(self) -> Optional[str]:
        if self.database_url:
            return self.database_url
        elif self.environment != Environment.PRODUCTION:
            return f"sqlite+aiosqlite:///./lumora_{self.environment}.db"
        else:
            raise ValueError("DATABASE_URL must be set in production")

    @property
    def max_document_size_bytes(self) -> int:
        return self.max_document_size_mb * 1024 * 1024

    def is_production(self) -> bool:
        return self.environment == Environment.PRODUCTION

    def is_development(self) -> bool:
        return self.environment == Environment.DEVELOPMENT

    def configure_logging(self) -> None:
        import logging

        if self.is_production():
            logging.basicConfig(level=logging.WARNING)
        elif self.is_development():
            logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
        else:
            logging.basicConfig(level=logging.DEBUG)

    @classmethod
    def get_instance(cls) -> "Settings":
        return cls()