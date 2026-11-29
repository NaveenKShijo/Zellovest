# Seat forecasting priors

The independent sources are fitted separately. Only aggregate parameters are combined; no cross-dataset row join is attempted. The packaged `v1.json` is explicitly `bootstrap_defaults`: its numbers are assumptions, not measured statistics. Strict loading accepts that valid file and logs a warning; missing, corrupt, unreadable, unsupported or invalid files fail strict loading.

| Source | Contribution | Provenance and limits |
| --- | --- | --- |
| Huebner HR | Department mix, termination hazard and tenure curve | One company's real HR records; verify the current license and snapshot date. Rates are not universal. |
| Customer churn simulation | Recency, usage and optional support/spend logit slopes | Synthetic; no department or employee tenure. Department coefficient is assumed and tenure slope is derived from HR. Verify the exact source's license. |
| RavenStack subscription/usage simulation | Weekly usage shape, pricing, cancellation decay when cancellation dates exist | Synthetic, useful for shape rather than real-world levels. Verify the license. Without seat identities utilization is assumed. |

Assignment delay, drift, persona mapping and the target retention rate are modeled assumptions. The HR snapshot defaults to the most recent observed hire or termination; pass `--snapshot-date` to specify the observation cutoff. Cancelled-subscription events are needed to estimate decay; absent evidence is recorded as an assumption. Check the license before redistributing raw data or derived aggregates.

Place CSVs locally under `data/kaggle/` (gitignored), using these paths, or upload under `gs://<raw-bucket>/ml/raw/<dataset-id>/` with the same paths:

```text
hr/human_resources.csv
churn/customer_churn.csv
saas/subscriptions.csv
saas/feature_usage.csv
saas/churn_events.csv       # optional; needs subscription_id and a cancellation date
```

From the worker directory in a configured environment, check headers and fit a local bundle:

```powershell
python -m zellovest_workers.ml.priors.extract --kaggle-dir ../../../data/kaggle --check-columns
python -m zellovest_workers.ml.priors.extract --kaggle-dir ../../../data/kaggle --snapshot-date 2020-01-01 --target-retention-rate 0.70 --out ./priors.json
```

Use the actual source observation date. Header checks fail on missing required columns. The Cloud Run job records source hashes and stores the bundle by digest. Run manifests include the exact priors, seed, reference date, table hashes and feature data. Avoid reusing an explicit run ID. Configure GCS, Cloud Run and Vertex permissions and service accounts before executing the workflow.

The generator draws latent activity and creates SSO events before deriving labels: an employee is retained only when active at renewal and having at least two successful logins in the preceding 30 days. Training features are computed at each earlier horizon; forecasting uses Gold SQL for customer data. Tests check parameter recovery and an independent simulated event distribution. `python -m zellovest_workers.ml.validation --sensitivity --out sensitivity.json` measures ranking and recommendation changes across assumptions. Compare real holdout marginals only after aligning source grain and units, using `--synthetic-features` and `--holdout-features` Parquet files. Failed thresholds are not validated accuracy.

A local bootstrap diagnostic on 2026-11-29, using one generated training tenant and four combinations of decay midpoint and cost spread (0.7× and 1.3×), failed the initial sensitivity gate. Feature-importance rank correlations were 0.89–0.95, but mean relative seat recommendations changed by up to 20.3%, above the 10% diagnostic threshold. This small synthetic run does not demonstrate robustness. Repeat it with representative fitted priors and independently evaluated renewal outcomes before relying on recommendations.
