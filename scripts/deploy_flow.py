"""
Deploys the ingestion flow to NiFi through its REST API, so the pipeline
runs with a single `docker compose up` (no manual template import).

Flow:  ListFile -> FetchFile -> ConvertRecord (CSV -> Parquet) -> PutS3Object (MinIO raw-zone)
       Every failure relationship goes to a dead-letter directory (PutFile).

Safe to re-run: if the flow already exists it is left as is and just started.
Standard library only, so it runs in a plain python image.
"""
import json
import os
import time
import urllib.error
import urllib.request

NIFI = os.getenv("NIFI_URL", "http://nifi:8080/nifi-api")
S3_ENDPOINT = os.getenv("S3_ENDPOINT", "http://minio:9000")
S3_ACCESS_KEY = os.getenv("S3_ACCESS_KEY", "minioadmin")
S3_SECRET_KEY = os.getenv("S3_SECRET_KEY", "minioadmin")
RAW_BUCKET = os.getenv("RAW_BUCKET", "raw-zone")
INPUT_DIR = os.getenv("INPUT_DIR", "/data/input")
DLQ_DIR = os.getenv("DEAD_LETTER_DIR", "/data/dead-letter")
FLOW_NAME = "csv-to-raw-zone"


def api(method, path, body=None):
    req = urllib.request.Request(
        NIFI + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as err:
        if err.code >= 500 or err.code in (404, 409) and method == "GET":
            raise ConnectionError(f"NiFi not ready ({err.code})") from err
        raise SystemExit(f"{method} {path} failed: {err.code} {err.read().decode()[:500]}")


def wait_for_nifi(timeout_s=600):
    print(f"Waiting for NiFi at {NIFI} ...", flush=True)
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            return api("GET", "/flow/process-groups/root")["processGroupFlow"]["id"]
        except (urllib.error.URLError, ConnectionError, OSError):
            time.sleep(5)
    raise SystemExit("NiFi did not become ready in time")


def new(kind, pg, component):
    return api("POST", f"/process-groups/{pg}/{kind}",
               {"revision": {"version": 0}, "component": component})


def processor(pg, name, ptype, x, y, props, auto_terminate=(), period="0 sec"):
    return new("processors", pg, {
        "name": name, "type": ptype, "position": {"x": x, "y": y},
        "config": {"properties": props, "schedulingPeriod": period,
                   "autoTerminatedRelationships": list(auto_terminate)},
    })["id"]


def connect(pg, src, dst, rels):
    new("connections", pg, {
        "source": {"id": src, "groupId": pg, "type": "PROCESSOR"},
        "destination": {"id": dst, "groupId": pg, "type": "PROCESSOR"},
        "selectedRelationships": rels,
        "backPressureObjectThreshold": 10000,
        "backPressureDataSizeThreshold": "1 GB",
    })


def build_flow(root):
    pg = new("process-groups", root, {"name": FLOW_NAME, "position": {"x": 0, "y": 0}})["id"]

    def service(name, stype, props):
        return new("controller-services", pg, {"name": name, "type": stype, "properties": props})["id"]

    csv_reader = service("CSVReader", "org.apache.nifi.csv.CSVReader", {
        "schema-access-strategy": "infer-schema", "CSV Format": "custom",
        "Skip Header Line": "true", "Trim Fields": "true",
    })
    parquet_writer = service("ParquetWriter (snappy)", "org.apache.nifi.parquet.ParquetRecordSetWriter", {
        "Schema Write Strategy": "no-schema", "schema-access-strategy": "inherit-record-schema",
        "compression-type": "SNAPPY",
    })

    P = "org.apache.nifi.processors.standard."
    list_file = processor(pg, "List CSV files", P + "ListFile", 0, 0, {
        "Input Directory": INPUT_DIR, "File Filter": r".*\.csv",
    }, period="10 sec")
    fetch_file = processor(pg, "Fetch file", P + "FetchFile", 0, 200, {})
    convert = processor(pg, "CSV to Parquet", P + "ConvertRecord", 0, 400, {
        "record-reader": csv_reader, "record-writer": parquet_writer,
        "include-zero-record-flowfiles": "false",
    })
    put_s3 = processor(pg, f"Upload to MinIO ({RAW_BUCKET})",
                       "org.apache.nifi.processors.aws.s3.PutS3Object", 0, 600, {
        "Bucket": RAW_BUCKET,
        "Object Key": "financial_risk/ingest_date=${now():format('yyyy-MM-dd')}/"
                      "${filename:substringBeforeLast('.')}.parquet",
        "Content Type": "application/vnd.apache.parquet",
        "Region": "us-east-1",
        "Endpoint Override URL": S3_ENDPOINT,
        "Access Key": S3_ACCESS_KEY,
        "Secret Key": S3_SECRET_KEY,
        "use-path-style-access": "true",
    }, auto_terminate=["success"])
    dead_letter = processor(pg, "Dead-letter (failed files)", P + "PutFile", 700, 400, {
        "Directory": DLQ_DIR, "Conflict Resolution Strategy": "replace",
    }, auto_terminate=["success", "failure"])

    connect(pg, list_file, fetch_file, ["success"])
    connect(pg, fetch_file, convert, ["success"])
    connect(pg, fetch_file, dead_letter, ["failure", "not.found", "permission.denied"])
    connect(pg, convert, put_s3, ["success"])
    connect(pg, convert, dead_letter, ["failure"])
    connect(pg, put_s3, dead_letter, ["failure"])
    return pg


def enable_services(pg):
    """Enable every controller service in the group (needs each one's current revision)."""
    services = api("GET", f"/flow/process-groups/{pg}/controller-services")["controllerServices"]
    for svc in services:
        if svc["component"]["state"] != "ENABLED":
            api("PUT", f"/controller-services/{svc['id']}/run-status",
                {"revision": svc["revision"], "state": "ENABLED"})


def main():
    root = wait_for_nifi()
    groups = api("GET", "/flow/process-groups/root")["processGroupFlow"]["flow"]["processGroups"]
    existing = [g["id"] for g in groups if g["component"]["name"] == FLOW_NAME]
    if existing:
        pg = existing[0]
        print(f"Flow '{FLOW_NAME}' already deployed ({pg})")
    else:
        pg = build_flow(root)
        print(f"Deployed flow '{FLOW_NAME}' ({pg})")
    enable_services(pg)
    time.sleep(3)  # let controller services finish enabling
    api("PUT", f"/flow/process-groups/{pg}", {"id": pg, "state": "RUNNING"})
    print("Flow started. NiFi UI: http://localhost:8080/nifi")


if __name__ == "__main__":
    main()
