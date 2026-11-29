# Synthetic seat model training

The Vertex job generates training telemetry from a validated prior bundle. See the [worker guide](README.md) and [prior input guide](src/zellovest_workers/ml/priors/README.md) for setup and limitations.

Use **Train seat model on Vertex AI** to fit priors in Cloud Run from datasets staged in GCS and then train on Vertex. Select `shadow_only` to retain the challenger without changing the model used by forecasting. The workflow waits for both jobs and reports failures.

The **Train seat model with explicit bootstrap priors** workflow publishes the packaged assumed bundle into `GCS_ML_SYNTH`, which must differ from the production model bucket. Synthetic metrics and estimated savings are diagnostics, not proof of customer accuracy or realized savings. Review the generated run's validation report, manifest, metrics, and provenance before using its artifacts.

For local experiments, run `python -m zellovest_workers.ml.pipeline --local-dir .local-ml` from an environment containing the worker and shared packages. This writes generated tables, features, and validation files locally and does not publish a model. Customer predictions continue to use the BigQuery feature pipeline and analytics Celery worker.
