# Collection daemon

The daemon pins a SimOpus source revision, builds a collection bundle, schedules
its tasks and keeps each verified PerfDB until delivery. The client talks to
the daemon over a Unix socket.

## Trust and access

The socket's filesystem permissions are the only access control. A job
that can open the socket can perform every operation on every request,
including fetching results and cancelling someone else's collection.
Keep the socket in a private directory. The `trusted_repositories` check
is advisory because the client supplies the repository ID and run metadata.

The daemon accepts any branch or tag of the configured source repository.
It checks that a full commit ID is reachable from the specified ref.
Commits found only on a fork or a pull request ref cannot be collected.
Review which branches can run code and who can download the resulting
artifacts.

A published result contains the verified PerfDB files and a manifest with
the source revision, input identity, software and hardware versions, workflow
origin when present, and checksums. Each task and merge input identifies its
site by alias and its attempt by ID. The manifest omits the compute node,
scheduler job ID and host log paths. On the daemon host, run
`simopus-collection-daemon status REQUEST --json` to look up the placement.

Under `GITHUB_ACTIONS=true`, the client keeps node names, scheduler job IDs,
log paths and free-form site diagnostics out of progress, JSON output and
step summaries. Run `simopus-collection-daemon failures REQUEST` on the daemon
host for the full diagnostics. This display policy cannot prevent a job
with socket access from requesting operator details itself.

Runner labels select machines. Anyone who can run a workflow targeting a
label can use the corresponding socket. A public repository relies on the
approval of workflows from outside contributors. Inspect the proposed
workflow and every action it invokes before approving it. Use a fresh
isolated environment per job and keep the runner registration keys out of
the job's reach.

## Install

Copy this directory from a reviewed revision to a new release directory on
each host. Keep the executable bits and put that directory on `PATH`. The
entry point needs Python 3.12 and GNU `env`. It loads the adjacent
`simopus_collection_daemon` and `perfctl` packages in isolated mode. Check
`simopus-collection-daemon --help` and `simopus-collection-daemon site --help`
from outside the checkout. Keep settings, keys and writable data outside
the release. A runner needs only read access to the release and access to
the client socket.

## Configure

Run `simopus-collection-daemon serve --config daemon.json` under a service
manager. Use absolute paths for `data` (persistent scheduler, bundles,
results and backups) and `socket`. Set `source` to the Git URL, `source_id`
to its stable identifier, and `default_site` to a key in `sites`. Each entry
holds local site settings or an `ssh` alias, an absolute `ssh_config` and
a restricted `gateway` command. Declare allowed `nodes`, supported `features`
(`direct` inputs and optional batch `resources`), and `max_in_flight`.
Use `profiles` for approved recipes, `defaults` for GPU, framework, image
and retry policy, and `trusted_repositories` for numeric workflow origin IDs.

Configure `isolation.builder` and `isolation.merger` as argument arrays for
offline sandboxes. Run `simopus-collection-daemon site builder SETTINGS` or
`site merger SETTINGS` inside the sandbox with binary stdin and stdout.
Give each invocation a fresh writable `root`, discarded on exit. Keep build
and merge storage separate. Supply approved `inputs.models` in its JSON
settings. The builder needs Git, uv, Hatchling and the wheel's dependencies
available offline. Give tested code no credentials, network, service state,
home directory or container runtime socket.

For a site, link `current` to the release and place `site.json` and a link
to `current/collection-worker.sh` together in the site directory. Use the
absolute path to that link as `worker`. Slurm starts its spooled copy in this
directory. Link `allocated-devices` there to `current/allocated-devices.py`
for ROCm Slurm allocations. The launcher adds the site's trusted `bin`
directory to the front of the worker's search path for runtime policy.

