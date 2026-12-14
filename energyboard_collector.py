#!/usr/bin/env python3
"""Copy consumption data from an energyboard.ch customer portal into VictoriaMetrics.

energyboard is the customer portal platform several Swiss utilities use (EWJR
among them). The portal's API is documented at https://api.energyboard.ch/;
every request names the utility in a `tenant` header.

Each value is pushed with the timestamp of the interval it belongs to (local
time in Zurich), so a graph shows it in the right place however late it
arrived.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

API_URL = "https://api.energyboard.ch"
TZ = ZoneInfo("Europe/Zurich")
TIMEOUT = 60
METRIC = "energyboard_consumption"

# Codes from the portal's own labels (common.units.* and
# repowerWebpartConsumption.stackLabels.* in its translations).
UNITS = {1: "kWh", 2: "kW", 3: "MWh", 5: "m3", 7: "CHF", 9: "%", 11: "l"}
TYPES = {1: "electricity", 4: "water", 5: "gas", 6: "heat", 19: "wastewater", 30: "electricity"}
DIRECTIONS = {0: "consumption", 1: "feed_in", 2: "self_consumption"}

# Scale as the API names it -> interval label and days fetched per request.
SCALES = {
    "QuarterHourly": ("15m", 14),
    "Hourly": ("1h", 31),
    "Daily": ("1d", 92),
}

log = logging.getLogger("energyboard")


class AuthError(Exception):
    """Login failed, or the session could not be (re)established."""


class Energyboard:
    """Minimal client for the energyboard customer portal API.

    POST /api/login/v2 answers with `token`: a JSON string holding an
    `access_token` (a JWT, sent as a bearer token) and a `refresh_token`.
    When the access token expires the API answers 401: the refresh token is
    tried first, then a fresh login.
    """

    def __init__(self, username: str, password: str, tenant: str, api_url: str = API_URL) -> None:
        self.username = username
        self.password = password
        self.api_url = api_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": "energyboard-collector",
                "Accept": "application/json",
                "tenant": tenant,
                "backoffice": "false",
            }
        )
        self.refresh_token: str | None = None

    def _set_token(self, raw: str) -> None:
        try:
            token = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            token = None
        if not isinstance(token, dict) or not token.get("access_token"):
            raise AuthError("the API answered without an access token")
        self.session.headers["Authorization"] = f"Bearer {token['access_token']}"
        self.refresh_token = token.get("refresh_token")

    def login(self) -> None:
        self.session.headers.pop("Authorization", None)
        self.refresh_token = None
        r = self.session.post(
            f"{self.api_url}/api/login/v2",
            json={"username": self.username, "password": self.password},
            timeout=TIMEOUT,
        )
        if r.status_code != 200:
            raise AuthError(f"login rejected: HTTP {r.status_code}")
        data = r.json()
        if not data.get("loginSuccessfull"):
            try:
                detail = json.loads(data.get("token") or "{}").get("error_description")
            except (ValueError, AttributeError):
                detail = None
            why = (data.get("errorCode") or ", ".join(data.get("requiredActions") or [])
                   or detail or "wrong credentials?")
            raise AuthError(f"login failed: {why}")
        if data.get("twoFactorAuthEnabled") and not data.get("token"):
            raise AuthError("the account uses two-factor authentication, which this collector can't answer")
        self._set_token(data.get("token"))
        log.info("logged in to energyboard")

    def refresh(self) -> bool:
        if not self.refresh_token:
            return False
        r = self.session.post(
            f"{self.api_url}/api/login/RefreshToken",
            json={"refreshToken": self.refresh_token},
            headers={"Accept": "text/plain"},
            timeout=TIMEOUT,
        )
        if r.status_code != 200:
            return False
        try:
            self._set_token(r.text)
        except AuthError:
            return False
        log.info("refreshed the access token")
        return True

    def request(self, method: str, path: str, **kwargs):
        """Call an API path and return its JSON. Renews the token once on 401."""
        if "Authorization" not in self.session.headers:
            self.login()
        url = f"{self.api_url}/api/{path.lstrip('/')}"
        for attempt in (1, 2):
            r = self.session.request(method, url, timeout=TIMEOUT, **kwargs)
            if r.status_code == 401 and attempt == 1:
                log.info("access token expired")
                if not self.refresh():
                    self.login()
                continue
            r.raise_for_status()
            return r.json() if r.content else None
        raise AuthError("still unauthorised after logging in again")

    def customers(self) -> list[dict]:
        return self.request("GET", "customers/getRelated") or []

    def contracts(self, subject_id: int) -> list[dict]:
        return self.request("GET", f"customers/{subject_id}/contracts") or []

    def consumption(self, subject_id: int, query: dict, scale: str, group: str, start: date, end: date) -> list[dict]:
        """Values for start..end. `end` is passed as the day after, so it is
        included whether the API reads toDate as inclusive or not; the caller
        drops what falls outside."""
        return (
            self.request(
                "POST",
                f"customers/{subject_id}/consumptions/values/queryConsumptionData",
                params={
                    "fromDate": f"{start:%Y-%m-%d}",
                    "toDate": f"{end + timedelta(days=1):%Y-%m-%d}",
                    "scale": scale,
                    "measurementKind": "Energy",
                    "measurementGroup": group,
                    "includeEV": "false",
                    "htNt": "false",
                },
                json=query,
            )
            or []
        )


@dataclass(frozen=True)
class Meters:
    """What one customer (subject) has: the body of a consumption query."""

    subject_id: int
    object_ids: list[int]
    metering_codes: list[str]

    def query(self) -> dict:
        return {
            "subjectIds": [self.subject_id],
            "objectIds": self.object_ids,
            "meteringCodes": self.metering_codes,
        }


def meters(subject_id: int, contracts: list[dict]) -> Meters:
    objects: list[int] = []
    codes: list[str] = []
    for c in contracts:
        if c.get("idObjekt") is not None and c["idObjekt"] not in objects:
            objects.append(c["idObjekt"])
        for m in c.get("messpunkt") or []:
            code = (m.get("meteringcode") or "").strip()
            if code and code not in codes:
                codes.append(code)
    return Meters(subject_id, objects, codes)


@dataclass(frozen=True)
class Sample:
    metering_code: str
    kind: str
    direction: str
    interval: str
    unit: str
    ts: datetime
    value: float

    @property
    def key(self) -> str:
        return f"{self.metering_code}/{self.kind}/{self.direction}/{self.interval}"

    @property
    def ms(self) -> int:
        return int(self.ts.timestamp() * 1000)

    def line(self) -> str:
        labels = ",".join(
            f'{k}="{_escape(v)}"'
            for k, v in (
                ("metering_code", self.metering_code),
                ("type", self.kind),
                ("direction", self.direction),
                ("interval", self.interval),
                ("unit", self.unit),
            )
        )
        return f"{METRIC}{{{labels}}} {self.value!r} {self.ms}"


def _escape(v: str) -> str:
    return v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _local(raw: str) -> datetime:
    """A date from the API in Zurich time. Dates without an offset are taken
    to be Zurich time already."""
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    return dt.astimezone(TZ) if dt.tzinfo else dt.replace(tzinfo=TZ)


def parse(rows: list[dict], scale: str, start: date, end: date) -> list[Sample]:
    """Samples between start and end (local dates, both included). Rows
    without a value and the portal's previous-year comparison rows are
    skipped."""
    interval = SCALES[scale][0]
    out: dict[tuple[str, int], Sample] = {}
    for row in rows:
        if row.get("value") is None or not row.get("date") or not row.get("meteringCode"):
            continue
        if (row.get("state") or "").startswith("-"):
            continue
        ts = _local(row["date"])
        if scale == "Daily":
            ts = datetime(ts.year, ts.month, ts.day, tzinfo=TZ)
        if not start <= ts.date() <= end:
            continue
        kind = row.get("consumptionType")
        direction = row.get("directionVariant") or 0
        unit = row.get("einheit")
        s = Sample(
            metering_code=row["meteringCode"],
            kind=TYPES.get(kind, f"type_{kind}"),
            direction=DIRECTIONS.get(direction, f"variant_{direction}"),
            interval=interval,
            unit=UNITS.get(unit, f"unit_{unit}"),
            ts=ts,
            value=float(row["value"]),
        )
        out[(s.key, s.ms)] = s
    return sorted(out.values(), key=lambda s: (s.key, s.ms))


class State:
    """Which timestamps were already pushed, per series, so nothing is sent twice."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.pushed: dict[str, dict[str, float]] = {}
        if path.exists():
            self.pushed = json.loads(path.read_text()).get("pushed", {})

    def has_series(self, key: str) -> bool:
        return key in self.pushed

    def new(self, samples: list[Sample]) -> list[Sample]:
        fresh = []
        for s in samples:
            old = self.pushed.get(s.key, {}).get(str(s.ms))
            if old is None:
                fresh.append(s)
            elif old != s.value:
                log.warning("%s at %s changed from %s to %s since it was pushed; kept the old value",
                            s.key, s.ts.isoformat(), old, s.value)
        return fresh

    def mark(self, samples: list[Sample]) -> None:
        for s in samples:
            self.pushed.setdefault(s.key, {})[str(s.ms)] = s.value

    def save(self, keep_after: date) -> None:
        """Write the state, forgetting timestamps before keep_after: those are
        never fetched again once a series has been backfilled."""
        cutoff = int(datetime(keep_after.year, keep_after.month, keep_after.day, tzinfo=TZ).timestamp() * 1000)
        pushed = {k: {t: v for t, v in sorted(ts.items()) if int(t) >= cutoff} for k, ts in self.pushed.items()}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"pushed": pushed}, separators=(",", ":")))
        tmp.replace(self.path)


