"""Central application settings loaded from environment.

All secrets are fail-fast validated at startup via pydantic-settings.
Single-tenant isolation: each deployment owns its database; ``tenant_id``
uniqueness guards against duplicate rows within the instance.
"""

from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Absolute path to backend/.env so settings load regardless of the
# process working directory (uvicorn/pytest CWD varies between runs).
_BACKEND_ENV_FILE = Path(__file__).resolve().parents[3] / ".env"


class Settings(BaseSettings):
    """Environment-driven configuration for all microservices."""

    model_config = SettingsConfigDict(env_file=(str(_BACKEND_ENV_FILE), ".env"), extra="ignore")

    # Environment
    environment: str = Field(default="local")

    # Database
    database_url: str = Field(alias="DATABASE_URL")
    async_database_url: str = Field(alias="ASYNC_DATABASE_URL")

    # Redis / Celery
    redis_url: str = Field(alias="REDIS_URL")
    celery_queue: str = Field(default="integration_tasks", alias="CELERY_QUEUE")

    # Ramp OAuth / API
    ramp_client_id: str = Field(alias="RAMP_CLIENT_ID")
    ramp_client_secret: str = Field(alias="RAMP_CLIENT_SECRET")
    ramp_auth_url: str = Field(alias="RAMP_AUTH_URL")
    ramp_token_url: str = Field(alias="RAMP_TOKEN_URL")
    ramp_api_base_url: str = Field(alias="RAMP_API_BASE_URL")
    ramp_redirect_uri: str = Field(alias="RAMP_REDIRECT_URI")
    ramp_webhook_secret: str = Field(alias="RAMP_WEBHOOK_SECRET")
    ramp_webhook_signature_header: str = Field(
        default="X-Ramp-Signature", alias="RAMP_WEBHOOK_SIGNATURE_HEADER"
    )

    # Okta API
    okta_domain: str = Field(default="", alias="OKTA_DOMAIN")
    okta_api_token: str = Field(default="", alias="OKTA_API_TOKEN")
    # Okta OAuth app (per-tenant Connect flow; also used by workers to
    # refresh expiring Bearer tokens without asking the user to reconnect).
    okta_client_id: str = Field(default="", alias="OKTA_CLIENT_ID")
    okta_client_secret: str = Field(default="", alias="OKTA_CLIENT_SECRET")

    # Google Drive OAuth (per-tenant Connect flow). Workers use the app
    # credentials to refresh expiring access tokens in place.
    google_drive_client_id: str = Field(default="", alias="GOOGLE_DRIVE_CLIENT_ID")
    google_drive_client_secret: str = Field(default="", alias="GOOGLE_DRIVE_CLIENT_SECRET")
    google_drive_token_url: str = Field(
        default="https://oauth2.googleapis.com/token", alias="GOOGLE_DRIVE_TOKEN_URL"
    )
    google_drive_folder_ids: str = Field(default="", alias="GOOGLE_DRIVE_FOLDER_IDS")

    # Token encryption: base64-encoded 32-byte key for AES-256-GCM.
    credentials_encryption_key: str = Field(alias="CREDENTIALS_ENCRYPTION_KEY")

    # OAuth state TTL (seconds)
    oauth_state_ttl_seconds: int = Field(default=600, alias="OAUTH_STATE_TTL_SECONDS")

    # Object storage — GCS raw bucket (bronze lake). GCP-only: all
    # cloud storage is Google Cloud Storage.
    gcs_raw_bucket: str = Field(alias="GCS_RAW_BUCKET")
    gcs_ml_bucket: str = Field(default="", alias="GCS_ML_BUCKET")
    gcs_raw_synth: str = Field(default="", alias="GCS_RAW_SYNTH")
    gcs_ml_synth: str = Field(default="", alias="GCS_ML_SYNTH")
    seat_synthetic_mode: bool = Field(default=False, alias="SEAT_SYNTHETIC_MODE")
    google_cloud_project: str = Field(default="", alias="GOOGLE_CLOUD_PROJECT")
    bigquery_bronze_dataset: str = Field(
        default="zellovest_bronze", alias="BIGQUERY_BRONZE_DATASET"
    )
    bigquery_silver_dataset: str = Field(
        default="zellovest_silver", alias="BIGQUERY_SILVER_DATASET"
    )
    bigquery_gold_dataset: str = Field(default="zellovest_gold", alias="BIGQUERY_GOLD_DATASET")
    bigquery_seat_features_table: str = Field(
        default="gold_seat_features", alias="BIGQUERY_SEAT_FEATURES_TABLE"
    )
    bigquery_seat_prediction_logs_table: str = Field(
        default="gold_seat_prediction_logs", alias="BIGQUERY_SEAT_PREDICTION_LOGS_TABLE"
    )
    vertex_ai_region: str = Field(default="us-central1", alias="VERTEX_AI_REGION")
    vertex_training_image_uri: str = Field(default="", alias="VERTEX_TRAINING_IMAGE_URI")
    vertex_model_serving_image_uri: str = Field(default="", alias="VERTEX_MODEL_SERVING_IMAGE_URI")
    seat_model_cache_dir: str = Field(default="/tmp/models", alias="SEAT_MODEL_CACHE_DIR")
    seat_default_trueup_penalty_rate: float = Field(
        default=0.25, alias="SEAT_DEFAULT_TRUEUP_PENALTY_RATE"
    )
    seat_min_okta_login_coverage: float = Field(
        default=0.30, alias="SEAT_MIN_OKTA_LOGIN_COVERAGE"
    )
    ml_auto_retrain_enabled: bool = Field(default=False, alias="ML_AUTO_RETRAIN_ENABLED")
    ml_psi_warning_threshold: float = Field(default=0.10, alias="ML_PSI_WARNING_THRESHOLD")
    ml_psi_critical_threshold: float = Field(default=0.25, alias="ML_PSI_CRITICAL_THRESHOLD")
    ml_online_brier_threshold: float = Field(default=0.08, alias="ML_ONLINE_BRIER_THRESHOLD")
    ml_online_ece_threshold: float = Field(default=0.06, alias="ML_ONLINE_ECE_THRESHOLD")
    ml_min_retrain_labels: int = Field(default=500, alias="ML_MIN_RETRAIN_LABELS")
    ml_retrain_cadence_days: int = Field(default=30, alias="ML_RETRAIN_CADENCE_DAYS")
    seat_dataset_id: str = Field(default="benchmark-v1", alias="SEAT_DATASET_ID")
    ml_raw_prefix: str = Field(default="ml/raw", alias="ML_RAW_PREFIX")
    ml_priors_prefix: str = Field(default="ml/priors", alias="ML_PRIORS_PREFIX")
    ml_dataset_prefix: str = Field(default="ml/datasets", alias="ML_DATASET_PREFIX")
    gcs_signed_url_expiry_secs: int = Field(default=900, alias="GCS_SIGNED_URL_EXPIRY_SECS")
    gcs_max_upload_bytes: int = Field(default=52428800, alias="GCS_MAX_UPLOAD_BYTES")
    google_application_credentials: str | None = Field(
        default=None, alias="GOOGLE_APPLICATION_CREDENTIALS"
    )

    @property
    def raw_bucket(self) -> str:
        """Return the GCS raw bucket"""
        return self.gcs_raw_bucket

    # Vector DB
    vector_db_url: str = Field(default="", alias="VECTOR_DB_URL")
    vector_db_api_key: str = Field(default="", alias="VECTOR_DB_API_KEY")
    qdrant_url: str = Field(default="http://localhost:6333", alias="QDRANT_URL")
    qdrant_collection: str = Field(
        default="zellovest_documents", alias="QDRANT_COLLECTION"
    )
    qdrant_mirror_collection: str = Field(default="", alias="QDRANT_MIRROR_COLLECTION")
    rag_rerank_model: str = Field(default="rerank-3-lite", alias="RAG_RERANK_MODEL")
    rag_rerank_url: str = Field(
        default="https://api.voyageai.com/v1/rerank", alias="RAG_RERANK_URL"
    )
    qdrant_software_catalog_collection: str = Field(
        default="software_capabilities", alias="QDRANT_SOFTWARE_CATALOG_COLLECTION"
    )
    qdrant_contract_products_collection: str = Field(
        default="contract_software_products", alias="QDRANT_CONTRACT_PRODUCTS_COLLECTION"
    )
    qdrant_api_key: str = Field(default="", alias="QDRANT_API_KEY")
    voyage_api_key: str = Field(default="", alias="VOYAGE_API_KEY")
    voyage_model: str = Field(default="voyage-3-large", alias="VOYAGE_MODEL")
    voyage_api_url: str = Field(
        default="https://api.voyageai.com/v1/embeddings", alias="VOYAGE_API_URL"
    )

    # LLM / AI
    openai_api_key: str = Field(default="", alias="OPENAI_API_KEY")
    anthropic_api_key: str = Field(default="", alias="ANTHROPIC_API_KEY")
    llm_model: str = Field(default="gpt-4-turbo", alias="LLM_MODEL")

    # Document AI
    document_ai_project_id: str = Field(default="1080160888424")
    document_ai_location: str = Field(default="asia-south1", alias="DOCUMENT_AI_LOCATION")
    document_ai_processor_id: str = Field(
        default="e38952ab29fc489b", alias="DOCUMENT_AI_PROCESSOR_ID"
    )

    # Jev AI (TypeSafe AI) document classification via OpenRouter Decisions API.
    jev_api_key: str = Field(default="", alias="OPENROUTER_API_KEY")
    jev_api_url: str = Field(
        default="https://openrouter.ai/api/alpha/decisions", alias="JEV_API_URL"
    )
    jev_model: str = Field(default="typesafe/jev-1.14", alias="JEV_MODEL")
    jev_timeout_seconds: float = Field(default=30.0, alias="JEV_TIMEOUT_SECONDS")

    # Groq — fast LLM inference for structured extraction (invoice/PO/contract).
    groq_api_key: str = Field(default="", alias="GROQ_API_KEY")
    groq_api_url: str = Field(
        default="https://api.groq.com/openai/v1/chat/completions", alias="GROQ_API_URL"
    )
    groq_model: str = Field(default="openai/gpt-oss-120b", alias="GROQ_MODEL")
    groq_timeout_seconds: float = Field(default=60.0, alias="GROQ_TIMEOUT_SECONDS")

    # Ingestion tuning
    poll_batch_size: int = Field(default=100, alias="POLL_BATCH_SIZE")
    rate_limit_rps: float = Field(default=5.0, alias="RATE_LIMIT_RPS")
    api_v1_prefix: str = Field(default="/api/v1", alias="API_V1_PREFIX")

    # JWT
    jwt_secret_key: str = Field(alias="JWT_SECRET_KEY")
    jwt_algorithm: str = Field(default="HS256", alias="JWT_ALGORITHM")
    jwt_expire_minutes: int = Field(default=60, alias="JWT_EXPIRE_MINUTES")

    @field_validator("gcs_signed_url_expiry_secs")
    @classmethod
    def _validate_expiry_secs(cls, value: int) -> int:
        """Ensure signed-URL expiry is a positive duration."""
        if value <= 0:
            raise ValueError("GCS_SIGNED_URL_EXPIRY_SECS must be positive")
        return value

    @field_validator("gcs_max_upload_bytes")
    @classmethod
    def _validate_max_upload_bytes(cls, value: int) -> int:
        """Ensure max upload size is a positive byte count."""
        if value <= 0:
            raise ValueError("GCS_MAX_UPLOAD_BYTES must be positive")
        return value

    @field_validator("seat_default_trueup_penalty_rate")
    @classmethod
    def _validate_trueup_penalty_rate(cls, value: float) -> float:
        """Ensure the default true-up surcharge is not negative."""
        if value < 0:
            raise ValueError("SEAT_DEFAULT_TRUEUP_PENALTY_RATE must be non-negative")
        return value

    @field_validator("seat_min_okta_login_coverage")
    @classmethod
    def _validate_seat_login_coverage(cls, value: float) -> float:
        """Require the inference coverage threshold to be a valid proportion."""
        if not 0.0 <= value <= 1.0:
            raise ValueError("SEAT_MIN_OKTA_LOGIN_COVERAGE must be between 0 and 1")
        return value

    @field_validator("credentials_encryption_key")
    @classmethod
    def _validate_key_length(cls, value: str) -> str:
        """Ensure the decoded key is exactly 32 bytes (AES-256)."""
        import base64

        try:
            raw = base64.b64decode(value)
        except Exception as exc:
            raise ValueError("CREDENTIALS_ENCRYPTION_KEY must be valid base64") from exc
        if len(raw) != 32:
            raise ValueError("CREDENTIALS_ENCRYPTION_KEY must decode to 32 bytes")
        return value


