"""BigQuery Bronze-to-Gold feature refresh for seat forecasting."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from zellovest_shared.config import MLRuntimeSettings
from zellovest_shared.logging_conf import get_logger

logger = get_logger(__name__)
SQL_DIRECTORY = Path(__file__).resolve().parent / "sql"
SQL_FILES = (
    "01_bronze_okta_logs.sql",
    "02_silver_user_activity.sql",
    "03_gold_seat_features.sql",
)
REQUIRED_RAW_FEEDS = ("okta_logs", "license_contracts")
OPTIONAL_RAW_FEEDS = ("license_assignments", "hris_employees")
RAW_FEEDS = REQUIRED_RAW_FEEDS + OPTIONAL_RAW_FEEDS


@dataclass(frozen=True, slots=True)
class FeaturePipelineConfig:
    """Configuration for an ELT feature refresh."""

    project_id: str
    tenant_id: str
    gcs_raw_bucket: str
    bronze_dataset: str
    silver_dataset: str
    gold_dataset: str
    bq_location: str
    default_trueup_penalty_rate: float
    raw_prefix: str = "raw"

    @classmethod
    def from_environment(cls, *, tenant_id: str | None = None) -> FeaturePipelineConfig:
        """Load feature pipeline settings from application environment."""
        settings = MLRuntimeSettings()
        resolved_tenant = str(tenant_id or os.getenv("TENANT_ID") or "").strip()
        synthetic = settings.seat_synthetic_mode
        raw_bucket = settings.gcs_raw_synth if synthetic else settings.gcs_raw_bucket
        required = {
            "GOOGLE_CLOUD_PROJECT": settings.google_cloud_project,
            "GCS_RAW_SYNTH" if synthetic else "GCS_RAW_BUCKET": raw_bucket,
            "TENANT_ID": resolved_tenant,
        }
        missing = [name for name, value in required.items() if not str(value).strip()]
        if missing:
            raise ValueError(f"missing required pipeline settings: {', '.join(missing)}")
        return cls(
            project_id=settings.google_cloud_project,
            tenant_id=resolved_tenant,
            gcs_raw_bucket=raw_bucket.removeprefix("gs://").rstrip("/"),
            bronze_dataset=settings.bigquery_bronze_dataset,
            silver_dataset=settings.bigquery_silver_dataset,
            gold_dataset=settings.bigquery_gold_dataset,
            bq_location=os.getenv("BIGQUERY_LOCATION", "US"),
            default_trueup_penalty_rate=settings.seat_default_trueup_penalty_rate,
            raw_prefix=os.getenv("SEAT_RAW_PREFIX", "raw").strip("/"),
        )

    def template_values(self, missing_feeds: Sequence[str] = ()) -> dict[str, str]:
        """Return SQL values, replacing absent optional feeds with empty tables."""
        absent = set(missing_feeds)
        optional_ddl: dict[str, str] = {}
        for feed in OPTIONAL_RAW_FEEDS:
            table = f"`{self.project_id}.{self.bronze_dataset}.{feed}`"
            if feed in absent:
                optional_ddl[feed.upper() + "_TABLE_DDL"] = (
                    f"DROP TABLE IF EXISTS {table};\nCREATE TABLE {table} (sync STRING);"
                )
                continue
            optional_ddl[feed.upper() + "_TABLE_DDL"] = f"""DROP TABLE IF EXISTS {table};
CREATE EXTERNAL TABLE
  {table}
