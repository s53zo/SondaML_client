# SondaML client

**Rudy (N2WQ) created SondaML, the HF propagation model that powers this client.** The original model and its source code are in [Rudy’s GoCluster repository](https://github.com/N2WQ/GoCluster).

Look up two amateur radio callsigns and estimate the signal between their grids on nine HF bands, from 80 through 10 metres. Use the terminal, open a desktop window, or run a batch that writes one JSON record per band and hour. You can predict current conditions or reconstruct a path for a particular UTC date and time.

You can also call the [public HTTPS prediction API](API.md) from a script or browser. A hosted request needs two callsigns and an internet connection.

## Install

Install Python 3 (tested with Python 3.12), Git and Go (the initial upstream model requires Go 1.27.1 or later). The desktop window also needs a Python installation with Tk. No Python packages are required.

```sh
git clone https://github.com/s53zo/SondaML_client.git
cd SondaML_client
./sondaml install
./sondaml S53ZO N2WQ
```

On Windows use `sondaml.cmd` in Command Prompt, or `.\sondaml.cmd` in PowerShell. On macOS or Linux, set `SONDAML_PYTHON` to choose a particular interpreter, for example `SONDAML_PYTHON=python3.12 ./sondaml --gui`.

Installation downloads a tested revision of [N2WQ/GoCluster](https://github.com/N2WQ/GoCluster), builds the engine on your computer, and checks it against upstream reference predictions. This client repository contains the interface and build adapter. The model weights, ocean mask and inference implementation come directly from upstream.

## Predict a path

```sh
./sondaml S53ZO N2WQ
./sondaml S53ZO N2WQ --hours 24
./sondaml S53ZO N2WQ --at "29/11/2026 03:13"
./sondaml --gui
```

The terminal accepts another pair after displaying a forecast. End input to quit. In the GUI, choose **Now** or **Historical** and enter a day/month/year and a 24-hour UTC time. Use 1–24 hours. An explicit historical window must finish by the current time. Each hourly historical sample advances one hour from the requested minute and uses the weather for that sample. The live outlook uses a current weather snapshot over the selected horizon.

## Batch mode

Save one pair on each line. Optionally add a UTC date and time to override the batch default for that line.

```text
S53ZO N2WQ
W1AW G3ZAY 29/11/2026 03:13
N2WQ S53ZO
```

```sh
./sondaml --batch pairs.txt --at "28/11/2026 12:00" > predictions.jsonl
```

Without a batch-wide time, undated lines use live conditions. Input order and duplicates are preserved. Each successful pair produces nine records per hour. Diagnostics go to stderr, so a failed callsign lookup or invalid date can be reported while processing continues. Each prediction includes both grids, the UTC prediction time, frequency, signal estimates, weather details and the upstream revision. SH6 provides grid centres as known **at lookup time**, including for historical runs. A station operating away from its registered grid can produce a very different result.

## Interpret the results

**SNR** is the model’s expected signal-to-noise ratio in dB on a 100 W WSPR reference scale, using a 2,500 Hz bandwidth. **Sigma** is the model’s estimated spread in dB. The engine evaluates the short path and, when eligible, the long path. **Long-path weight** is the share of predicted signal power contributed by the long path. A weight of `37%` is exported as `"weight_lp_pct": 37`. Check the long-path evaluation flag before interpreting long-path fields. Public numeric output is rounded to whole numbers after inference.

Historical predictions reconstruct conditions from archived observations. The client uses completed observation intervals up to the sample time. Missing inputs use the upstream model’s own weather fallback. Read the weather status and list of affected inputs before comparing results. Archives may be revised, and the original publication time of an observation can be unknown. The output describes the path under the supplied model inputs, not a confirmed reception or contact.

### Historical weather sources

| Input | Archive |
| --- | --- |
| Solar flux and half-hour geomagnetic activity | [GFZ Potsdam observed F10.7 and Hp30](https://kp.gfz.de/en/data) ([CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)) |
| Hourly geomagnetic disturbance | [WDC Kyoto Dst](https://wdc.kugi.kyoto-u.ac.jp/dstdir/), preferring final, then provisional, then real-time values |
| Solar-wind magnetic field and speed | [NASA SPDF OMNI2](https://spdf.gsfc.nasa.gov/pub/data/omni/low_res_omni/) hourly observations, supplemented by [archived NOAA SWPC measurements](https://observatory.lelama.digital/) where available |

Each source can have different coverage. An hour with some valid minute readings contributes an observed average; an entirely missing model input bin can trigger the model's fill or decay policy. Historical JSON includes per-stream `weather.archive_coverage` with expected and observed bin counts, contributing providers and partial-hour sample counts where available. Inspect `weather.fallback_inputs` in JSON to identify the affected inputs.

## Model updates

The client notifies you when a newer tested upstream revision is available. To install it explicitly, run:

```sh
./sondaml update
```

An update is tested before it becomes active. If an update fails, the previously installed engine remains usable. A running batch uses one model revision throughout. Historical archives and station grids can change between runs, even if the engine revision stays the same.

To see which upstream commit is installed, run `./sondaml version`. The client stores its active engine under `~/.sondaml` by default. Set `SONDAML_HOME` to choose another directory. To update the Python client itself, pull the latest version of this repository and run `./sondaml install` again.

### Hosted API updates

The hosted API checks the tested upstream revision hourly. After source tests pass, a clean build uses the deployed server adapter. The updater verifies predictions from the sealed executable before activation. The running service continues to answer requests during the build. Activation briefly restarts the service, then verifies a prediction over public HTTPS. If the public check fails, the updater restores the previous release and waits six hours before one automatic retry. A second failed cutover puts that model and adapter combination on hold for operator review. A newer tested revision remains eligible immediately. Server code and nginx configuration use separate, manual deployments. See the [server operating guide](deploy/README.md).

### If a live run shows only fallback values

Check the named feeds in the weather output. SH6 lookup runs in Python, while live space-weather polling runs in the installed Go executable. A system that applies outbound network permissions per executable may allow callsign lookups but block weather polling. If you manage those permissions, the active executable is under `SONDAML_HOME/engines` (by default `~/.sondaml/engines`). Historical mode fetches its own archives through Python. Both modes report which model inputs used fallback.
