"""Launch the daily benchmark VM when invoked by GitHub Actions.

The GCP counterpart of the AWS runner's launcher Lambda (removed 2026-12-04).
Actions can invoke this function but holds no Compute Engine permission of its
own: the function owns the machine type, image, disk, identity, metadata and
kill-switch, so a workflow can start a benchmark run and nothing else.

Configuration comes from environment variables set by terraform. The startup
script is read from GCS at launch rather than baked in: the script is data, so
changing what the box runs is an object upload, not a redeploy.

Request body (all optional, JSON):
    run_id          "YYYY-MM-DDTHH:MMZ"; defaults to now
    engine_version  "latest" or an exact X.Y.Z
    engine_isa      "sve2" (the fleet build, default) or "base"
    harness_ref     branch or tag of wrenchy-bench to clone
    harness_patch   gs:// URL under PATCH_PREFIX, applied on top of the ref
    machine_type    an N4A shape, e.g. n4a-standard-16

Every value lands in the VM's metadata and from there in a root shell, so each
is checked against a strict pattern before anything is created.
"""

from __future__ import annotations

import datetime
import json
import os
import re

import functions_framework
from google.cloud import compute_v1, storage

PROJECT = os.environ["PROJECT"]
ZONE = os.environ["ZONE"]
RUNNER_SERVICE_ACCOUNT = os.environ["RUNNER_SERVICE_ACCOUNT"]
BOOTSTRAP_URL = os.environ["BOOTSTRAP_URL"]  # gs://bucket/path/gce-startup.sh
CORPUS_PREFIX = os.environ["CORPUS_PREFIX"]
RESULTS_PREFIX = os.environ["RESULTS_PREFIX"]
PATCH_PREFIX = os.environ["PATCH_PREFIX"]
MACHINE_TYPE = os.environ.get("MACHINE_TYPE", "n4a-standard-16")
ENGINE_VERSION = os.environ.get("ENGINE_VERSION", "latest")
ENGINE_ISA = os.environ.get("ENGINE_ISA", "sve2")
HARNESS_REF = os.environ.get("HARNESS_REF", "main")

# The fleet's image family, resolved at launch rather than pinned: a stale
# image is a stale kernel, and the kernel is recorded in the run manifest.
IMAGE = "projects/debian-cloud/global/images/family/debian-12-arm64"

# 200GB: ~82GB of corpora plus headroom. IOPS and throughput are provisioned to
# the EC2 runner's gp3 figures (6000 / 500 MB/s), so storage is not a larger
# part of what the benchmark measures than it was there.
DISK_GB = 200
DISK_IOPS = 6000
DISK_THROUGHPUT_MBPS = 500

# The kill-switch. GCE deletes the VM after this long RUNNING, from outside the
# guest, whatever state the box is in — what the CloudWatch alarm did on EC2.
# 90m against a ~15m run, and above the box's own 75m watchdog, so the box
# normally removes itself first.
MAX_RUN_SECONDS = 90 * 60

PATTERNS = {
    "run_id": re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}Z$"),
    "engine_version": re.compile(r"^(latest|\d+\.\d+\.\d+)$"),
    "engine_isa": re.compile(r"^(sve2|base)$"),
    "harness_ref": re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,99}$"),
    "harness_patch": re.compile(r"^gs://[a-z0-9._-]+/[A-Za-z0-9._/-]+\.patch$"),
    # The fleet's family only. A different family is a different benchmark.
    "machine_type": re.compile(r"^n4a-(standard|highcpu|highmem)-\d{1,2}$"),
}

LIVE_STATES = ("PROVISIONING", "STAGING", "RUNNING", "STOPPING", "SUSPENDING", "REPAIRING")

instances = compute_v1.InstancesClient()


def _label(value: str) -> str:
    """GCE label values: lowercase letters, digits, - and _, at most 63."""
    return re.sub(r"[^a-z0-9_-]", "-", value.lower())[:63]


def _bootstrap() -> str:
    bucket, _, blob = BOOTSTRAP_URL.removeprefix("gs://").partition("/")
    return storage.Client().bucket(bucket).blob(blob).download_as_text()


def _in_flight() -> list[str]:
    """Benchmark VMs already alive. Two runs on one schedule would overlap."""
    request = compute_v1.ListInstancesRequest(
        project=PROJECT, zone=ZONE, filter="labels.project = wrenchy-bench"
    )
    return [i.name for i in instances.list(request=request) if i.status in LIVE_STATES]


