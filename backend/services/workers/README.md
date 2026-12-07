# zellovest-workers

## Seat forecasting

### Synthetic product forecast demo

The License forecasting page can calculate simulated forecasts for current contract
lines with renewals in the next 120 days. On the Renewals page an individual later
contract can also be calculated. Each calculation uses a reproducible synthetic
scenario with approximately 100 employees per contract line, generated assignments,
login history, pricing and penalty assumptions. These are illustrative data, not
observed employee or license counts. Results are stored separately in
`synthetic_product_forecasts` and keyed to the current contract line and term.
Run Alembic migration `0030_synthetic_product_forecasts` before enabling this flow.

The analytics worker and Redis must be running. A trained model and its metadata
must be published under `models/latest/` in `GCS_ML_BUCKET`, or in `GCS_ML_SYNTH`
when `SEAT_SYNTHETIC_MODE=true`. Inference uses the existing model loader and
commitment optimizer; it does not require an Okta connection or BigQuery feature
refresh. Model horizons above 120 days are extrapolations and are labeled in the UI.
Every current contract term is included; review extracted line descriptions and
confirm which lines represent seat-based licenses. The simulated price and
penalty assumptions are not extracted contract terms.

The tenant-scoped inventory command
`python -m zellovest_workers.ml.forecast_contract_inventory --tenant-id <tenant>` lists
current lines without creating employees, assignments, or forecasts. Configure
the application database connection before running it.

The PRD's deterministic/ML split is implemented under `zellovest_workers.ml`. Training data is
generated from statistical priors, with an assumed bootstrap bundle until public source datasets
are extracted. Synthetic holdout metrics do not establish customer accuracy.

### Pipeline stages

| Stage | Where | Code |
| --- | --- | --- |
| 1. Raw benchmark datasets | GCS (`ML_RAW_PREFIX`) | `ml/gcs_artifacts.py` (`stage_raw_datasets`) |
| 2. Fit priors | Cloud Run Job | `ml/extraction_job.py` → `ml/priors/extract.py` |
| 3. Extracted priors | GCS (`ML_PRIORS_PREFIX`) | `ml/gcs_artifacts.py` (`publish_priors`) |
| 4. Load + validate priors | Vertex AI custom training | `ml/pipeline.py`, `ml/priors/registry.py` |
| 5. Generate relational tables | Vertex AI custom training | `ml/benchmark_generator.py` |
| 6. Features + dataset validation | Vertex AI custom training | `ml/dataset.py` |
| 7. Train + evaluate | Vertex AI custom training | `ml/train_vertex.py` |
| 8. Experiment tracking | Vertex AI Experiments | `ml/experiments.py` |
| 9. Dataset + model artifacts | GCS (`ML_DATASET_PREFIX`, `models/`) | `ml/gcs_artifacts.py`, `ml/train_vertex.py` |
| 10. Production inference | Analytics Celery worker | `tasks/seat_forecasting.py` |
| 11. Prediction storage | PostgreSQL (`seat_forecasts`) | `tasks/seat_forecasting.py` |

`ml/sql/` still defines Bronze → Silver → Gold BigQuery transformations
(`01_bronze_okta_logs.sql` → `03_gold_seat_features.sql`) and delayed outcome evaluation
(`04_gold_prediction_evaluation.sql`) for *real* customer telemetry. `ml/feature_pipeline.py`
renders the documented `{{...}}` placeholders and executes them in order.

### Priors

`ml/priors/schema.py` defines the parameter bundle with semantic validators (shares sum to one,
strictly increasing hazard edges, signed logistic coefficients) and `extra="forbid"` so adding a
field without bumping `schema_version` fails loudly. `ml/priors/extract.py` fits HR, churn, and
subscription/usage sources; `ml/priors/v1.json` is the packaged bootstrap bundle.

The committed `v1.json` is currently a **bootstrap** bundle generated from `PriorBundle.defaults()`
(provenance `bootstrap_defaults`); the registry logs `priors_are_bootstrap_defaults` until
`extract.py` has been run against the raw datasets and the result republished.

`ml/priors/registry.py` owns the load contract:

| Scenario | `strict=False` | `strict=True` |
| --- | --- | --- |
| Valid priors file | validated bundle | validated bundle |
| Missing priors file | defaults | raise |
| Invalid statistical parameters | defaults | raise |
| Unsupported schema version | defaults | raise |
| Corrupted JSON file | defaults | raise |
| Permission or read error | defaults + error log | raise |

Training loads priors strictly; `--allow-default-priors` is an explicit development escape hatch.
Inference loads the published model and fails if required artifacts are unavailable. See the
[prior input guide](src/zellovest_workers/ml/priors/README.md) for assumptions and setup.

### Commands

```powershell
# Fit priors from raw datasets and publish them (stage 2-3)
python -m zellovest_workers.ml.extraction_job --dataset-id benchmark-v1

# Publish the bundle shipped with the image (bootstrap / isolated buckets)
python -m zellovest_workers.ml.extraction_job --publish-packaged

# Verify raw dataset headers before the first real fit
python -m zellovest_workers.ml.priors.extract --check-columns --kaggle-dir data/kaggle

# Run stages 4-9 locally against a directory instead of GCS
python -m zellovest_workers.ml.pipeline --local-dir .local-ml --dataset-id benchmark-v1

# Submit the Vertex pipeline job
python -m zellovest_workers.ml.vertex_training --dataset-id benchmark-v1 --shadow-only --wait
```

Other modules:

