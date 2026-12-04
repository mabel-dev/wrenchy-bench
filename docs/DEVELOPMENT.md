# Development

How this harness is built, run, and operated.

## How a run happens

The box measures the **Artifact Registry build** of opteryx-core, the wheel
opteryx.app runs, on the fleet's machine family: one `n4a-standard-16` (Google
Axion) in us-east1-b, created fresh for each run. Nothing is built from source.

`daily.yml` runs at 09:00 UTC. It signs in to GCP through the org's GitHub
workload identity pool and calls the launcher, a Cloud Run function
(`infra/gcp/launcher/`). The launcher refuses while an earlier run is alive,
then creates the VM with the startup script from
`gs://opteryx_data/benchmarks/bootstrap/`. It does not check for releases or
compare versions; `latest` is whatever GAR serves. The VM installs the engine
from GAR, syncs the corpora from GCS, runs the suite with
`--require-engine-isa sve2`, writes its bundle to
`gs://opteryx_data/benchmarks/results/runs/<run_id>/` and deletes itself.
`daily.yml` dispatches `collect.yml` with the run id; the collector waits for
`STATUS`, compares against history, publishes telemetry and updates the site.
About 15 minutes from launch to results.

The version and build are recorded per run, so a number is attributable to an
exact release rather than to "whatever main was".

Start a run by hand from the Actions tab (`daily benchmark run`, which takes an
engine version and build), or call the launcher directly:

```bash
curl -X POST https://wrenchy-bench-launcher-762690895289.us-east1.run.app \
  -H "Authorization: Bearer $(gcloud auth print-identity-token)" \
  -H 'Content-Type: application/json' \
  -d '{"engine_version": "0.10.3", "engine_isa": "base"}'
```

To try an uncommitted harness without merging it, upload `git diff` to
`gs://opteryx_data/benchmarks/patches/<name>.patch` and pass
`"harness_patch": "gs://opteryx_data/benchmarks/patches/<name>.patch"`; the run
records `harness_dirty: true`. A direct call is not collected automatically:
dispatch `collect.yml` with its run id.

## Layout

```
queries/            193 vendored .sql files — a benchmark repo owns its queries
  tpch/ job/ h2o/ clickbench/
harness/
  config.py       the eight lines, their corpora, iterations and thresholds
  bench_runner.py the query driver: loads, binds, runs, measures. One per line
  run_suite.py    orchestrates the lines, writes the run bundle
  probe.py        peak RSS / CPU / block I/O — stdlib only
  manifest.py     corpus manifests: build at publish, verify before every run
  schema.py       the opteryx.benchmarks.* table contracts
  report.py       regression detection and the site data
  publish.py      Parquet via rugo, committed through the upload service
corpus/
  convert.py      build the corpora (rugo parquet, and the ClickBench Skene mirror) from upstream parquet, once
  publish.py      manifest, push to GCS, mirror to S3
infra/
  gcp/            terraform for the identities, the launcher (Cloud Run function)
                  and deploy-launcher.sh
  find-run.sh, wait-for-run.sh   the collector's helpers
  main.tf, lambda/   LEGACY: the AWS runner, retired 2026-12-04, not yet destroyed
bootstrap/
  gce-startup.sh  what the VM runs
  user-data.sh    LEGACY: what the EC2 instance ran
site/             the static results browser
docs/PREFLIGHT.md what this still needs from opteryx-core
```

### Why its own driver

`opteryx-core`'s four `tests/performance/*/runner.py` are the record of how the
historical numbers were produced and are left alone. They are also four
drivers with four output shapes, three of which record no result column count
and none of which record resource or engine telemetry. Owning the driver means
one protocol across all eight lines and every column in the results table
populated from the first run.

## Corpora

Stored in **GCS** at `gs://opteryx_data/benchmarks/<version>/` (us-east1),
which the runner reads in the same region (~500 MiB/s). It is also the copy the
engine can query, because **Opteryx has a GCS filesystem and no S3 one**
(`opteryx/connectors/io_systems/`).