def _reply(status: int, body: dict):
    print(json.dumps({"status": status, **body}))
    return json.dumps(body), status, {"Content-Type": "application/json"}


@functions_framework.http
def launch(request):
    if request.method != "POST":
        return _reply(405, {"error": "POST only"})
    event = request.get_json(silent=True) or {}
    if not isinstance(event, dict):
        return _reply(400, {"error": "body must be a JSON object"})

    params = {
        "run_id": event.get("run_id")
        or datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%MZ"),
        "engine_version": event.get("engine_version") or ENGINE_VERSION,
        "engine_isa": event.get("engine_isa") or ENGINE_ISA,
        "harness_ref": event.get("harness_ref") or HARNESS_REF,
        "machine_type": event.get("machine_type") or MACHINE_TYPE,
    }
    if event.get("harness_patch"):
        params["harness_patch"] = event["harness_patch"]

    for key, value in params.items():
        if not isinstance(value, str) or not PATTERNS[key].match(value):
            return _reply(400, {"error": f"invalid {key}: {value!r}"})
    if "harness_patch" in params and not params["harness_patch"].startswith(PATCH_PREFIX):
        return _reply(400, {"error": f"harness_patch must be under {PATCH_PREFIX}"})
    unknown = sorted(set(event) - set(PATTERNS))
    if unknown:
        return _reply(400, {"error": f"unknown fields {unknown}"})

    live = _in_flight()
    if live:
        return _reply(409, {"error": "a run is already in flight", "in_flight": live})

    run_id = params["run_id"]
    name = f"wrenchy-bench-{_label(run_id.replace(':', ''))}"

    metadata = {
        "startup-script": _bootstrap(),
        "engine-version": params["engine_version"],
        "engine-isa": params["engine_isa"],
        "harness-ref": params["harness_ref"],
        "corpus-prefix": CORPUS_PREFIX,
        "results-prefix": RESULTS_PREFIX,
        "run-id": run_id,
        # No SSH: there is nothing to log into, as on EC2.
        "block-project-ssh-keys": "TRUE",
    }
    if "harness_patch" in params:
        metadata["harness-patch"] = params["harness_patch"]

    instance = compute_v1.Instance(
        name=name,
        machine_type=f"zones/{ZONE}/machineTypes/{params['machine_type']}",
        disks=[
            compute_v1.AttachedDisk(
                boot=True,
                auto_delete=True,
                initialize_params=compute_v1.AttachedDiskInitializeParams(
                    source_image=IMAGE,
                    disk_size_gb=DISK_GB,
                    disk_type=f"zones/{ZONE}/diskTypes/hyperdisk-balanced",
                    provisioned_iops=DISK_IOPS,
                    provisioned_throughput=DISK_THROUGHPUT_MBPS,
                ),
            )
        ],
        # The fleet's network shape: default VPC, an ephemeral external IP for
        # egress (GitHub, PyPI, uv's installer). Nothing listens on the box.
        network_interfaces=[
            compute_v1.NetworkInterface(
                network="global/networks/default",
                access_configs=[
                    compute_v1.AccessConfig(name="external-nat", type_="ONE_TO_ONE_NAT")
                ],
            )
        ],
        service_accounts=[
            compute_v1.ServiceAccount(
                email=RUNNER_SERVICE_ACCOUNT,
                scopes=["https://www.googleapis.com/auth/cloud-platform"],
            )
        ],
        # On-demand, not spot like the fleet: a preempted run is a lost day.
        scheduling=compute_v1.Scheduling(
            provisioning_model="STANDARD",
            instance_termination_action="DELETE",
            max_run_duration=compute_v1.Duration(seconds=MAX_RUN_SECONDS),
        ),
        labels={
            "project": "wrenchy-bench",
            "run_id": _label(run_id.replace(":", "")),
            "engine_version": _label(params["engine_version"]),
            "engine_isa": params["engine_isa"],
        },
        metadata=compute_v1.Metadata(
            items=[compute_v1.Items(key=k, value=v) for k, v in metadata.items()]
        ),
    )

    operation = instances.insert(project=PROJECT, zone=ZONE, instance_resource=instance)
    operation.result(timeout=120)

    return _reply(
        200,
        {
            "run_id": run_id,
            "instance": name,
            "zone": ZONE,
            "machine_type": params["machine_type"],
            "engine_version": params["engine_version"],
            "engine_isa": params["engine_isa"],
            "harness_ref": params["harness_ref"],
            "harness_patch": params.get("harness_patch"),
        },
    )