WITH PARTITION COLUMNS (sync STRING)
OPTIONS (
  format = 'NEWLINE_DELIMITED_JSON',
  uris = ['gs://{self.gcs_raw_bucket}/{self.raw_prefix}/{feed}/*.jsonl.gz'],
  hive_partition_uri_prefix = 'gs://{self.gcs_raw_bucket}/{self.raw_prefix}/{feed}',
  ignore_unknown_values = TRUE
);"""
        return {
            "PROJECT_ID": self.project_id,
            "TENANT_ID": self.tenant_id,
            "GCS_RAW_BUCKET": self.gcs_raw_bucket,
            "RAW_PREFIX": self.raw_prefix,
            "BRONZE_DATASET": self.bronze_dataset,
            "SILVER_DATASET": self.silver_dataset,
            "GOLD_DATASET": self.gold_dataset,
            "BQ_LOCATION": self.bq_location,
            "DEFAULT_TRUEUP_PENALTY_RATE": str(self.default_trueup_penalty_rate),
            **optional_ddl,
        }


def render_sql(template: str, values: Mapping[str, str]) -> str:
    """Render a checked SQL template and reject unresolved placeholders."""
    rendered = template
    for name, value in values.items():
        rendered = rendered.replace("{{" + name + "}}", value)
    if "{{" in rendered or "}}" in rendered:
        unresolved = sorted(
            part.split("}}", 1)[0] for part in rendered.split("{{")[1:] if "}}" in part
        )
        raise ValueError(f"unresolved SQL template placeholders: {unresolved}")
    return rendered


def validate_raw_feeds(config: FeaturePipelineConfig) -> tuple[str, ...]:
    """Require contract and Okta feeds and return absent optional feed names."""
    from google.cloud import storage

    client = storage.Client(project=config.project_id)
    missing_required: list[str] = []
    missing_optional: list[str] = []
    for feed in RAW_FEEDS:
        prefix = f"{config.raw_prefix}/{feed}/sync="
        blobs = client.list_blobs(config.gcs_raw_bucket, prefix=prefix)
        if not any(
            blob.name[len(prefix):].partition("/")[0]
            and "/" in blob.name[len(prefix):]
            and blob.name.endswith(".jsonl.gz")
            for blob in blobs
        ):
            target = missing_required if feed in REQUIRED_RAW_FEEDS else missing_optional
            target.append(feed)
    if missing_required:
        paths = [
            f"gs://{config.gcs_raw_bucket}/{config.raw_prefix}/{feed}/sync=<id>/<file>.jsonl.gz"
            for feed in missing_required
        ]
        logger.error(
            "seat_feature_required_raw_feeds_missing",
            feeds=missing_required,
            paths=paths,
            tenant_id=config.tenant_id,
        )
        raise ValueError("Missing required raw feeds: " + ", ".join(missing_required))
    if missing_optional:
        logger.warning(
            "seat_feature_optional_raw_feeds_missing",
            feeds=missing_optional,
            tenant_id=config.tenant_id,
            action="building_partial_gold_features",
        )
    return tuple(missing_optional)


def run_feature_pipeline(config: FeaturePipelineConfig) -> list[str]:
    """Execute ordered BigQuery Bronze-to-Gold transformations."""
    from google.cloud import bigquery

    missing_feeds = validate_raw_feeds(config)
    client = bigquery.Client(project=config.project_id, location=config.bq_location)
    completed: list[str] = []
    for filename in SQL_FILES:
        statement = render_sql(
            (SQL_DIRECTORY / filename).read_text(encoding="utf-8"),
            config.template_values(missing_feeds),
        )
        logger.info("seat_feature_sql_started", script=filename, tenant_id=config.tenant_id)
        client.query(statement).result()
        completed.append(filename)
        logger.info("seat_feature_sql_completed", script=filename, tenant_id=config.tenant_id)
    return completed


def scheduled_feature_refresh(request: Any) -> tuple[str, int, dict[str, str]]:
    """HTTP entry point for an authenticated Scheduler-triggered ELT refresh."""
    payload = request.get_json(silent=True) or {}
    tenant_id = str(payload.get("tenant_id") or os.getenv("TENANT_ID", ""))
    completed = run_feature_pipeline(
        FeaturePipelineConfig.from_environment(tenant_id=tenant_id)
    )
    result = {"status": "completed", "tenant_id": tenant_id, "completed_sql_scripts": completed}
    return json.dumps(result), 200, {"Content-Type": "application/json"}