Docker sites and sandboxes require Docker CLI 20.10.0 or later. Its
[`rm --force` command](https://github.com/docker/cli/commit/9a071a993a)
succeeds even when automatic removal has already deleted the container.

For an offline Docker example, set each isolation command to
`["simopus-collection-daemon", "site", "sandbox", "sandbox.json", "builder"]`,
using `merger` as the final argument for the other command. Set an isolation
`timeout` in seconds greater than 60. In `sandbox.json`, set `image` to a
digest-pinned image containing Git and GNU timeout, and `environment` to a
read-only Python environment with `bin/python`, `bin/uv`, the build dependencies
and `builder.json`. The supplied sandbox mounts no models. It can build
model-independent inputs only. Use `{"root":"/tmp/work","inputs":{"models":[]}}`
in that file. For model-bound builds, supply a different isolated command
with the approved replicas mounted read-only. The supplied sandbox uses
a fresh tmpfs for each invocation and stops before the daemon deadline.

A forced SSH command should accept only the configured gateway name and run
`simopus-collection-daemon site serve site.json`. Set `backend` to `direct`
or `slurm`, with absolute `root`, `scratch` and `worker` paths. Set `gpu`,
`gpu_count`, `images` (approved digests), `runtime` (Docker or Podman),
`profiles` and `direct_inputs`. A dedicated direct site sets `isolated` to
true and specifies `direct_node` and `devices`. Recovery uses `runtime`
unless `verification_runtime` overrides it.

A shared direct site sets `isolated` to false and supplies a single GPU, Docker and an absolute `idle_check`
executable. It receives the device paths and exits 0 for idle, 1 for busy,
or another code on failure. The supplied `allocated-devices.py` also serves
as `idle_check` on ROCm hosts. With device arguments it samples the selected
GPUs three times and rejects engine activity, KFD queues, per-process VRAM
use or at least 1 GiB of unexplained VRAM. The check is observational and
cannot reserve a shared GPU. The detached worker checks under the slot lock
just before measurement. If the GPU is occupied or the scan times out, it
waits on the same attempt until the GPU is idle or the request is cancelled.

For Slurm, configure `account`, `partition`, optional `reservation`, `minutes`, `mem` and `cpus_per_task`. Enable
`scontrol_status` when accounting omits completed jobs.

Set `limits.tmpfs` for the writable temporary directory on the read-only
root. Direct sites and Docker sandboxes also accept `limits.cpus`,
`limits.memory` and `limits.pids`. Defaults are 8 CPUs, 32 GiB and 1024
processes with a 12 GiB tmpfs. Direct `minutes` defaults to 15 and limits
each worker step. Verification also has a two-minute cap. Use scheduler
CPU and memory limits on batch sites. Mount only approved inputs, the
attempt workspace and the devices assigned to the measurement.

## Workflows and environment

`collect.yml` submits, waits, fetches and confirms the uploaded artifact.
`collect-cancel.yml` cancels a request or its named task and attempt. Both
invoke the installed client. GitHub logs step environments, so use site aliases
and keep node, partition and reservation choices in the site settings or
the operator CLI. Treat all workflow inputs as public. Assign dedicated runners the `collect-short`
or `collect-wait` label and restrict which jobs may use them.

| Variable | Purpose |
| --- | --- |
| `SIMOPUS_COLLECTION_SOCKET` | Client socket path, overridden by `--socket` |
| `SIMOPUS_COLLECTION_DEVICES` | Comma-separated device paths supplied by the allocation helper |
| `SIMOPUS_COLLECTION_MODEL_HASH_WORKERS` | Number of parallel hash workers for model files, default 1 |
| `SIMOPUS_COLLECTION_TIMEOUT` | Deadline in seconds passed by the daemon to its isolated commands |
| `SIMOPUS_COLLECTION_SOURCE` | Full clone for the collection integration tests |
| `SIMOPUS_PERFDB_DIR`, `SIMOPUS_SCRATCH_DIR`, `SIMOPUS_CACHE_DIR` | Bundle and attempt paths set by the worker |

The workflows set their own step inputs, wait limits and artifact metadata.
The client reads GitHub's standard run and repository variables for provenance.
