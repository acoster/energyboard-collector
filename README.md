# energyboard-collector

Copies consumption data from an energyboard customer portal into
VictoriaMetrics.

energyboard (by Evulution) is the customer portal behind several Swiss
utilities, EWJR's among them (https://ewjr.energyboard.ch). They all share one
API, https://api.energyboard.ch, and every request names the utility in a
`tenant` header: `EWJR` for EWJR. Other utilities on the platform should work
with their own tenant. It is in `configs.js` on their portal
(`var tenant = "..."`).

It logs in with your portal username and password, the same way the portal
does. Accounts with two-factor authentication are not supported.

Each value is pushed with the timestamp of the interval it belongs to (Zurich
time), so a graph shows it in the right place however late it arrived. Only
whole days up to yesterday are fetched: utilities deliver a day's readings
after it ends.

## What it writes

One series per metering point, type and direction:

```
energyboard_consumption{metering_code="CH10...",type="electricity",direction="consumption",interval="1d",unit="kWh"} 11.2 1797116400000
energyboard_consumption{metering_code="CH10...",type="electricity",direction="feed_in",interval="1d",unit="kWh"} 4.1 1797116400000
```

- `type`: `electricity`, `water`, `gas`, `heat`, `wastewater`
- `direction`: `consumption`, `feed_in` (solar returned to the grid),
  `self_consumption`
- `interval`: `1d`, `1h` or `15m`, from `ENERGYBOARD_SCALE`
- `unit`: `kWh`, `MWh`, `m3`, `l`

The API answers with numeric codes. The names above come from the portal's
own labels. A code that isn't known yet comes through as `type_<n>`,
`variant_<n>` or `unit_<n>`.

In Grafana, a bar chart of
`energyboard_consumption{type="electricity",direction="consumption"}` with the
interval set to `1d` shows kWh per day. Sum over a range with
`sum_over_time(energyboard_consumption{type="electricity"}[30d])`.

## Configuration

| Variable                        | Default            | Meaning                                                        |
| ------------------------------- | ------------------ | -------------------------------------------------------------- |
| `ENERGYBOARD_USERNAME`          | (required)         | Portal login (your email address)                              |
| `ENERGYBOARD_PASSWORD`          | (required)         | Portal password                                                |
| `ENERGYBOARD_TENANT`            | (required)         | The utility, e.g. `EWJR`                                       |
| `VM_URL`                        | (required)         | VictoriaMetrics base URL, e.g. `http://victoriametrics:8428`   |
| `ENERGYBOARD_SCALE`             | `Daily`            | `Daily`, `Hourly` or `QuarterHourly`                           |
| `ENERGYBOARD_MEASUREMENT_GROUP` | `1`                | Passed through to the API's `measurementGroup`                 |
| `STATE_FILE`                    | `/data/state.json` | Which values were already pushed                               |
| `ENERGYBOARD_LOOKBACK_DAYS`     | `10`               | Days fetched on each run, to catch late values                 |
| `ENERGYBOARD_BACKFILL_DAYS`     | `730`              | Days fetched the first time a series is seen                   |
| `ENERGYBOARD_INTERVAL_HOURS`    | `6`                | Time between runs                                              |
| `HEALTHCHECK_URL`               | (none)             | healthchecks.io URL, pinged after each run (`/fail` on errors) |

`QuarterHourly` and `Hourly` only return data for smart meters, and the
portal may ask you to accept its terms for quarter-hourly data first. To
collect daily and quarter-hourly values side by side, run two containers with
separate state files. The `interval` label keeps their series apart.

It runs in a loop by default. `--once` runs a single time and exits non-zero
on failure, for cron.

## Trying it first

`--dry-run` logs in, prints the customers, objects and metering codes it
finds and the last three days as they would be pushed, and writes nothing.
`VM_URL` isn't needed for it:

```sh
docker run --rm -e ENERGYBOARD_USERNAME -e ENERGYBOARD_PASSWORD -e ENERGYBOARD_TENANT=EWJR \
  ghcr.io/acoster/energyboard-collector:main --dry-run
```

It also lists the raw codes the API returned, which helps if a series shows up
as `type_<n>` or `unit_<n>`.

## Not pushing twice

VictoriaMetrics keeps every sample it is sent, so the same value pushed twice
would count twice in a sum. The state file records which timestamps were
pushed for each series, and only new ones are sent. It is written after every
series, so a run that fails halfway doesn't resend what it already sent.
Losing the state file means the next run backfills again: either keep it on a
volume, or turn on deduplication in VictoriaMetrics
(`-dedup.minScrapeInterval` at most the smallest interval you collect).

A value that changes after it was pushed is logged as a warning and not sent
again.

Check that VictoriaMetrics keeps data long enough (`-retentionPeriod`). This
data is only interesting over years.

## Running it

```yaml
services:
  energyboard-collector:
    image: ghcr.io/acoster/energyboard-collector:main
    restart: unless-stopped
    environment:
      ENERGYBOARD_USERNAME: ${ENERGYBOARD_USERNAME}
      ENERGYBOARD_PASSWORD: ${ENERGYBOARD_PASSWORD}
      ENERGYBOARD_TENANT: EWJR
      VM_URL: http://victoriametrics:8428
      HEALTHCHECK_URL: ${ENERGYBOARD_HC_URL}
    volumes:
      - energyboard-state:/data

volumes:
  energyboard-state:
```

The container runs as `nobody` (65534). With a bind mount instead of a named
volume, `chown 65534:65534` the host directory first.

Images are built for amd64 and arm64. Releases come from tags: pushing
`v1.2.3` publishes `1.2.3`, `1.2`, `1` and `latest`. Every push to `main`
also publishes `main`, for trying things out before a release.

To release, tag a commit on `main` and push the tag:

```sh
git tag v0.1.0 && git push origin v0.1.0
```

## Development

```sh
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest -q
```

The tests run the collector against a fake energyboard API and
VictoriaMetrics, including an expired token, a failed token refresh and a
wrong password.

## License

Licensed under the [Apache License 2.0](LICENSE).