def push(vm_url: str, samples: list[Sample]) -> None:
    if not samples:
        return
    body = "\n".join(s.line() for s in samples) + "\n"
    r = requests.post(f"{vm_url.rstrip('/')}/api/v1/import/prometheus", data=body.encode(), timeout=TIMEOUT)
    r.raise_for_status()


def chunks(start: date, end: date, days: int):
    while start <= end:
        stop = min(start + timedelta(days=days - 1), end)
        yield start, stop
        start = stop + timedelta(days=1)


@dataclass
class Config:
    username: str
    password: str
    tenant: str
    vm_url: str
    state_file: Path
    scale: str
    measurement_group: str
    lookback_days: int
    backfill_days: int
    interval_hours: float
    healthcheck_url: str | None

    @classmethod
    def from_env(cls, need_vm: bool = True) -> Config:
        required = ["ENERGYBOARD_USERNAME", "ENERGYBOARD_PASSWORD", "ENERGYBOARD_TENANT"]
        if need_vm:
            required.append("VM_URL")
        missing = [k for k in required if not os.environ.get(k)]
        if missing:
            sys.exit(f"missing environment variables: {', '.join(missing)}")
        scale = os.environ.get("ENERGYBOARD_SCALE", "Daily")
        if scale not in SCALES:
            sys.exit(f"ENERGYBOARD_SCALE must be one of {', '.join(SCALES)}")
        return cls(
            username=os.environ["ENERGYBOARD_USERNAME"],
            password=os.environ["ENERGYBOARD_PASSWORD"],
            tenant=os.environ["ENERGYBOARD_TENANT"],
            vm_url=os.environ.get("VM_URL", ""),
            state_file=Path(os.environ.get("STATE_FILE", "/data/state.json")),
            scale=scale,
            measurement_group=os.environ.get("ENERGYBOARD_MEASUREMENT_GROUP", "1"),
            lookback_days=int(os.environ.get("ENERGYBOARD_LOOKBACK_DAYS", "10")),
            backfill_days=int(os.environ.get("ENERGYBOARD_BACKFILL_DAYS", "730")),
            interval_hours=float(os.environ.get("ENERGYBOARD_INTERVAL_HOURS", "6")),
            healthcheck_url=os.environ.get("HEALTHCHECK_URL") or None,
        )


