# SondaML prediction API

**Rudy (N2WQ) created SondaML.** The API runs his model on the server and returns full-precision predictions. [Original model and source](https://github.com/N2WQ/GoCluster)

Send a JSON request to **`POST https://azure.s53m.com/sondaml/v1/predict`**. The same endpoint accepts single pairs and batches from browsers and scripts. It requires no API key.

## Make a prediction

This example looks up both stations through SH6 on the API host, reconstructs the weather for the requested UTC minute and evaluates the path at the specified frequency.

```sh
curl -sS https://azure.s53m.com/sondaml/v1/predict \
  -H 'Content-Type: application/json' \
  --data '{"pairs":[{"id":"qso-1","tx":"S53ZO","rx":"N2WQ","at":"29/11/2026 03:13","frequency_khz":7055,"mode":"CW"}]}'
```

For current conditions on all nine bands:

```json
{"pairs":[{"tx":"S53ZO","rx":"N2WQ"}]}
```

Each pair can have its own inputs.

| Field | Meaning |
|---|---|
| `id` | Optional string to identify the pair in the response. Use a unique ID for each item. |
| `tx`, `rx` | Transmitter and receiver callsigns. |
| `tx_grid`, `rx_grid` | Optional Maidenhead grid overrides, useful for portable or expedition stations. The API uses the centre of the supplied 4-, 6- or 8-character grid. Each override skips SH6 for that station. |
| `at` | Optional UTC date and minute in `DD/MM/YYYY HH:MM` format. Omit for live weather. Historical SH6 lookups use the station grid known today. |
| `hours` | Number of hourly predictions, 1–24, default 1. Historical times advance from the supplied minute and must all be in the past. The live outlook holds current weather fixed while advancing path geometry. |
| `band` | Evaluate one supported band at its model centre frequency, for example `"20m"`. |
| `frequency_khz` | Evaluate at the exact logged frequency in kHz, for example `7055`. Specify either this or `band`. Omit both to request all nine bands: 80, 60, 40, 30, 20, 17, 15, 12 and 10 m. |
| `mode` | Optional operating mode for an additional calibrated reception score. Raw prediction values are returned in every successful result. |

## Query multiple callsign pairs

Put each contact in the same `pairs` array. This example sends two contacts in one HTTP request and saves the full response to `results.json`.

```sh
curl --fail-with-body -sS https://azure.s53m.com/sondaml/v1/predict \
  -H 'Content-Type: application/json' \
  --data-binary @- -o results.json <<'JSON'
{
  "pairs": [
    {"id":"qso-1","tx":"S53ZO","rx":"N2WQ","at":"29/11/2026 03:13","frequency_khz":7055,"mode":"CW"},
    {"id":"qso-2","tx":"S53ZO","rx":"N3RD","at":"29/11/2026 03:15","frequency_khz":3531,"mode":"CW"}
  ]
}
JSON
```

With `jq` installed, print each contact ID alongside its predicted CW reception probability (rounded to a percentage) or its lookup error:

```sh
jq -r '.results[] | [.id, (.error // ((.predictions[0].mode_assessment.probability * 100 | round | tostring) + "%"))] | @tsv' results.json
```

For a larger log, save the same JSON structure in `pairs.json` and send it with `--data-binary @pairs.json`. Split large files according to the [batch limits](#batch-limits).

## Read a response

Results follow input order. For each successful pair the response identifies the two resolved grids, coordinates and location sources. A failed item carries its own error so other pairs can still succeed. Use the model identifier and upstream commit at the top of the response to identify the engine used.

Each prediction gives its UTC instant, band and frequency, short-path and long-path SNR and uncertainty (sigma), their combined values, whether the long path was evaluated, and its fractional share of predicted signal power. Raw SNR uses SondaML’s 100 W WSPR reference. `weight_lp` of `0.37` means the long path contributes 37% of the combined predicted power.

When you request a supported mode, the additional assessment gives the calibration offset, adjusted SNR, reception threshold and probability of clearing it under quiet receiving conditions. A probability of `0.37` means a 37% chance of clearing that threshold under the model. A successful two-way contact depends on both stations and actual conditions.

Use each prediction's `weather_id` to look up its input snapshot in the top-level `weather` object. Snapshots include model features, source diagnostics and fallback input names. Historical entries also include archive coverage. Historical snapshots are evaluated at the start of the corresponding UTC half-hour, using completed bins. Predictions in that half-hour share those inputs while each path is evaluated at its own exact UTC minute. Missing weather observations use the model’s own fill and decay rules. Infrastructure errors can instead return an error. Historical results reflect the archive revisions available when the request runs.

### Mode calibration

For the initial tested upstream model, the frequency-mode adjustment and quiet-baseline threshold are shown below. Both are in dB. The response carries the actual values for its revision.

| Mode | SNR adjustment | Reception threshold |
|---|---:|---:|
| CW | +8 | −14 |
| RTTY | +6 | −14 |
| FT8 | 0 | −24 |
| FT4 | 0 | −17 |
| PSK | 0 | −7 |
| USB, LSB | +6 | −5 |

## Batch limits

Start with at most **1,000 pairs**, **1,152 band-hour evaluations**, **two distinct historical UTC sample dates** and **256 KiB of JSON** per request. A pair with one exact frequency and one time consumes one evaluation. A pair with all nine bands for 24 hours consumes 216. A single request can contain 1,000 single-frequency, single-hour contacts. With all nine bands requested for one hour, the evaluation limit permits 128 pairs. Split longer contest logs into chunks; keeping the same dates together also helps reuse weather data.

The server limit is two simultaneous prediction requests. On HTTP 429, slow down and retry after a delay. 
