"""The suite definition: eight lines, their corpora, and how each is run.

The single place the suite is described. The corpus publisher, the query
driver, the run orchestrator and the reporter all read it, so a line cannot be
added to the run without also being added to the corpus sync and the results
schema.

Stdlib-only and import-free of opteryx: read on the control side (publishing,
comparison, CI) as well as on the benchmark box.
"""

from __future__ import annotations

from dataclasses import dataclass

# --------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------

# GCS, in us-east1 beside the opteryx.app fleet, is where the corpora live.
#
# The runner moves to the fleet's machine family (N4A / Axion) so it measures
# the Artifact Registry build opteryx.app runs, on the hardware it runs on; the
# VM reads this bucket in-region. It is also the engine-facing copy: Opteryx
# has a GCS filesystem (opteryx/connectors/io_systems/gcs_filesystem.py) and
# NO S3 one, so this is the copy the corpora are queryable from as datasets.
#
# v2026-09-skene3 was copied here from S3 by Storage Transfer Service on
# 2026-12-04 and checked object by object; every MANIFEST.json is byte-identical,
# so corpus hashes are continuous across the move.
#
# The S3 buckets were destroyed with the AWS stack on 2026-12-04. What was only
# there is archived here first: the EC2 runs' result bundles under
# results/runs/, and the retired corpora (v2026-08-skene2, and the
# TPC-H / JOB / H2O Skene mirrors of v2026-09-skene3) under
# archive/s3-corpora/.
#
# All of it moved from gs://opteryx_data/benchmarks/ to this bucket on
# 2026-12-09, same paths minus the benchmarks/ prefix: opteryx_data is for
# Opteryx-managed data only.
GCS_BUCKET = "mabeldev-benchmarks"
GCS_PREFIX = f"gs://{GCS_BUCKET}"

# The same datasets as v2026-08-skene2, rebuilt in skene format v3 (column-major,
# 65,536-row row groups fetched in blocks of 4, files closed at 4 GiB) by
# opteryx-core's dev/parquet_to_skene.py, 2026-09-25. hits_partitioned is the
# same canonical parquet, copied across unchanged.
#
# skene reads a ONE-HOP window — [kVersion-1, kVersion], [2, 3] today — so these
# need the first opteryx-core release after 0.9.139; 0.9.139 and earlier see v3
# and refuse it outright rather than misreading it. The v2 corpora stay readable
# by a v3 engine until a kVersion=4 build ships.
#
# ⛔ A trend break at this prefix is the DATA: new format AND 4x smaller row
# groups (64k vs 262k rows) on every skene line, and `bytes_processed` for skene
# changes meaning with it (see bench_runner.telemetry_columns).
#
# The prefix keeps its "skene3" name although it now also holds the rugo-parquet
# corpora for TPC-H, JOB and H2O (added 2026-10-21, replacing their skene
# mirrors): renaming it would mean copying ~100GB between prefixes for no change
# in the data. Those five lines are renamed instead (tpch_sf1_skene -> tpch_sf1,
# ...), so each starts a clean baseline rather than being compared against skene.
CORPUS_VERSION = "v2026-09-skene3"

# Stock CPython, NOT the free-threaded build. Execution is native and already
# runs with the GIL released, so 3.14t bought nothing; opteryx-core also stopped
# publishing cp314t wheels after 0.9.16.
PYTHON_VERSION = "3.14"


# --------------------------------------------------------------------------
# Corpora
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Corpus:
    """A stored dataset, built once and synced read-only onto the box.

    ``codec`` is carried here and never inferred at run time. The one Skene
    mirror (ClickBench) is lz4 (WriteOptions::for_fast_reads, the
    local-benchmark posture); every parquet corpus is zstd (the storage
    posture). A skene number and a parquet number therefore differ by codec as well as by format, so the
    codec travels with every result row.
    """

    name: str
    dest: str  # path under the opteryx-core checkout
    codec: str
    approx_bytes: int
    # Expected number of top-level tables. A size check alone does not catch a
    # partial corpus: `testdata/tpch_1` shipped with lineitem and none of the
    # other seven tables, and its mirror came out at 246MB — comfortably inside
    # any tolerance around a declared ~300MB, while 20 of the 22 TPC-H queries
    # would have failed on missing tables. The table count catches it exactly.
    tables: int


CORPORA = {
    c.name: c
    for c in (
        # TPC-H, JOB and H2O are rugo-written parquet (zstd, 65,536-row row
        # groups, column-major blocks of 4), rewritten from the upstream files
        # by corpus/convert.py. None of the three stipulates a storage format,
        # so the format is the harness's choice and is not part of a line's
        # name. They sit under scratch/ because testdata/<name>_rugo already
        # means something else in an opteryx-core checkout. Sizes are from
        # local builds of the same layout.
        Corpus("tpch_1_rugo", "scratch/tpch_1_rugo", "zstd", 294_000_000, tables=8),
        Corpus("tpch_10_rugo", "scratch/tpch_10_rugo", "zstd", 3_100_000_000, tables=8),
        Corpus("tpch_100_rugo", "scratch/tpch_100_rugo", "zstd", 32_400_000_000, tables=8),
        Corpus("job_rugo", "scratch/job_rugo", "zstd", 1_500_000_000, tables=21),
        # medium (1e8 rows) only. `small` is 630MB, which sits entirely in page
        # cache on a 32GiB box and measures compute with storage removed — it
        # was the local default and is not carried into the suite.
        Corpus("h2o_rugo", "scratch/h2o_rugo", "zstd", 7_900_000_000, tables=5),
        # ClickBench is a single wide table, so its files sit at the top level
        # rather than under per-table directories.
        #
        # THE CANONICAL UPSTREAM FILES, downloaded from
        # datasets.clickhouse.com/hits_compatible/athena_partitioned/ — the
        # 100 objects ClickBench publishes, used unmodified. It replaced
        # `hits_rugo_262k`, which was the same rows rewritten through rugo's
        # own writer at 262,144 rows per row group. That rewrite made the
        # corpus internally consistent with our writer policy but no longer the
        # published files, which is the opposite of what this line is for: it
        # exists as the unmodified reference for the rewritten and Skene lines.
        Corpus("hits_partitioned", "scratch/hits_partitioned", "zstd", 14_800_000_000, tables=0),
        Corpus("hits_skene", "scratch/hits_skene", "lz4", 12_400_000_000, tables=0),
        # The canonical files rewritten through rugo's own writer at its
        # defaults (zstd, 65,536-row row groups, column-major blocks of 4), one
        # output file per source file — the same data as the ClickBench entry
        # "Opteryx (Parquet, rewritten)", whose load step does this rewrite.
        # A line BESIDE hits_partitioned, not a replacement for it: the
        # canonical line is the unmodified reference.
        Corpus("hits_rugo", "scratch/hits_rugo", "zstd", 8_800_000_000, tables=0),
    )
}


