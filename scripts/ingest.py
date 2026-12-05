"""Load public source records into the Project Heatwave ClickHouse database."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, date, datetime, time, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import time as clock
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import clickhouse_connect
from dotenv import load_dotenv
import httpx


ROOT = Path(__file__).resolve().parents[1]
RTE = "https://odre.opendatasoft.com/api/explore/v2.1/catalog/datasets"
EDF = "https://opendata.edf.fr/data-fair/api/v1/datasets"
HUBEAU = "https://hubeau.eaufrance.fr/api"
ENERGY = "https://api.energy-charts.info"
OPEN_METEO_ARCHIVE = "https://single-runs-api.open-meteo.com/v1/forecast"
OPEN_METEO_PREVIOUS = "https://previous-runs-api.open-meteo.com/v1/forecast"
OPEN_METEO_LIVE = "https://api.open-meteo.com/v1/forecast"
EDF_HISTORY = "historique-des-indisponibilites-des-moyens-de-production-de-edf-sa-depuis-2015"
EDF_RECENT = "indisponibilites-des-moyens-de-production-edf-sa"
HF_ROOT = (
    "https://huggingface.co/datasets/autogluon/chronos_datasets/resolve/"
    "eeecad0b82a8c237e212ce6f8d1abecb513e2cec"
)
CHRONOS_SUBSETS = {
    "monash_electricity_hourly": ("monash_electricity_hourly", 1, 321, "target", ()),
    "electricity_15min": ("electricity_15min", 1, 370, "consumption_kW", ()),
    "ercot": ("ercot", 1, 8, "target", ()),
    "weatherbench_hourly_2m_temperature": (
        "weatherbench_hourly/2m_temperature", 9, 2048, "target",
        ("latitude Float64", "longitude Float64", "level Nullable(Float64)", "subset Nullable(String)"),
    ),
}

RIVER_TEMPERATURE_STATIONS = (
    "05117000", "05152000", "05154250", "05174000", "04051850",
    "06092000", "06580437", "06115700", "06121500", "06115080",
    "06069650", "04049625", "04072150", "06117220", "03057000", "04096430",
    "06800000", "06594900", "04068550",
)
RIVER_FLOW_ENTITIES = (
    "O614001001", "V1630020", "V3030020", "K408001001", "K418001010",
    "K435001010", "V453001002", "V401001002", "K683002001", "L140061001",
    "B700001002", "A793061002",
)
WEATHER_LOCATIONS = {
    "golfech": (44.106, 0.845),
    "paris": (48.86, 2.35),
    "toulouse": (43.60, 1.44),
    "lyon": (45.76, 4.84),
    "orleans": (47.90, 1.90),
    "bordeaux": (44.84, -0.58),
}
WEATHER_FIELDS = (
    "temperature_2m", "relative_humidity_2m", "shortwave_radiation",
    "precipitation", "wind_speed_10m",
)
RAW_COLUMNS = (
    "source", "series_key", "observed_at", "issued_at", "source_url",
    "content_hash", "payload",
)


def clickhouse_client(send_receive_timeout=160):
    return clickhouse_connect.get_client(
        host=os.environ["CLICKHOUSE_HOST"],
        port=int(os.environ.get("CLICKHOUSE_PORT", "8443")),
        database=os.environ["CLICKHOUSE_DATABASE"],
        username=os.environ["CLICKHOUSE_USER"],
        password=os.environ["CLICKHOUSE_PASSWORD"],
        secure=os.environ.get("CLICKHOUSE_SECURE", "true").lower() == "true",
        connect_timeout=15,
        send_receive_timeout=send_receive_timeout,
    )


def setup_raw(client):
    client.command("""
        CREATE TABLE IF NOT EXISTS source_records (
            source LowCardinality(String),
            series_key String,
            observed_at Nullable(DateTime64(3, 'UTC')),
            issued_at Nullable(DateTime64(3, 'UTC')),
            source_url String,
            content_hash FixedString(64),
            payload String CODEC(ZSTD(3)),
            ingested_at DateTime64(3, 'UTC') DEFAULT now64(3)
        )
        ENGINE = ReplacingMergeTree
        ORDER BY (source, series_key, content_hash)
    """)


def request_json(http, url, params=None):
    for attempt in range(4):
        try:
            response = http.get(url, params=params)
            if response.status_code not in (429, 500, 502, 503, 504):
                response.raise_for_status()
                return response
            response.raise_for_status()
        except (httpx.TransportError, httpx.HTTPStatusError) as error:
            if isinstance(error, httpx.HTTPStatusError) and error.response.status_code not in (
                429, 500, 502, 503, 504,
            ):
                raise
            if attempt == 3:
                raise
            clock.sleep(2 ** attempt)


def parse_time(value):
    if not value:
        return None
    result = datetime.fromisoformat(value)
    return result.replace(tzinfo=UTC) if result.tzinfo is None else result.astimezone(UTC)


def record(source, key, payload, url, observed_at=None, issued_at=None):
    normalized = {
        name: value for name, value in payload.items()
        if name not in ("_score", "_rand", "_i", "generationtime_ms")
    }
    fingerprint = json.dumps(
        [observed_at.isoformat() if observed_at else None,
         issued_at.isoformat() if issued_at else None, normalized],
        ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    )
    return (
        source, str(key), observed_at, issued_at, str(url),
        hashlib.sha256(fingerprint.encode()).hexdigest(),
        json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
    )


def pages(http, url, params, items_key):
    origin = urlparse(url).hostname
    while url:
        response = request_json(http, url, params)
        data = response.json()
        for item in data[items_key]:
            yield response.url, item
        url = data.get("next")
        if url and urlparse(url).hostname != origin:
            raise ValueError(f"Unexpected pagination host for {origin}")
        params = None


def rte_rows(http, dataset, start, end):
    zone = ZoneInfo("Europe/Paris")
    lower = datetime.combine(start, time.min, zone).isoformat()
    upper = datetime.combine(end, time.min, zone).isoformat()
    params = {"where": f"date_heure >= '{lower}' AND date_heure < '{upper}'"}
    response = request_json(http, f"{RTE}/{dataset}/exports/json", params)
    return [
        record(dataset, row.get("code_insee_region") or "FR", row, response.url,
               observed_at=parse_time(row["date_heure"]))
        for row in response.json()
    ]


def edf_rows(http, source, dataset, query=None):
    params = {"size": 1000, "sort": "_i"}
    if query:
        params["qs"] = query
    url = f"{EDF}/{dataset}/lines"
    return [
        record(
            source, row.get("identifiant") or row.get("_id") or row.get("centrale"),
            row, page_url, observed_at=parse_time(row.get("date_de_debut")),
            issued_at=parse_time(row.get("date_de_publication")),
        )
        for page_url, row in pages(http, url, params, "results")
    ]


def river_rows(http, kind, station, start, end):
    last = end - timedelta(days=1)
    if kind == "temperature":
        url = f"{HUBEAU}/v1/temperature/chronique"
        params = {
            "code_station": station, "date_debut_mesure": start,
            "date_fin_mesure": last, "size": 1000,
        }
    else:
        url = f"{HUBEAU}/v2/hydrometrie/obs_elab"
        params = {
            "code_entite": station, "grandeur_hydro_elab": "QmnJ", "size": 1000,
            "date_debut_obs_elab": start, "date_fin_obs_elab": last,
        }
    records = []
    for page_url, row in pages(http, url, params, "data"):
        if kind == "temperature":
            moment = f"{row['date_mesure_temp']}T{row['heure_mesure_temp']}"
        else:
            moment = row["date_obs_elab"]
        records.append(record(
            f"hubeau_river_{kind}", row.get("code_station") or row.get("code_site") or station,
            row, page_url,
            observed_at=parse_time(moment), issued_at=parse_time(row.get("date_prod")),
        ))
    return records


def live_flow_rows(http, station):
    response = request_json(http, f"{HUBEAU}/v2/hydrometrie/observations_tr", {
        "code_entite": station, "grandeur_hydro": "Q", "size": 288,
        "sort": "desc",
    })
    return [
        record("hubeau_river_flow_live", row.get("code_station") or row.get("code_site") or station,
               row, response.url,
               observed_at=parse_time(row["date_obs"]))
        for row in response.json()["data"]
    ]


def weather_params(locations):
    return {
        "latitude": ",".join(str(pair[0]) for pair in locations.values()),
        "longitude": ",".join(str(pair[1]) for pair in locations.values()),
        "timezone": "GMT",
    }


def weather_rows(http, run=None, locations=WEATHER_LOCATIONS, forecast_days=2):
    params = {
        **weather_params(locations), "hourly": ",".join(WEATHER_FIELDS),
        "models": "ecmwf_ifs", "forecast_days": forecast_days,
    }
    if run:
        # A date selects its 00 UTC run; a datetime selects that exact run hour.
        params["run"] = run.strftime("%Y-%m-%dT%H:%M") if isinstance(run, datetime) else f"{run}T00:00"
    response = request_json(http, OPEN_METEO_ARCHIVE if run else OPEN_METEO_LIVE, params)
    return unpack_weather(
        response, "open_meteo_archived" if run else "open_meteo_live",
        "ecmwf_ifs", locations, parse_time(params.get("run")),
    )


def previous_weather_rows(http, start, end, locations=WEATHER_LOCATIONS):
    fields = (*WEATHER_FIELDS, "temperature_2m_previous_day1")
    response = request_json(http, OPEN_METEO_PREVIOUS, {
        **weather_params(locations), "hourly": ",".join(fields), "models": "gfs_seamless",
        "start_date": start, "end_date": end - timedelta(days=1),
    })
    return unpack_weather(response, "open_meteo_previous_runs", "gfs_seamless", locations)


def unpack_weather(response, source, model, locations, issued_at=None):
    names = list(locations)
    results = response.json()
    results = results if isinstance(results, list) else [results]
    if len(results) != len(names):
        raise ValueError("Open-Meteo did not return every requested location")
    rows = []
    for name, result in zip(names, results, strict=True):
        hourly = result["hourly"]
        metadata = {key: value for key, value in result.items() if key != "hourly"}
        metadata["model"] = model
        for index, valid_at in enumerate(hourly["time"]):
            payload = {**metadata, "time": valid_at}
            payload.update({key: values[index] for key, values in hourly.items() if key != "time"})
            rows.append(record(source, name, payload, response.url,
                               observed_at=parse_time(valid_at), issued_at=issued_at))
    return rows


def energy_rows(http, kind, start, end):
    params = {"start": start, "end": end - timedelta(days=1)}
    params["bzn" if kind == "price" else "country"] = "FR" if kind == "price" else "fr"
    response = request_json(http, f"{ENERGY}/{kind}", params)
    data = response.json()
    if kind == "price":
        series = {"price": data["price"]}
    else:
        series = {entry["name"]: entry["data"] for entry in data["production_types"]}
    metadata = {key: value for key, value in data.items()
                if key not in ("unix_seconds", "price", "production_types")}
    return [
        record(
            f"energy_charts_{kind}", "FR",
            {**metadata, "unix_seconds": stamp, **{key: values[index] for key, values in series.items()}},
            response.url, observed_at=datetime.fromtimestamp(stamp, UTC),
        )
        for index, stamp in enumerate(data["unix_seconds"])
    ]


def catalog_jobs():
    return [
        ("EDF fleet", edf_rows, ("edf_nuclear_fleet", "centrales-de-production-nucleaire-edf")),
        ("EDF thermal limits", edf_rows, (
            "edf_thermal_limits",
            "seuils-et-limites-des-rejets-thermiques-aux-abords-des-centrales-nucleaires-d-edf-sa",
        )),
    ]


def backfill_jobs(start, end, weather_mode):
    jobs = catalog_jobs()
    for dataset in ("eco2mix-national-cons-def", "eco2mix-regional-cons-def"):
        jobs.append((dataset, rte_rows, (dataset, start, end)))
    query = f"date_de_debut:[* TO {end}}} AND date_de_fin:[{start} TO *]"
    jobs.append(("EDF historical notices", edf_rows, ("edf_remit_history", EDF_HISTORY, query)))
    for kind, stations in (
        ("temperature", RIVER_TEMPERATURE_STATIONS), ("flow", RIVER_FLOW_ENTITIES),
    ):
        for station in stations:
            jobs.append((f"river {kind} {station}", river_rows, (kind, station, start, end)))
    for kind in ("price", "public_power"):
        jobs.append((f"Energy Charts {kind}", energy_rows, (kind, start, end)))
    if weather_mode == "previous":
        jobs.append(("Open-Meteo previous runs", previous_weather_rows, (start, end)))
    else:
        for offset in range((end - start).days):
            run = start + timedelta(days=offset)
            jobs.append((f"weather {run}", weather_rows, (run,)))
    return jobs


def live_jobs(today):
    jobs = [
        (dataset, rte_rows, (dataset, today - timedelta(days=1), today + timedelta(days=1)))
        for dataset in ("eco2mix-national-tr", "eco2mix-regional-tr")
    ]
    jobs.append(("Open-Meteo live", weather_rows, ()))
    jobs.append(("EDF current notices", edf_rows, (
        "edf_remit_live", EDF_RECENT, f"date_de_publication:[{today - timedelta(days=7)} TO *]",
    )))
    for kind in ("price", "public_power"):
        jobs.append((f"Energy Charts {kind}", energy_rows, (
            kind, today - timedelta(days=1), today + timedelta(days=1),
        )))
    for station in RIVER_FLOW_ENTITIES:
        jobs.append((f"live flow {station}", live_flow_rows, (station,)))
    return jobs


def site_weather_jobs(client, start, end):
    sites = client.query("""
        SELECT JSONExtractString(payload, 'centrale') AS site,
               any(JSONExtractString(payload, '_geopoint')) AS point
        FROM source_records FINAL WHERE source = 'edf_nuclear_fleet'
        GROUP BY site ORDER BY site
    """).result_rows
    if not sites:
        raise ValueError("Load the EDF fleet catalog before fetching site weather")
    jobs = []
    for offset in range(0, len(sites), 6):
        locations = {}
        for site, point in sites[offset:offset + 6]:
            key = "edf_" + re.sub(r"[^a-z0-9]+", "_", site.lower()).strip("_")
            locations[key] = tuple(map(float, point.split(",")))
        if start:
            jobs.append((f"EDF site weather {offset + 1}", previous_weather_rows,
                         (start, end, locations)))
        else:
            jobs.append((f"EDF site weather {offset + 1}", weather_rows, (None, locations)))
    return jobs


def ingest_public(client, jobs):
    failures = []
    with httpx.Client(timeout=35, follow_redirects=True) as http, ThreadPoolExecutor(5) as pool:
        futures = {pool.submit(fetch, http, *args): name for name, fetch, args in jobs}
        for result in as_completed(futures):
            name = futures[result]
            try:
                rows = result.result()
                for start in range(0, len(rows), 4000):
                    client.insert("source_records", rows[start:start + 4000], column_names=RAW_COLUMNS)
                print(f"{name}: {len(rows):,} source records", flush=True)
            except Exception as error:
                failures.append(name)
                print(f"{name} failed: {error}", flush=True)
    return failures


def ingest_chronos(client, subset, parquet):
    directory, shard_count, expected_series, target, extra_columns = CHRONOS_SUBSETS[subset]
    table = f"chronos_{subset}"
    schema = (
        "id String", "timestamp Array(DateTime64(3, 'UTC'))",
        f"{target} Array(Nullable(Float64))", *extra_columns,
    )
    columns = tuple(definition.split(maxsplit=1)[0] for definition in schema)
    client.command(
        f"CREATE TABLE IF NOT EXISTS {table} ({', '.join(schema)}) "
        "ENGINE = ReplacingMergeTree ORDER BY id"
    )
    if parquet:
        with parquet.open("rb") as stream:
            client.raw_insert(table, columns, stream, fmt="Parquet")
    else:
        with httpx.Client(timeout=100, follow_redirects=True) as http:
            for shard in range(shard_count):
                url = f"{HF_ROOT}/{directory}/train-{shard:05d}-of-{shard_count:05d}.parquet"
                with http.stream("GET", url) as response:
                    response.raise_for_status()
                    client.raw_insert(table, columns, response.iter_bytes(256 * 1024), fmt="Parquet")
    count, samples = client.query(
        f"SELECT count(), sum(length({target})) FROM {table} FINAL"
    ).first_row
    if count != expected_series:
        raise RuntimeError(f"Expected {expected_series} series in {table}, found {count}")
    print(f"{table}: {count:,} series, {samples:,} samples", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_subparsers(dest="mode", required=True)
    backfill = mode.add_parser("backfill", help="Load records by date range")
    backfill.add_argument("--start", required=True, type=date.fromisoformat)
    backfill.add_argument("--end", required=True, type=date.fromisoformat, help="Exclusive end date")
    backfill.add_argument("--weather", choices=("single", "previous"), default="single",
                          help="Use fixed lead-time GFS series for periods before the single-run archive")
    mode.add_parser("live", help="Fetch the latest available public records once")
    site_weather = mode.add_parser("site-weather", help="Load weather for EDF fleet locations")
    site_weather.add_argument("--start", type=date.fromisoformat)
    site_weather.add_argument("--end", type=date.fromisoformat, help="Exclusive end date")
    chronos = mode.add_parser("chronos", help="Load a complete Chronos subset")
    chronos.add_argument("--subset", choices=CHRONOS_SUBSETS, default="monash_electricity_hourly")
    chronos.add_argument("--parquet", type=Path, help="Use an already downloaded Parquet file")
    args = parser.parse_args()
    if args.mode in ("backfill", "site-weather"):
        if bool(args.start) != bool(args.end):
            parser.error("--start and --end must be given together")
        if args.start and args.start >= args.end:
            parser.error("--end must be after --start")

    load_dotenv(ROOT / ".env")
    with clickhouse_client() as client:
        if args.mode == "chronos":
            ingest_chronos(client, args.subset, args.parquet)
        else:
            setup_raw(client)
            if args.mode == "backfill":
                jobs = backfill_jobs(args.start, args.end, args.weather)
            elif args.mode == "site-weather":
                jobs = site_weather_jobs(client, args.start, args.end)
            else:
                jobs = live_jobs(datetime.now(ZoneInfo("Europe/Paris")).date())
            failures = ingest_public(client, jobs)
            if failures:
                raise SystemExit("Failed sources: " + ", ".join(failures))


if __name__ == "__main__":
    main()
