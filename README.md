# Reefy Frigate Apps

Reefy app manifests for Frigate NVR hardware variants.

## Apps

- `nvidia/` - `Frigate NVR (NVIDIA GPU)`, using the Frigate TensorRT image.
- `intel/` - `Frigate NVR (Intel GPU)`, using the default Frigate image with Intel GPU CDI and a VAAPI default for video decode, plus Intel NPU CDI for OpenVINO detection. Existing Frigate configuration is preserved during upgrades.

Each directory contains an `app.json` manifest and icon that can be published into the Reefy app catalog with `reefy-deploy admin app-publish`.

## Storage classes

Both variants declare media as `bulk`, and config/models as `state`. On
firmware advertising `bulk_storage_quotas: 1`, Reefy limits media growth using
real thin-pool pressure while leaving the config database outside that quota.
Frigate uses its normal low-space recording cleanup. Existing recording and
backup settings are preserved. Publish the compatible backend before these
manifests so older firmware can retain its previous class-free definition.

## Maintained 0.18.4 backports

Both variants include [detector restart PR #24146](https://github.com/blakeblackshear/frigate/pull/24146)
from upstream merge `1c3eebeebb832254d62d780c930ebccee021328c`. When a
detector clears its inference timestamp during the 30-second restart grace
period, the watchdog keeps that worker. Killing a recovered worker inside
a queue read can leave the replacement unable to acquire the reader lock.
An inference still marked active at the deadline retains the existing
kill-and-replace behavior. The change cannot repair an already abandoned lock.

After building each derivative, run
`python3 tests/e2e/run_shutdown_reliability.py intel` or substitute `nvidia`.
The detector regression synchronizes a synthetic reader with the grace period
and holds one queue poll open across the deadline. On the previous package
the reader dies with SIGKILL and requests remain pending. The patched worker
must return both requests in order without replacement. A separate control
checks replacement of a worker whose inference stays active.

Run `python3 tests/e2e/run_detector_restart.py intel` or substitute `nvidia`
on a disposable Docker runner. Supply `--baseline-image OLD_LOCAL_TAG`
to check for the original failure. The test generates motion, requires active
CPU detection, stops only the test detector mid-request and pauses that
container for 21 seconds. It lets the watchdog run for two seconds after
resume before releasing the detector. This controls the scheduling race.
It then checks two fresh statistics samples after the grace period for
detector identity, camera continuity and inference progress. Logs, image
IDs and samples go to `e2e-artifacts`. This test requires no accelerator.

The derivative packages apply upstream Frigate PR
[24663](https://github.com/blakeblackshear/frigate/pull/24663), merged as
`15da89e`, to prevent raw FFmpeg stdout accumulating in the capture watchdog
while a stalled decoder exits. The existing 30-second termination timeout,
force-kill, reap, and replacement behavior remain intact. This backport does
not introduce external recovery of an already-dead capture process.

The packages also apply upstream
[24002](https://github.com/blakeblackshear/frigate/pull/24002), merge
`6fe7d68fe7d626e03c187cab517aff54530f7155`. Reconnecting capture threads reuse
the watchdog-maintained enabled state instead of creating redundant config
subscribers. This prevents disconnected ZeroMQ pipe state accumulating in the
idle main-process publisher during repeated source failures. The existing
watchdog still applies enabled changes before stopping FFmpeg.

The Intel and NVIDIA images share the same reliability fixes. Upstream
[#24884](https://github.com/blakeblackshear/frigate/pull/24884) leaves a live
capture thread as the sole reader of FFmpeg's stdout. If the reader has
already exited, Reefy drains and discards output in fixed-size reads under
the existing termination deadline. This covers camera disable and shutdown.

The WebSocket writer changes from
[#24659](https://github.com/blakeblackshear/frigate/pull/24659) keep client
socket writes off Frigate's internal responder. The dispatcher and responder
guards from [#24715](https://github.com/blakeblackshear/frigate/pull/24715)
keep other consumers working if a publish or request handler raises. A
camera retains its previous region grid if the refresh receives an empty reply.

`upstream-lock.json` pins each official amd64 base image by digest. The original
patch and input/output file hashes are recorded under `patches/`. Builds reject
unexpected upstream files or changed patch context. Intel retains VAAPI and
OpenVINO GPU/NPU access; NVIDIA retains the official TensorRT base. Existing
volume names, paths, storage classes, seed behavior and user settings remain.

### Candidate memory lifecycle and query fixes

This branch prepares an unpublished memory candidate. It does not authorize an
update or restart of an existing Frigate instance.

The candidate:

- Releases position history, stationary box history, and all stationary
  classifier state when a track expires; camera tracking clear also clears the
  classifier. Active tracks retain their state.
- Adapts upstream [23862](https://github.com/blakeblackshear/frigate/pull/23862)
  to bound the recordings timeline query using Frigate's existing maximum
  segment duration. This replaces the earlier local row-ID subquery proposal.
- Adds an equivalent common expiry bound and two additive startup indexes for
  event cleanup. Deletion and retention decisions are preserved.
- Sets a 128 MiB SQLite page-cache budget per connection, down from about
  500 MiB. This is a per-connection limit, not a total RAM ceiling.
- Adapts upstream [25003](https://github.com/blakeblackshear/frigate/pull/25003)
  so CPU enrichment sessions disable the CPU arena using SessionOptions.
  Existing Jina graph levels and GPU/detector defaults are preserved.
- Starts JSMPEG encoders when frames are first requested, then releases them
  after 60 seconds without frame requests. Viewer reconnect creates a fresh
  encoder. Recording decoders and segmenters are unaffected.

No periodic trim, allocator replacement, inference model reduction, frame-rate
reduction, or production configuration change is included. These fixes address
confirmed retained objects and avoidable cache/buffer demand; they cannot
promise removal of all NVIDIA runtime overhead or an exactly constant RSS.

`tests/e2e/memory_lifecycle_contract.py` exercises actual installed classes,
reproduces the original tracker leak, verifies expiry without disturbing active
tracks, checks CPU/GPU option scope, and decodes real FFmpeg output through
repeated lazy-start/idle/reconnect cycles. Query contracts cover response and
retention equivalence and a 100,000-row memory regression. A separate full
Frigate fixture records generated video through baseline, candidate and rollback,
preserving saved configuration, a database marker and prior media. Fixture-only
startup capabilities are explicit; no real camera or production volume is used.

For a three-hour synthetic soak with 30-minute warmup:

```sh
python3 tests/e2e/run_query_memory.py intel --image LOCAL_CANDIDATE --baseline-image LOCAL_BASELINE --soak-seconds 10800 --warmup-seconds 1800
```

The soak seeds 50,000 synthetic historical segments and 20,000 event rows,
alternates current and historical API reads, uses sensitive fixture-only motion
settings and a moving box on a static background to keep CPU detection active,
and repeatedly expires generated tracks with real classifier crops. It verifies
fresh recording files every 30 seconds and records anonymous PSS/RSS by PID
and process start time. A five-minute generated-video ring preserves the
baseline media marker while bounding temporary storage. Post-warmup acceptance
requires no Frigate process replacement, per-process median growth at most
16 MiB and fitted growth at most 2 MiB/hour. These are workload-specific gates,
not proof that no leak is possible. Host headroom and a 256 MiB combined diagnostic
file budget guard the soak. Generated footage and database live only in the
fixture. GPU/NPU behavior, LPR accuracy and actual camera workload require
separate qualification and a separately approved production canary.

A new package version, qualified source revision, and explicit deployment
approval are required before publishing or installing this candidate.

### Bounded learned region grids (staged, not deployed)

The next candidate stores six scalar values per 8×8 grid cell: sample count,
mean, second central moment, population standard deviation, and coordinates.
Daily refreshes update these statistics in constant space instead of appending
raw samples forever. Counts still rank startup regions; the same means and
standard deviations still size detection regions. The grid image overlay uses
the preserved population count. No historical population is truncated and no
camera quality, frame rate, retention or inference setting is reduced.

Existing JSON grids migrate atomically through the normal camera-grid upsert,
including cameras with no new events. A quiet migration preserves the existing
learning watermark. New timeline rows retain the existing filters and 10,000-row
limit and stream through the query iterator. Startup and refresh IPC carry only
compact grids; the main process and camera workers no longer retain millions
of raw float values. Reading a legacy row still requires a one-time JSON decode;
this does not promise an immediate RSS reduction in an already-running process.
Online floating-point updates are mathematically equivalent population moments,
with normal floating-point rounding differences; they are not bitwise identical
variance calculations for all possible future samples.

The compact JSON format is not understood by old Frigate releases. **Before an
approved production update**, preserve the legacy learned rows privately using
`python3 scripts/region_grid_backup.py /config/frigate.db PRIVATE_BACKUP.sql`.
This reads one SQLite snapshot, publishes an atomic mode-0600 SQL export, refuses
overwrite, and never changes Frigate or its database. Do not commit or upload the
export. A rollback requires Frigate to be stopped and restoration of these grid
rows before starting the old image; the SQL touches only backed-up grid rows,
not recordings, events, configuration or other tables. Back up the full database
with the existing upgrade procedure as well. No migration, publication, app
update or production restart has been performed by preparing this candidate.

`tests/e2e/run_region_grid.py VARIANT --image LOCAL_CANDIDATE` verifies actual
installed source, quiet-camera and repeated migration, write-failure atomicity,
100,000 online updates against full-history NumPy statistics, a 500,000-update
heap bound with an old-history negative control, 30,000 bounding-box
comparisons and 120 startup rankings, byte-identical JPEG overlays and clearing,
and fifty real dispatcher/ZeroMQ refreshes of a generated million-sample grid.
It also records and decodes generated video through baseline, migration and
backup-restored rollback, preserving configuration, database markers and media.
Tests use generated metadata in capped disposable containers without production
mounts or camera devices. Both Intel and NVIDIA release gates run this contract.

### Preview filename reference leak (staged, not deployed)

The output investigation reproduced OpenCV 4.11 retaining one Python reference
per preview filename. This is upstream [OpenCV #28046](https://github.com/opencv/opencv/issues/28046),
fixed by [#28047](https://github.com/opencv/opencv/pull/28047) for the 4.13.0 milestone.
The pinned Frigate images still contain OpenCV 4.11. The workaround encodes each
preview with `cv2.imencode` using the same WebP codec, pixels and quality, then
writes that buffer through Python. This avoids the leaking OpenCV filesystem
argument conversion without upgrading inference/acceleration dependencies.
File and encoding failures retain the existing logged-failure behavior.

The release gate reproduces the pinned writer's reference leak, verifies no
filename retention in the candidate, compares exact WebP bytes at every quality,
checks encoding/write failures, and measures bounded Python heap against the old
writer. This fixes the demonstrated preview-path leak; it does not assert that
all OpenCV filesystem callers elsewhere in Frigate are fixed. Remove the
workaround after qualifying an upstream Frigate/OpenCV update containing #28047.

### Qualification

Pull requests from this repository and manual checks run on self-hosted
runners. Fork PRs do not execute on trusted runners. Docker tests run in a
privileged disposable job container with its own daemon, private credentials,
anonymous storage, private cgroup namespace and verified memory/PID limits.
They never use the shared host Docker socket. The private-Docker harness is
adapted from the qualified Reefy CamAdmiral harness at
`a3a6a0da502f89a920953d2c3922ed378615d369`.

For each variant the committed checks:

1. Build from the pinned official base and verify the exact patched file hash.
2. Run the same reset contracts on baseline and fixed images. Exactly two
   buffering contracts must fail on baseline; all four must pass when fixed.
3. Exercise the installed reset method with a real subprocess that ignores
   SIGTERM, emits 256 MiB of raw data and continues writing. Baseline must fail
   specifically from excess memory or its enforced container OOM. The fixed
   worker must remain below 32 MiB RSS growth, preserve the 30-second bound,
   reap the old child and verify output from its replacement.
4. Boot real Frigate through 0.17.0, unmodified 0.18.2 and the derivative with
   persistent synthetic camera configuration, database markers and recordings.
   Every stage must save and decode fresh video and preserve prior media.
5. Exercise the actual installed capture loop against a real native ZeroMQ
   publisher in a separate process for 1,200 reconnect generations after
   warmup. The prior published package, pinned by digest and already containing
   the capture-reset fix, must reproduce more than 8 MiB publisher anonymous
   growth and fail the same 4 MiB bound that the new package passes. A negative
   control periodically publishes config on the baseline and must stay below
   that bound. The fixture also verifies disabled/stopped capture and propagation
   of the watchdog's shared enabled state while preserving a synthetic frame.
   No real cameras, GPU hardware or fleet settings are involved.
6. Verify that shutdown drains a large synthetic stdout stream in bounded
   memory, reaps a stalled child, and leaves a live capture thread as the
   sole reader. Verify that simulated write and handler failures stay local
   and later internal requests receive replies. The full upgrade fixture
   also checks that previews advance and a new recording decodes after a
   normal viewer disconnect.

Commands inside the disposable Actions Docker lab:

```sh
python3 -m unittest discover -s tests -v
python3 scripts/build_variant.py intel
python3 tests/e2e/run_reset_memory.py intel
python3 tests/e2e/run_reconnect_memory.py intel
python3 tests/upgrade_e2e.py intel
```

Repeat the variant commands with `nvidia`. Logs, measured memory, source hashes
and upgrade evidence are retained as normal Actions artifacts. Hardware
acceleration is qualified separately on dev devices with their existing apps,
configuration and recordings preserved.

For full release qualification, dispatch `release-check.yml` for the exact
source branch with `full_memory_soak=true`. Both variants then run the existing
three-hour generated-video memory soak with 30-minute warmup, in addition to all
regression, migration and upgrade checks. Each job has a four-hour bound and
publishes its source-addressed candidate only after the complete gate passes.
Pull-request checks and ordinary dispatches retain the shorter default gate.

### Publication and promotion

Successful per-variant gates publish source-addressed candidate images to
`ghcr.io/reefyai/reefy-frigate`. The publication workflow requires the complete
successful gate for the exact merged source commit and verifies candidate OCI
source/version/base labels. It promotes the already-tested manifest digest to
the immutable package tag, without rebuilding or moving an existing tag.

Package versions use `<upstream-image-tag>-reefy.<YYYY-MM-DD-NN>`. The manifest,
release image, exact-source Git tag and OCI version agree. Publish the tagged
Intel and NVIDIA manifests to the dev catalog with the existing
`reefy-deploy admin app-publish <slug> --ref <package-tag>`, update the existing
dev instances and verify acceleration, fresh recordings, preserved database
and configuration. Then publish the same tags to prod and perform normal app
updates. Catalog source pins must advance alongside the release; no backend
or firmware modification is needed to run the images.

For the next upstream version, check whether the upstream fix is already
included. Remove the backport once included and qualify the official image;
do not reapply it blindly or keep a diverging full source fork. Existing
published versions and rollback history remain immutable.

The committed `tests/hardware/observe.py` collector runs inside an existing dev
Frigate container over the operator-approved connection. It verifies live
capture processes, inference, saved configuration identity, SQLite integrity,
prior recording bytes and optional headless decoding. Operators retain its
runtime output privately; real device identities and recordings do not become
repository fixtures or public Actions artifacts. Prepend the previous private
JSON as `BASELINE` for preservation assertions and select `DECODE = True` after
the update. It does not modify configuration, restart services or copy media.

### Recording worker retention (December 1 candidate)

The recording worker now retains only `false_positive` and `motionless_count`
from each tracked object in its short frame history. Full trajectory and snapshot
histories remain available to other detection consumers. Recording statistics,
audio counts, heatmaps, timestamps and retention decisions are unchanged. This
removes history duplication across buffered recording frames; JSON transport
still decodes the incoming full object and other consumers can retain it.

Successful segment moves also evict their end-time cache entry before returning
recording metadata (upstream Frigate PR 24704). Failed conversions keep their
source/cache for retry, as before. No allocator tuning or production config
change is included.

`tests/e2e/run_recording_retention.py` runs installed-code contracts on both
variants. It reconstructs hash-verified pre-fix methods, reproduces independent
JSON trajectory copies and 1,000 successful-move cache entries, compares exact
recording statistics/retention/audio/heatmaps, and remuxes and decodes generated
video through success, duplicate, corrupt and exception paths. Full release
qualification includes these gates and fresh three-hour soaks on the exact
candidate source. Production activation and its restart require user approval;
Coral remains held while coral-k13 is prepared first.

For an Intel-only release, dispatch `release-intel.yml` with the exact merged,
qualified source commit. This separate path verifies the complete successful
Intel and NVIDIA release gate, promotes the already-tested Intel digest and
creates only its Intel source tag. NVIDIA packages and tags are read only.
The workflow runs its promotion safety tests before using publishing credentials;
its package metadata comes from the qualified checkout rather than the newer
promotion-tool checkout.

### JSMpeg browser player lifecycle

The Frigate 0.18.4 web build bundles `@cycjimmy/jsmpeg-player` 6.1.2.
Each player that handles visibility changes binds a callback on the document.
Keep that exact function and remove it during destruction so closing a live
tile releases the player and decoder buffer. The opt-out remains valid.
The HTML import map selects a URL versioned by the new player hash because
Frigate serves assets with a one-year cache lifetime. Both input files and
outputs are digest-checked at image build time. On upstream changes, review
the listener lifecycle and remove both backports once fixed upstream.

Run `python3 tests/e2e/run_jsmpeg.py intel` (also `nvidia`) in the release
lab with its preinstalled Playwright Python and WebKit after building the
variant. The test extracts the actual web trees from the pinned upstream and
candidate images, verifies all other assets including MSE are identical, and
loads each in the same browser origin with a synthetic socket. It mounts the
production React player, keeps one tile open while cycling six others, and
checks the visibility opt-out and source closure. Stock retains seven listeners
after teardown. The fixed app must keep only the live listener and finish
with zero. A normal reload must fetch the versioned player and preserve the
browser preference. The browser version, image identities, player hashes,
requests and counts are in `e2e-artifacts/jsmpeg-<variant>/lifecycle.json`.

### Explicit hosted runner selection

Release checks and Intel promotion default to the self-hosted pool. With
approval for a particular run, select `github_hosted` on manual dispatch.
For a trusted same-repository PR, a maintainer may apply `ci:github-hosted`
before the next push to run that PR's checks on GitHub-hosted Linux. Remove
the label when done. Adding the label alone does not start a job. A runner
failure never switches pools automatically. The matrix, private Docker lab,
qualification tests and exact-source promotion checks are the same.