# --------------------------------------------------------------------------
# Suite lines
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Line:
    """One benchmark line. Driven by harness/bench_runner.py, one process each."""

    id: str
    label: str
    benchmark: str  # tpch | job | h2o | clickbench
    scale_factor: str | None
    data_format: str  # skene | parquet
    corpus: str  # key into CORPORA
    relation: str  # dotted dataset name the queries are bound to
    iterations: int
    timeout_s: float

    @property
    def codec(self) -> str:
        return CORPORA[self.corpus].codec

    @property
    def dest(self) -> str:
        return CORPORA[self.corpus].dest


SUITE: list[Line] = [
    Line(
        id="tpch_sf1",
        label="TPC-H SF1",
        benchmark="tpch",
        scale_factor="1",
        data_format="parquet",
        corpus="tpch_1_rugo",
        relation="scratch.tpch_1_rugo",
        iterations=5,
        timeout_s=300,
    ),
    Line(
        id="tpch_sf10",
        label="TPC-H SF10",
        benchmark="tpch",
        scale_factor="10",
        data_format="parquet",
        corpus="tpch_10_rugo",
        relation="scratch.tpch_10_rugo",
        iterations=5,
        timeout_s=300,
    ),
    Line(
        id="tpch_sf100",
        label="TPC-H SF100",
        benchmark="tpch",
        scale_factor="100",
        data_format="parquet",
        corpus="tpch_100_rugo",
        relation="scratch.tpch_100_rugo",
        iterations=5,
        timeout_s=900,
    ),
    Line(
        id="job",
        label="JOB",
        benchmark="job",
        scale_factor=None,
        data_format="parquet",
        corpus="job_rugo",
        relation="scratch.job_rugo",
        # JOB runs the whole 113-query suite in ~30s locally, so five
        # iterations is still minutes, not hours. The timeout exists to bound
        # a pathological plan, not to fit the schedule: a JOB query crossing
        # 120s is a regression regardless.
        iterations=5,
        timeout_s=120,
    ),
    Line(
        id="h2o",
        label="H2O (medium)",
        benchmark="h2o",
        scale_factor="medium",
        data_format="parquet",
        corpus="h2o_rugo",
        relation="scratch.h2o_rugo",
        iterations=5,
        timeout_s=300,
    ),
    Line(
        id="clickbench_parquet",
        label="ClickBench · Parquet partitioned (canonical)",
        benchmark="clickbench",
        scale_factor=None,
        data_format="parquet",
        corpus="hits_partitioned",
        relation="scratch.hits_partitioned",
        iterations=5,
        timeout_s=300,
    ),
    Line(
        id="clickbench_rugo",
        label="ClickBench · Parquet rewritten (rugo)",
        benchmark="clickbench",
        scale_factor=None,
        data_format="parquet",
        corpus="hits_rugo",
        relation="scratch.hits_rugo",
        iterations=5,
        timeout_s=300,
    ),
    Line(
        id="clickbench_skene",
        label="ClickBench · Skene",
        benchmark="clickbench",
        scale_factor=None,
        data_format="skene",
        corpus="hits_skene",
        relation="scratch.hits_skene",
        iterations=5,
        timeout_s=300,
    ),
]

SUITE_BY_ID = {line.id: line for line in SUITE}

# The calibration bookend. Run first and last; a divergence beyond the
# tolerance means the machine moved under the run, so every number in it is
# suspect. About a minute at each end, on a line already in the suite.
CALIBRATION_LINE = "tpch_sf1"
CALIBRATION_TOLERANCE = 0.10

# Regression thresholds, applied to the minimum across iterations.
REGRESSION_RATIO = 1.15  # vs trailing baseline, needs two consecutive runs
IMMEDIATE_RATIO = 1.25  # reported on a single run
BASELINE_RUNS = 4  # trailing non-suspect runs forming the baseline

# A query whose spread across iterations exceeds this fraction of its own
# minimum is UNSTABLE: the machine moved under it, so its minimum measures the
# machine rather than the engine.
UNSTABLE_SPREAD = 0.45

TELEMETRY_WORKSPACE = "opteryx"
TELEMETRY_COLLECTION = "benchmarks"
TABLE_QUERIES = "telemetry"
TABLE_RUNS = "benchmark_runs"
TABLE_OPERATIONS = "benchmark_operations"
