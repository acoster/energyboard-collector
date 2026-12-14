"""Runs the collector against a fake energyboard API and VictoriaMetrics."""

import json
import threading
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

import energyboard_collector as ec

TODAY = date(2026, 12, 14)
CODE = "CH1234567890123456789012345678901"


class Fake:
    """Shared state of the fake servers."""

    def __init__(self):
        self.imported: list[str] = []
        self.logins = 0
        self.refreshes = 0
        self.queries: list[dict] = []
        self.valid_tokens = {"access-0"}
        self.refresh_ok = True
        # (metering code, consumptionType, directionVariant, einheit) -> {day: value}
        self.series = {
            (CODE, 1, 0, 1): {TODAY - timedelta(days=d): 10.0 + d for d in range(1, 40)},
        }

    def rows(self, start: date, stop: date):
        out = []
        for (code, kind, direction, unit), days in self.series.items():
            for day, value in days.items():
                if start <= day < stop:
                    out.append({
                        "idSubjekt": 42, "idObjekt": 7, "date": f"{day}T00:00:00",
                        "value": value, "source": "x", "sourceId": 1, "einheit": unit,
                        "consumptionType": kind, "directionVariant": direction,
                        "state": "", "meteringCode": code,
                    })
                    # The portal adds previous-year comparison rows.
                    out.append({**out[-1], "state": "-preYear", "value": 999.0})
        return out


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(ec.time, "sleep", lambda s: None)
    fake = Fake()

    class Api(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, status, body=None, text=None):
            data = text.encode() if text is not None else json.dumps(body).encode() if body is not None else b""
            self.send_response(status)
            self.send_header("Content-Type", "text/plain" if text is not None else "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def body(self):
            n = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(n) if n else b""

        def token(self, prefix):
            fake.logins += prefix == "access"
            n = fake.logins + fake.refreshes
            tok = f"access-{n}"
            fake.valid_tokens = {tok}
            return json.dumps({"access_token": tok, "refresh_token": f"refresh-{n}", "token_type": "Bearer"})

        def authorised(self):
            assert self.headers["tenant"] == "EWJR"
            auth = self.headers.get("Authorization", "")
            return auth.removeprefix("Bearer ") in fake.valid_tokens

        def do_POST(self):
            u = urlparse(self.path)
            if u.path == "/api/import/prometheus" or u.path == "/api/v1/import/prometheus":
                fake.imported += [line for line in self.body().decode().splitlines() if line]
                return self.reply(204)
            if u.path == "/api/login/v2":
                creds = json.loads(self.body())
                if creds["password"] != "secret":
                    return self.reply(200, {"loginSuccessfull": False, "twoFactorAuthEnabled": False,
                                            "configuredMfaOption": "None"})
                return self.reply(200, {"loginSuccessfull": True, "twoFactorAuthEnabled": False,
                                        "configuredMfaOption": "None", "token": self.token("access")})
            if u.path == "/api/login/RefreshToken":
                self.body()
                if not fake.refresh_ok:
                    return self.reply(400, {"error": "invalid_grant"})
                fake.refreshes += 1
                return self.reply(200, text=self.token("refresh"))
            if not self.authorised():
                return self.reply(401)
            if u.path == "/api/customers/42/consumptions/values/queryConsumptionData":
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                q["body"] = json.loads(self.body())
                fake.queries.append(q)
                start = date.fromisoformat(q["fromDate"])
                stop = date.fromisoformat(q["toDate"])
                return self.reply(200, fake.rows(start, stop))
            self.reply(404)

        def do_GET(self):
            if not self.authorised():
                return self.reply(401)
            if self.path == "/api/customers/getRelated":
                return self.reply(200, [{"id": 42, "fullname": "Test", "tenantId": "EWJR"}])
            if self.path == "/api/customers/42/contracts":
                return self.reply(200, [
                    {"idVertrag": 1, "idObjekt": 7, "messpunkt": [{"meteringcode": CODE}, {"meteringcode": ""}]},
                    {"idVertrag": 2, "idObjekt": 7, "messpunkt": [{"meteringcode": CODE}]},
                ])
            self.reply(404)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Api)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}"
    cfg = ec.Config(
        username="me@example.com", password="secret", tenant="EWJR", vm_url=url,
        state_file=tmp_path / "state.json", scale="Daily", measurement_group="1",
        lookback_days=5, backfill_days=30, interval_hours=6, healthcheck_url=None,
    )
    client = ec.Energyboard(cfg.username, cfg.password, cfg.tenant, api_url=url)
    yield fake, cfg, client
    server.shutdown()


def run(cfg, client):
    return ec.collect(client, cfg, ec.State(cfg.state_file), TODAY)


def midnight_ms(day: date) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=ec.TZ).timestamp() * 1000)


