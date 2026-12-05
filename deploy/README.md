# Serving the prediction API

On a build machine with Git, Python and Go compatible with the pinned upstream revision, run `python3 deploy/build-linux.py /path/to/new-release`. The build fetches the tested upstream source, runs native reference-vector, adapter and protocol tests, then privately packages the Linux/amd64 service binary and the Python archive reader. The public client repository distributes the build source.

Copy the release directory to the Linux host under `/opt/sondaml-api/releases/` and point `/opt/sondaml-api/current` at it. Install `sondaml-api.service` in `/etc/systemd/system/`, reload systemd, then enable and start the service. When changing releases, switch the symlink and restart the service. Keep the prior directory for rollback. The service uses a dynamic account, private temporary storage and an unprivileged loopback socket. Python 3 and outbound HTTPS are needed for weather archives.

Check the revision with `/opt/sondaml-api/current/sondaml-engine --revision`, then test `http://127.0.0.1:8098/health` and send a prediction to `http://127.0.0.1:8098/sondaml/v1/predict`. The callsign lookup upstream defaults to `http://127.0.0.1:8096/sh6/lookup`. A provided grid avoids a callsign lookup for that station.

Add `nginx-http.conf` in nginx's HTTP context, and `nginx-location.conf` to the HTTPS virtual host. The host needs credential-free CORS headers on both successes and errors plus a 204 OPTIONS preflight allowing POST and Content-Type. On the existing SH6 host those are inherited from its TLS server block. Keep a backup of the previous nginx configuration, validate with `nginx -t` inside the serving container, then reload gracefully. If activation or verification fails, restore the backup, validate and reload. On a single-file bind mount preserve the mounted inode when replacing configuration contents.

Verify a public prediction, browser preflight, rate-limit response with its CORS header, and the existing SH6/RBN routes. Use `journalctl -u sondaml-api.service` for service logs and `systemctl show sondaml-api.service -p CPUUsageNSec -p MemoryCurrent -p MemoryPeak -p TasksCurrent` for process-tree measurements. To roll back the service, switch the release symlink to the previous directory and restart it. For the first deployment, remove the public route before disabling the unit.

## Automatic model updates on the API host

The hourly timer compares the running revision with the public client's tested manifest. Its first check runs approximately one minute after the timer starts. Check both the next scheduled run and the last result:

```sh
systemctl list-timers sondaml-api-model-update.timer
systemctl show sondaml-api-model-update.service -p Result -p ExecMainStatus
journalctl -u sondaml-api-model-update.service -u sondaml-api-model-repair.service --since yesterday
curl -fsS http://127.0.0.1:8098/health
```

A matching revision produces an `up to date` journal message. A new revision receives an ancestry check, an isolated build with the installed client adapter, upstream golden tests and a candidate HTTP prediction on private loopback. Compilation runs as `sondaml-build` at 75% of one CPU with memory and scratch limits. The host needs free space for the separate 1.5 GiB **maximum** build tmpfs, a compatible isolated Go compiler, and the staged release. tmpfs allocates memory on demand. A model requiring a newer compiler or incompatible API contract stays pending for operator review.

During a successful switch the service briefly stops, selects the tested release and restarts. The coordinator checks the local process and revision and a real prediction via the public HTTPS route. The previous working release stays available. A failed verification restores it. A durable transaction file supports repair after interruption; early boot recovery selects the old release before the API starts. The repair service or next update verifies recovery. Existing manual releases are preserved. For a failed update inspect the journal and health. Resolve outstanding recovery before any manual release change:

```sh
sudo systemctl start sondaml-api-model-repair.service
```

### Provision the timer

On linux/amd64 Debian with an existing healthy production API, use a root-owned, administrator-reviewed client checkout. Identify the **client commit used to build the running adapter** from its deployment record. This is separate from the N2WQ SHA in `tested-model.json`. Check the expected release digest against `sha256sum /opt/sondaml-api/current/sondaml-engine`. Record the current symlink and back up your service definition and existing drop-ins. The first-install script expects fresh updater paths, an unused build identity, and a release directory named after its binary digest:

```sh
sudo deploy/install-model-updater.sh DEPLOYED_CLIENT_COMMIT ACTIVE_BINARY_SHA256
```

The installer pins the adapter sources, sets up resource controls, and verifies the isolated Go 1.27.4 linux/amd64 compiler against the SHA-256 from the [official Go release metadata](https://go.dev/dl/?mode=json&include=all). It starts the pre-service recovery unit and leaves the updater timer disabled for an isolated rehearsal. The following rehearsal builds the current model in bounded scratch space under the production worker restrictions. It discards the shadow candidate after its localhost checks.

```sh
sudo systemctl start "$(systemd-escape --path --suffix=mount /run/sondaml-update-work)"
sudo /usr/bin/python3 -IB - <<'PY'
import os, pwd, subprocess, sys, tempfile
from pathlib import Path
sys.path.insert(0, "/opt/sondaml-api/updater/deploy")
from model_update import Controller, ROOT, System, WORK, worker_command
app = Controller(ROOT, System())
revision = app.release(app.active())
app.ops.verify_local(revision)
user = pwd.getpwnam("sondaml-build")
with tempfile.TemporaryDirectory(dir=WORK, prefix="job-rehearsal-") as directory:
    work = Path(directory)
    os.chown(work, user.pw_uid, user.pw_gid)
    for args in (["prepare-rehearsal", revision, directory], ["verify", revision, directory]):
        subprocess.run(worker_command(args, work), check=True)
PY
sudo systemctl enable --now sondaml-api-model-update.timer
```

To pause automatic updates, disable and stop the timer. Allow an active update or repair to finish before changing any model paths. Pausing the timer keeps the running release in place.

### When manually upgrading the client adapter

1. Disable the timer and wait until the updater and repair units finish. Resolve any pending transaction using the existing adapter policy. Back up `/opt/sondaml-api/updater`, its policy metadata, and the current release link.
2. Build and stage the intended adapter and model using the manual release procedure above. Stop the API, select the staged release, then start and verify both its local health and a public prediction, retaining the previous release for rollback.
3. Stage a **new root-owned updater snapshot** on the same filesystem. Export `client`, `engine`, `ci` and `tested-model.json` from the exact deployed client commit with `git archive`. Install reviewed `deploy/model_update.py` and `deploy/model_worker.py` in that snapshot. Set its `adapter.json` fields `adapter_revision` to the full client commit and `initial_release` to the verified digest of the newly running executable. Compare both archive helpers to the copies in the active release. Replace the old snapshot while the timer is stopped.
4. Run the isolated rehearsal and enable the timer again. If re-pinning fails, restore the previous snapshot and release together and verify the API before resuming the timer. The updater refuses a release whose adapter identity cannot be verified.
