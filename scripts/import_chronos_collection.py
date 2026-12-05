"""Import the complete pinned Chronos collection with resumable server-side reads."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import PurePosixPath
import re
import time
from urllib.parse import quote, urlparse

from dotenv import load_dotenv
import httpx

from ingest import CHRONOS_SUBSETS, HF_ROOT, ROOT, clickhouse_client


DATASET = "https://huggingface.co/api/datasets/autogluon/chronos_datasets"
REVISION = HF_ROOT.rsplit("/", 1)[-1]
QUERY_SETTINGS = {
    "max_execution_time": 0,
    "input_format_parquet_allow_missing_columns": 0,
}


@dataclass(frozen=True)
class Shard:
    path: str
    size: int

    @property
    def filename(self):
        return PurePosixPath(self.path).name


@dataclass(frozen=True)
class Subset:
    name: str
    rows: int
    columns: frozenset[str]
    shards: tuple[Shard, ...]

    @property
    def bytes(self):
        return sum(shard.size for shard in self.shards)


def collection():
    with httpx.Client(timeout=30, follow_redirects=True) as http:
        response = http.get(f"{DATASET}/revision/{REVISION}")
        response.raise_for_status()
        card = response.json()["cardData"]
        details = {entry["config_name"]: entry for entry in card["dataset_info"]}
        tree_url = f"{DATASET}/tree/{REVISION}?recursive=true&limit=1000"
        files = []
        while tree_url:
            if urlparse(tree_url).hostname != "huggingface.co":
                raise ValueError(f"Unexpected Hugging Face tree host: {tree_url}")
            response = http.get(tree_url)
            response.raise_for_status()
            files.extend(Shard(file["path"], file["size"]) for file in response.json()
                         if file["type"] == "file" and file["path"].endswith(".parquet"))
            tree_url = response.links.get("next", {}).get("url")

    subsets = []
    seen = set()
    for config in card["configs"]:
        name = config["config_name"]
        if not re.fullmatch(r"[a-z0-9_]+", name):
            raise ValueError(f"Invalid table suffix: {name}")
        patterns = [file["path"] for file in config["data_files"]]
        shards = tuple(sorted(
            (file for file in files if any(fnmatchcase(file.path, pattern) for pattern in patterns)),
            key=lambda shard: shard.path,
        ))
        if not shards or seen.intersection(shards):
            raise ValueError(f"Missing or shared Parquet files for {name}")
        seen.update(shards)
        metadata = details[name]
        subset = Subset(
            name, sum(split["num_examples"] for split in metadata["splits"]),
            frozenset(field["name"] for field in metadata["features"]), shards,
        )
        if {"id", "timestamp"} - subset.columns:
            raise ValueError(f"Missing series identifiers or timestamps for {name}")
        subsets.append(subset)
    if len(seen) != len(files):
        raise ValueError(f"{len(files) - len(seen)} Parquet files are outside the dataset card")
    return sorted(subsets, key=lambda subset: subset.bytes, reverse=True)


def batches(shards, max_bytes):
    group = []
    size = 0
    for shard in shards:
        if group and (PurePosixPath(shard.path).parent != PurePosixPath(group[0].path).parent
                      or size + shard.size > max_bytes or len(group) == 64):
            yield group
            group = []
            size = 0
        group.append(shard)
        size += shard.size
    if group:
        yield group


def shard_url(shards):
    if len(shards) == 1:
        return f"{HF_ROOT}/{quote(shards[0].path, safe='/')}"
    parent = quote(str(PurePosixPath(shards[0].path).parent), safe="/")
    files = ",".join(quote(shard.filename, safe="") for shard in shards)
    return f"{HF_ROOT}/{parent}/{{{files}}}"


def identifier(name):
    return "`" + name.replace("\\", "\\\\").replace("`", "\\`") + "`"


def setup_subset(client, subset):
    table = f"chronos_{subset.name}"
    if subset.name not in CHRONOS_SUBSETS:
        client.command(f"""
            CREATE TABLE IF NOT EXISTS {table}
            ENGINE = ReplacingMergeTree
            ORDER BY (_hf_file, ifNull(toString(id), ''))
            AS SELECT *, toString(_file) AS _hf_file
            FROM url({{uri:String}}, 'Parquet')
            WHERE 0
        """, parameters={"uri": shard_url(subset.shards[:1])}, settings=QUERY_SETTINGS)
        actual = tuple(row[0] for row in client.query(f"DESCRIBE TABLE {table}").result_rows)
        if set(actual) != subset.columns | {"_hf_file"}:
            raise ValueError(f"Unexpected Parquet columns for {subset.name}: {actual}")
        return table, [column for column in actual if column != "_hf_file"]
    return table, []


def row_counts(client, table, files=None):
    where = "WHERE _hf_file IN {files:Array(String)}" if files else ""
    return dict(client.query(f"""
        SELECT _hf_file, count()
        FROM {table} FINAL
        {where}
        GROUP BY _hf_file
    """, parameters={"files": files} if files else None).result_rows)


def ingest_batch(client, table, columns, shards):
    file_names = [shard.filename for shard in shards]
    params = {"uri": shard_url(shards)}
    expected = dict(client.query("""
        SELECT _file, count(id) FROM url({uri:String}, 'Parquet') GROUP BY _file
    """, parameters=params, settings=QUERY_SETTINGS).result_rows)
    if set(expected) != set(file_names):
        raise ValueError(f"Unexpected source files in {table}: {expected}")
    quoted = ", ".join(map(identifier, columns))
    for attempt in range(3):
        present = row_counts(client, table, file_names)
        pending = [shard for shard in shards if present.get(shard.filename, 0) != expected[shard.filename]]
        if not pending:
            return sum(expected.values())
        try:
            client.command(f"""
                INSERT INTO {table} ({quoted}, _hf_file)
                SELECT {quoted}, toString(_file) FROM url({{uri:String}}, 'Parquet')
            """, parameters={"uri": shard_url(pending)}, settings=QUERY_SETTINGS)
        except Exception as error:
            print(f"{table} retry {attempt + 1}: {str(error).splitlines()[0][:350]}", flush=True)
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)
    actual = row_counts(client, table, file_names)
    if actual != expected:
        raise RuntimeError(f"{table} file counts differ: source={expected}, ClickHouse={actual}")
    return sum(expected.values())


def ingest_subset(subset, max_bytes):
    with clickhouse_client(send_receive_timeout=900) as client:
        table, columns = setup_subset(client, subset)
        if columns:
            if len({shard.filename for shard in subset.shards}) != len(subset.shards):
                raise ValueError(f"Non-unique Parquet filenames in {subset.name}")
            previous = row_counts(client, table)
            if sum(previous.values()) == subset.rows and set(previous) == {
                shard.filename for shard in subset.shards
            }:
                print(f"{subset.name}: {subset.rows:,} verified previously", flush=True)
                return subset.rows
            completed_bytes = 0
            for batch in batches(subset.shards, max_bytes):
                ingest_batch(client, table, columns, batch)
                completed_bytes += sum(shard.size for shard in batch)
                if subset.bytes > max_bytes:
                    print(f"{subset.name}: {completed_bytes / 1e9:.2f} / {subset.bytes / 1e9:.2f} GB verified",
                          flush=True)
        actual = client.query(f"SELECT count() FROM {table} FINAL").first_row[0]
        if actual != subset.rows:
            raise RuntimeError(f"{subset.name}: expected {subset.rows:,} series, found {actual:,}")
        print(f"{subset.name}: {actual:,} series verified", flush=True)
        return actual


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--subset", action="append", help="Limit the run to named HF subsets")
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--batch-gb", type=float, default=4.0)
    args = parser.parse_args()
    if args.workers < 1 or args.batch_gb <= 0:
        parser.error("--workers and --batch-gb must be positive")

    load_dotenv(ROOT / ".env")
    subsets = collection()
    if args.subset:
        chosen = set(args.subset)
        if chosen - {subset.name for subset in subsets}:
            parser.error("Unknown Chronos subset")
        subsets = [subset for subset in subsets if subset.name in chosen]
    total = sum(subset.bytes for subset in subsets)
    print(f"Chronos {REVISION[:8]}: {len(subsets)} subsets, {total / 1e9:.2f} GB", flush=True)
    completed = 0
    failures = []
    with ThreadPoolExecutor(args.workers) as pool:
        futures = {pool.submit(ingest_subset, subset, int(args.batch_gb * 1e9)): subset
                   for subset in subsets}
        for result in as_completed(futures):
            subset = futures[result]
            try:
                completed += result.result()
            except Exception as error:
                failures.append(subset.name)
                print(f"{subset.name} failed: {error}", flush=True)
    if failures:
        raise SystemExit("Failed subsets: " + ", ".join(failures))
    print(f"Verified {len(subsets)} subsets and {completed:,} time series", flush=True)


if __name__ == "__main__":
    main()