- `ml/evaluation.py` logs seat-level predictions to BigQuery (`gold_seat_prediction_logs`) and joins matured renewals to compute online AUC, Brier, ECE, and realized financial regret in `ml_model_metrics`.
- `ml/monitoring.py` + `tasks/ml_ops.py` run scheduled PSI/sentinel drift checks against `baseline_stats.json`, persist `ml_drift_reports`, and trigger continuous retraining on Vertex AI when `ML_AUTO_RETRAIN_ENABLED=true`.
- `ml/optimizer.py` uses exact Poisson-binomial demand convolved with Poisson headcount growth plus the penalty-aware newsvendor critical fractile. A higher true-up penalty therefore yields an equal or higher commitment.
- `tasks/seat_forecasting.py` provides `zellovest.workers.tasks.forecasting.run_seat_forecast`; it SHA-256-verifies the cached GCS model, writes immutable tenant-scoped `seat_forecasts` rows keyed per horizon, and logs seat-level predictions.

Set `GOOGLE_APPLICATION_CREDENTIALS`, `GOOGLE_CLOUD_PROJECT`, `GCS_ML_BUCKET`, `GCS_RAW_BUCKET`, `SEAT_DATASET_ID`, and `TENANT_ID` in `backend/.env` (see `.env.example`). Successful Okta batch syncs that write log records enqueue a Bronze-to-Gold refresh on the analytics queue. The License forecasting page can also refresh features and run forecasts on demand. These paths require the analytics worker and Redis; they do not require Cloud Scheduler. The raw bucket and BigQuery tables must be isolated for the configured `TENANT_ID`: the refresh rejects other tenants because the SQL replaces shared tables and assigns raw Okta logs to that tenant.

The feature refresh requires `raw/okta_logs/` and `raw/license_contracts/` in the configured raw bucket, using `sync=<id>/*.jsonl.gz` partitions. `raw/license_assignments/` and `raw/hris_employees/` are optional; absent feeds are represented by empty Bronze tables so contract renewals still reach Gold. A vendor with no Gold seat rows, incomplete assignment coverage, or Okta login coverage below `SEAT_MIN_OKTA_LOGIN_COVERAGE` (default `0.30`) receives a contract-based low-confidence forecast using only active assignment counts observed in PostgreSQL. When no assignments are observed, the forecast records zero and flags the missing assignment source rather than inventing a seat count. Forecast records expose `method`, `data_quality`, and `forecast_confidence_tier`. Missing Okta or contract data still fails the refresh; an Okta sync can complete successfully while optional feeds are unavailable. The page refreshes eligible vendor/department forecasts for the four supported horizons. Forecast records are not product-specific. Only a model promoted under `models/latest/` is used for eligible ML inference.

### GitHub Actions

`.github/workflows/ci.yaml` runs forecasting and frontend checks, builds all runtime images on pull requests, and publishes commit-SHA images to Artifact Registry after a successful push to `main`. `.github/workflows/cd-deploy.yaml` waits for approval in the GitHub `production` environment, then updates the configured Compose VM over IAP/OS Login. Run `CD production` manually with an existing 40-character commit SHA to redeploy or roll back to that image set. `.github/workflows/ml-train.yaml` is manually dispatched to submit the Vertex pipeline job for a dataset identity; `.github/workflows/ml-train-synthetic.yaml` does the same against an isolated synthetic bucket after publishing the packaged priors. No performance-triggered retraining is configured beyond the drift/CT task.

Configure these GitHub repository **variables** (or secrets) before enabling the workflows. WIF provider names are identifiers, so repository variables are usually easiest to manage.

- Image publishing and training workflows: `GCP_PROJECT_ID`, `GCP_WIF_PROVIDER`, `GCP_SERVICE_ACCOUNT`, `GCP_ARTIFACT_REGISTRY_LOCATION`, and `GCP_ARTIFACT_REGISTRY_REPOSITORY`.
- Deployment workflow: `GCP_VM_WIF_PROVIDER` and `GCP_VM_SERVICE_ACCOUNT` identify the GitHub deployer, plus `GCP_VM_NAME`, `GCP_VM_ZONE`, and `GCP_DEPLOY_DIR`. Configure a required reviewer on the `production` environment. The VM needs Docker Compose and `gcloud`, its app `.env`, a host credential file for GCP integrations, and an attached runtime service account with Artifact Registry Reader access.
- Training workflows: `GCS_RAW_BUCKET`, `GCS_ML_BUCKET`, `GCS_ML_SYNTH` for isolated bootstrap runs, `CLOUD_RUN_EXTRACTION_SERVICE_ACCOUNT`, `VERTEX_TRAINING_SERVICE_ACCOUNT`, and optionally `VERTEX_AI_REGION`, `CLOUD_RUN_EXTRACTION_JOB`, and `VERTEX_TRAINING_MACHINE_TYPE`.

Set up Google Workload Identity Federation to trust this GitHub repository/ref. `GCP_SERVICE_ACCOUNT` is used by GitHub to publish images and submit pipeline jobs. `GCP_VM_SERVICE_ACCOUNT` is a separate GitHub deployer identity: grant it Compute OS Admin Login at project scope, IAP-secured Tunnel User on the VM or project, and Service Account User on the VM's attached runtime service account. The VM-attached identity supplies credentials to Docker image pulls and application code. If reusing `GCP_SERVICE_ACCOUNT` as that runtime identity, it also needs the runtime roles and will retain its image-publishing permissions; a dedicated runtime identity is narrower. The extraction job needs raw-bucket read and ML-bucket write; the Vertex training identity needs ML-bucket read/write plus Vertex Experiments write. No service-account key is stored in GitHub. Celery workers only read the approved model from GCS for batch inference.

Workers 4–7 (Celery): ingestion (Ramp/Okta), document OCR & extraction, AP audit & reconciliation (deterministic), maverick spend ML, zombie license analytics. Queues: ingestion_tasks, document_tasks, analytics_tasks.
