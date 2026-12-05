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

### Retry policy and manual recovery

A failure after the active release has switched records the stage, UTC failure time and reason under `/opt/sondaml-api/model-update-failures/`, keyed by both the full model SHA and adapter SHA. After rollback, the coordinator waits six hours before one automatic retry. A second failed cutover puts that combination on hold. Another tested descendant is eligible immediately. Failures before cutover can retry on the next timer tick. To explicitly retry the currently held or cooling revision, run the coordinator with its full tested upstream SHA:

```sh
sudo /usr/bin/python3 -IB /opt/sondaml-api/updater/deploy/model_update.py retry FULL_TESTED_UPSTREAM_SHA
```

On ordinary boot, the stable recovery unit succeeds without opening the updater snapshot when there is no pending journal. When there is one, recovery uses the installed policy and previous release. Always finish repair before changing that snapshot.

### Provision or upgrade the timer

On Linux/amd64, use a root-owned administrator-reviewed checkout. Supply the **client commit from which the active adapter was built**, and the SHA-256 of the current service executable. The client commit is independent of the model commit. Keep a backup of the service and its drop-ins. Disable the timer and wait for any active update, repair or build to finish first. If there's a pending transaction, complete it using the existing installation. These commands do not restart the API:

```sh
sudo systemctl disable --now sondaml-api-model-update.timer  # if already installed
sudo deploy/install-model-updater.sh DEPLOYED_CLIENT_COMMIT ACTIVE_BINARY_SHA256
```

The installer stages and validates the entire generation before installing the boot dependency. It verifies the official Go 1.27.4 Linux/amd64 distribution, the immutable adapter and the active executable. It recognises the original v9 installation by exact file contents; later installations have a root-owned receipt. If setup is interrupted, rerun **the same command from the same reviewed checkout**. It checks which files belong to the interrupted installation, resumes the transition and refuses unknown replacements. For a managed upgrade the previous snapshot, units and control records are kept in `/opt/sondaml-api/model-install-previous`. Keep the model retry history outside that backup intact.

### Rehearse, then enable

```sh
sudo deploy/install-model-updater.sh rehearse && sudo deploy/install-model-updater.sh enable
```

The rehearsal exercises the source tests, clean compilation and sealed executable validation used for new revisions, using the active model. The isolated test makes no production switch. Only success produces a root-owned receipt binding the deployed updater, systemd definitions, toolchain, live release and sealed candidate digest. Operators can run the commands separately to inspect the rehearsal result. The enable command independently validates the receipt under the coordinator lock; it can also resume an interrupted transition from enabled to running. A failed or interrupted rehearsal leaves the timer paused. Check the first scheduled result in the journal and confirm the API PID and model as described above.

To pause, use `sudo systemctl disable --now sondaml-api-model-update.timer`. Wait for any in-flight updater and repair unit before maintenance. To resume, run the rehearsal and enable commands above. A manually changed API adapter requires an operator-reviewed re-pin to the exact client source for the new service; the installer deliberately refuses that policy change. Back up the existing snapshot, unit files and receipts when preparing an adapter re-pin.