`s3://opteryx-bench-corpora/<version>/` is the legacy copy the EC2 runner read,
kept until the AWS side is destroyed. `corpus/publish.py` writes both from the same local
tree, so they carry the same manifest and cannot drift. `v2026-09-skene3` was
copied S3 → GCS on 2026-12-04 and verified: same 532 objects and sizes, and
byte-identical manifests, so corpus hashes stay continuous across the move.

```bash
python corpus/convert.py --checkout ../opteryx-core --all      # build the corpora
python corpus/publish.py --source ../opteryx-core/scratch/job_rugo --name job_rugo
```

## Local use

```bash
python harness/run_suite.py --data-root <dir with testdata/ and scratch/> \
    --out /tmp/bundle --only tpch_sf1 --skip-calibration
python harness/report.py --bundle /tmp/bundle --site-data site/data
python harness/publish.py --bundle /tmp/bundle --dry-run
```

## TPC-H validation and conformance

`queries/tpch/*.sql` are templates over `@NAME@` parameters
(`harness/tpch_params.py`): `BENCH` is what the suite runs, `VALIDATION` is the
spec's Clause 2.4.x.4 set. To check the engine's answers at SF1 against the TPC
answer set (needs `pip install duckdb`):

```bash
cd <dir containing testdata/>
python harness/validate_tpch.py --relation scratch.tpch_1_rugo
```

Known results and why (2026-09-28, local opteryx-core 0.9.143+3596: 21 PASS, 1 DATA):

- **q06** used to FAIL on any wheel without opteryx-core commit `ebf96999`: the
  constant folder computed `0.06 + 0.01` in floating point (0.06999999999999999),
  so `l_discount between 0.06 - 0.01 and 0.06 + 0.01` dropped every 0.07 row
  (75,207,768 vs 123,141,078). Fixed by folding decimal-point literal arithmetic
  exactly. Daily runs on older wheels timed a wrong-result Q6, so its history
  before that release is not comparable.
- **q13 DATA**: the corpora's free-text columns (every comment and address) do
  not match DuckDB's dbgen; keys, numbers, dates and enums are identical.
  Queries that only print a text column are compared with it masked.
- **Deviations from the spec text** (both engine limits, see the query headers):
  q13 (non-equality predicate in ON) and q15 (Appendix B Variant A does not run).
  Q17's `CAST` and the `LIMIT`/`::DATE` syntax are permitted minor modifications.

## Setup

```bash
cd infra/gcp && terraform init
env -u GOOGLE_APPLICATION_CREDENTIALS \
    GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token)" terraform apply
cd ../.. && infra/gcp/deploy-launcher.sh
```

Apply as yourself. Terraform otherwise takes `GOOGLE_APPLICATION_CREDENTIALS`
when it is set, which may be a service account key that cannot (or should not)
manage IAM. Terraform owns the three identities, their roles and grants, and
the startup script in GCS; `deploy-launcher.sh` builds and deploys the launcher
from source and lets the Actions identity invoke it. Changing the startup
script is an apply; changing the launcher is a redeploy.

| Identity | Can |
|---|---|
| `wrenchy-bench-actions` (GitHub, via WIF, this repo only) | invoke the launcher; read `benchmarks/results/` |
| `wrenchy-bench-launcher` (Cloud Run) | create VMs, only as the runner; read the startup script |
| `wrenchy-bench-runner` (the VM) | read the bucket and the wheel repo; write only `benchmarks/results/`; delete only `wrenchy-bench-*` VMs |

Publishing to opteryx.telemetry still reads the opteryx PAT from AWS Secrets
Manager (`ichnos/opteryx-pat`), through the AWS Actions role. That is the last
AWS dependency.

### Runaway protection

Two layers, each covering the other's blind spot: the VM deletes itself when
the run completes, and its own 75-minute watchdog reports the run `failed` and
deletes it if it does not — both assume the guest is responsive. Beneath them,
the launcher sets GCE's `max-run-duration` to 90 minutes with action `DELETE`,
which Compute Engine enforces from outside the guest and assumes nothing. A
guest shutdown alone would only STOP a GCE VM, which is why the box deletes
itself rather than powering off. The collector holds no Compute Engine
permission at all.