def fetch(client: Energyboard, cfg: Config, m: Meters, start: date, end: date) -> list[Sample]:
    samples = []
    for a, b in chunks(start, end, SCALES[cfg.scale][1]):
        rows = client.consumption(m.subject_id, m.query(), cfg.scale, cfg.measurement_group, a, b)
        samples += parse(rows, cfg.scale, a, b)
        time.sleep(0.5)
    return samples


def collect(client: Energyboard, cfg: Config, state: State, today: date) -> int:
    """Fetch and push everything new. Returns the number of samples pushed.

    Only whole days up to yesterday are fetched: the utility delivers a day's
    readings after it ends."""
    yesterday = today - timedelta(days=1)
    keep_after = today - timedelta(days=cfg.lookback_days + 30)
    total = 0
    for customer in client.customers():
        m = meters(customer["id"], client.contracts(customer["id"]))
        if not m.object_ids and not m.metering_codes:
            log.info("customer %s: no contracts with meters", m.subject_id)
            continue
        # A series seen for the first time gets the long backfill. Which
        # series exist is only known from the data, so look back the short
        # way first and widen it if anything in it is new.
        recent = fetch(client, cfg, m, yesterday - timedelta(days=cfg.lookback_days - 1), yesterday)
        # Only the new series take values from the backfill: older values of
        # known series were pushed before and are no longer in the state.
        unseen = {s.key for s in recent} - set(state.pushed)
        samples = recent
        if unseen:
            log.info("customer %s: backfilling %d day(s) for %s", m.subject_id, cfg.backfill_days,
                     ", ".join(sorted(unseen)))
            old = fetch(client, cfg, m, yesterday - timedelta(days=cfg.backfill_days - 1), yesterday)
            merged = {(s.key, s.ms): s for s in old if s.key in unseen}
            merged.update({(s.key, s.ms): s for s in recent})
            samples = sorted(merged.values(), key=lambda s: (s.key, s.ms))

        by_key: dict[str, list[Sample]] = {}
        for s in samples:
            by_key.setdefault(s.key, []).append(s)
        for key, series in sorted(by_key.items()):
            new = state.new(series)
            push(cfg.vm_url, new)
            state.mark(new)
            state.pushed.setdefault(key, {})
            # Saved after every series, so a failure later in the run can't
            # make the next run push these samples a second time.
            state.save(keep_after)
            total += len(new)
            log.info("%s: %d new sample(s)", key, len(new))
    return total