class MLRuntimeSettings(BaseSettings):
    """Minimal configuration for standalone ML jobs and CI orchestration."""

    model_config = SettingsConfigDict(
        env_file=(str(_BACKEND_ENV_FILE), ".env"), extra="ignore"
    )

    google_cloud_project: str = Field(default="", alias="GOOGLE_CLOUD_PROJECT")
    google_application_credentials: str | None = Field(
        default=None, alias="GOOGLE_APPLICATION_CREDENTIALS"
    )
    gcs_raw_bucket: str = Field(default="", alias="GCS_RAW_BUCKET")
    gcs_ml_bucket: str = Field(default="", alias="GCS_ML_BUCKET")
    gcs_raw_synth: str = Field(default="", alias="GCS_RAW_SYNTH")
    gcs_ml_synth: str = Field(default="", alias="GCS_ML_SYNTH")
    seat_synthetic_mode: bool = Field(default=False, alias="SEAT_SYNTHETIC_MODE")
    bigquery_bronze_dataset: str = Field(
        default="zellovest_bronze", alias="BIGQUERY_BRONZE_DATASET"
    )
    bigquery_silver_dataset: str = Field(
        default="zellovest_silver", alias="BIGQUERY_SILVER_DATASET"
    )
    bigquery_gold_dataset: str = Field(
        default="zellovest_gold", alias="BIGQUERY_GOLD_DATASET"
    )
    bigquery_seat_features_table: str = Field(
        default="gold_seat_features", alias="BIGQUERY_SEAT_FEATURES_TABLE"
    )
    bigquery_seat_prediction_logs_table: str = Field(
        default="gold_seat_prediction_logs", alias="BIGQUERY_SEAT_PREDICTION_LOGS_TABLE"
    )
    vertex_ai_region: str = Field(default="us-central1", alias="VERTEX_AI_REGION")
    vertex_training_image_uri: str = Field(default="", alias="VERTEX_TRAINING_IMAGE_URI")
    vertex_model_serving_image_uri: str = Field(
        default="", alias="VERTEX_MODEL_SERVING_IMAGE_URI"
    )
    seat_default_trueup_penalty_rate: float = Field(
        default=0.25, alias="SEAT_DEFAULT_TRUEUP_PENALTY_RATE"
    )
    ml_auto_retrain_enabled: bool = Field(default=False, alias="ML_AUTO_RETRAIN_ENABLED")
    ml_psi_warning_threshold: float = Field(default=0.10, alias="ML_PSI_WARNING_THRESHOLD")
    ml_psi_critical_threshold: float = Field(default=0.25, alias="ML_PSI_CRITICAL_THRESHOLD")
    ml_online_brier_threshold: float = Field(default=0.08, alias="ML_ONLINE_BRIER_THRESHOLD")
    ml_online_ece_threshold: float = Field(default=0.06, alias="ML_ONLINE_ECE_THRESHOLD")
    ml_min_retrain_labels: int = Field(default=500, alias="ML_MIN_RETRAIN_LABELS")
    ml_retrain_cadence_days: int = Field(default=30, alias="ML_RETRAIN_CADENCE_DAYS")
    seat_dataset_id: str = Field(default="benchmark-v1", alias="SEAT_DATASET_ID")
    ml_raw_prefix: str = Field(default="ml/raw", alias="ML_RAW_PREFIX")
    ml_priors_prefix: str = Field(default="ml/priors", alias="ML_PRIORS_PREFIX")
    ml_dataset_prefix: str = Field(default="ml/datasets", alias="ML_DATASET_PREFIX")


@lru_cache
def get_settings() -> Settings:
    """Return cached settings instance (fail-fast on missing secrets)."""
    return Settings()  # type: ignore[call-arg]