def test_backfill_then_only_new(env):
    fake, cfg, client = env
    assert run(cfg, client) == 30
    first = fake.imported[0]
    assert first.startswith(
        f'energyboard_consumption{{metering_code="{CODE}",type="electricity",direction="consumption",'
        'interval="1d",unit="kWh"} '
    )
    assert all(" 999.0 " not in line for line in fake.imported)
    yesterday = TODAY - timedelta(days=1)
    assert f"11.0 {midnight_ms(yesterday)}" in "\n".join(fake.imported)
    q = fake.queries[0]
    assert q["scale"] == "Daily" and q["measurementKind"] == "Energy"
    assert q["body"] == {"subjectIds": [42], "objectIds": [7], "meteringCodes": [CODE]}

    # Nothing new: nothing pushed, and no second backfill.
    fake.imported.clear()
    fake.queries.clear()
    assert run(cfg, client) == 0
    assert fake.imported == []
    assert len(fake.queries) == 1

    # The next day arrives.
    fake.series[(CODE, 1, 0, 1)][TODAY] = 3.5
    assert ec.collect(client, cfg, ec.State(cfg.state_file), TODAY + timedelta(days=1)) == 1
    assert fake.imported == [fake.imported[0]] and f"3.5 {midnight_ms(TODAY)}" in fake.imported[0]


def test_new_series_backfills_only_itself(env):
    fake, cfg, client = env
    run(cfg, client)
    fake.imported.clear()
    fake.series[(CODE, 1, 1, 1)] = {TODAY - timedelta(days=d): 1.0 for d in range(1, 40)}
    assert run(cfg, client) == 30
    assert all('direction="feed_in"' in line for line in fake.imported)


def test_changed_value_is_not_pushed_twice(env):
    fake, cfg, client = env
    run(cfg, client)
    fake.imported.clear()
    fake.series[(CODE, 1, 0, 1)][TODAY - timedelta(days=2)] = 50.0
    assert run(cfg, client) == 0
    assert fake.imported == []


def test_expired_token_is_refreshed(env):
    fake, cfg, client = env
    run(cfg, client)
    fake.valid_tokens = set()
    run(cfg, client)
    assert fake.logins == 1 and fake.refreshes == 1


def test_failed_refresh_logs_in_again(env):
    fake, cfg, client = env
    run(cfg, client)
    fake.valid_tokens = set()
    fake.refresh_ok = False
    run(cfg, client)
    assert fake.logins == 2


def test_wrong_password(env):
    fake, cfg, client = env
    client.password = "nope"
    with pytest.raises(ec.AuthError, match="login failed"):
        run(cfg, client)
    assert not Path(cfg.state_file).exists()


def test_parse_dates_with_offsets():
    rows = [
        {"date": "2026-12-11T23:00:00Z", "value": 1.0, "meteringCode": "A", "consumptionType": 4,
         "directionVariant": 0, "einheit": 11, "state": ""},
        {"date": "2026-12-12T00:15:00+01:00", "value": 0.25, "meteringCode": "A", "consumptionType": 1,
         "directionVariant": 1, "einheit": 1, "state": ""},
        {"date": "2026-12-12T00:30:00", "value": None, "meteringCode": "A", "consumptionType": 1,
         "directionVariant": 0, "einheit": 1, "state": ""},
    ]
    day = ec.parse(rows[:1], "Daily", date(2026, 12, 12), date(2026, 12, 12))
    assert [(s.kind, s.unit, s.ms) for s in day] == [("water", "l", midnight_ms(date(2026, 12, 12)))]

    qh = ec.parse(rows[1:], "QuarterHourly", date(2026, 12, 12), date(2026, 12, 12))
    assert len(qh) == 1
    assert qh[0].ts.isoformat() == "2026-12-12T00:15:00+01:00"
    assert 'direction="feed_in",interval="15m",unit="kWh"' in qh[0].line()


def test_unknown_codes_are_kept():
    rows = [{"date": "2026-12-12T00:00:00", "value": 2.0, "meteringCode": "A", "consumptionType": 77,
             "directionVariant": 13, "einheit": 99, "state": ""}]
    (s,) = ec.parse(rows, "Daily", date(2026, 12, 12), date(2026, 12, 12))
    assert (s.kind, s.direction, s.unit) == ("type_77", "variant_13", "unit_99")


def test_state_prunes_old_entries(tmp_path):
    state = ec.State(tmp_path / "s.json")
    old = ec.Sample("A", "water", "consumption", "1d", "l", datetime(2025, 1, 1, tzinfo=ec.TZ), 1.0)
    new = ec.Sample("A", "water", "consumption", "1d", "l", datetime(2026, 12, 1, tzinfo=ec.TZ), 2.0)
    state.mark([old, new])
    state.save(date(2026, 11, 1))
    again = ec.State(tmp_path / "s.json")
    assert again.has_series(old.key)
    assert again.pushed[old.key] == {str(new.ms): 2.0}