def dry_run(client: Energyboard, cfg: Config, today: date) -> None:
    """Print what the account has and the last few days as they would be
    pushed. Writes nothing."""
    yesterday = today - timedelta(days=1)
    for customer in client.customers():
        m = meters(customer["id"], client.contracts(customer["id"]))
        print(f"# customer {m.subject_id}: objects {m.object_ids}, metering codes {m.metering_codes}")
        rows = client.consumption(m.subject_id, m.query(), cfg.scale, cfg.measurement_group,
                                  yesterday - timedelta(days=2), yesterday)
        kinds = sorted({(r.get("consumptionType"), r.get("directionVariant"), r.get("einheit"), r.get("state"))
                        for r in rows}, key=str)
        print(f"# {len(rows)} row(s); (consumptionType, directionVariant, einheit, state) seen: {kinds}")
        for s in parse(rows, cfg.scale, yesterday - timedelta(days=2), yesterday):
            print(s.line())


def ping(url: str | None, suffix: str = "") -> None:
    if not url:
        return
    try:
        requests.get(url.rstrip("/") + suffix, timeout=10)
    except requests.RequestException as err:
        log.warning("healthcheck ping failed: %s", err)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--once", action="store_true", help="run once and exit, for cron")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the meters and the last few days instead of pushing anything")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    cfg = Config.from_env(need_vm=not args.dry_run)
    client = Energyboard(cfg.username, cfg.password, cfg.tenant)
    if args.dry_run:
        try:
            dry_run(client, cfg, datetime.now(TZ).date())
        except AuthError as err:
            sys.exit(str(err))
        return
    while True:
        try:
            state = State(cfg.state_file)
            n = collect(client, cfg, state, datetime.now(TZ).date())
            log.info("pushed %d sample(s)", n)
            ping(cfg.healthcheck_url)
        except Exception as err:  # keep running; the healthcheck reports it
            log.error("run failed: %s", err)
            ping(cfg.healthcheck_url, "/fail")
            if args.once:
                sys.exit(1)
        if args.once:
            return
        time.sleep(cfg.interval_hours * 3600)


if __name__ == "__main__":
    main()
