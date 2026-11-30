# NiFi → MinIO → Spark: a Local Lakehouse ETL

![Apache NiFi](https://img.shields.io/badge/Apache%20NiFi-1.23-728E9B)
![MinIO](https://img.shields.io/badge/MinIO-S3%20compatible-C72E49?logo=minio&logoColor=white)
![Apache Spark](https://img.shields.io/badge/Apache%20Spark-3.4-E25A1C?logo=apachespark&logoColor=white)
![Delta Lake](https://img.shields.io/badge/Delta%20Lake-2.4-00ADD4)
![Docker Compose](https://img.shields.io/badge/Docker%20Compose-one%20command-2496ED?logo=docker&logoColor=white)

A containerised **lakehouse ETL pipeline** with a raw zone and a clean zone on S3-compatible object storage:

- **Apache NiFi** picks up CSV files, converts them to compressed **Parquet** and lands them in the MinIO **raw zone**, partitioned by ingest date.
- A **Spark** job on a standalone cluster cleans, types, deduplicates and enriches the data, then writes **Delta Lake** tables to the **clean zone**: a record-level table and a BI-ready aggregate.

Everything (object store, buckets, NiFi flow, Spark cluster and the job) is set up as code and runs with **one command**.

<p align="center">
  <img src="docs/nifi-flow.png" alt="NiFi flow: list, fetch, CSV to Parquet, upload to MinIO, with dead-letter handling" width="100%"/>
</p>

---

## ⚡ Run it

**Requirements:** Docker with Compose v2, about 6 GB of RAM for Docker, and internet access for the first build.

```bash
git clone https://github.com/crypticwisdom/nifi-spark-minio-etl.git && cd nifi-spark-minio-etl
docker compose up -d --build
```

The first build takes a few minutes because MinIO is compiled from source (see [why](#-design-choices)). After that, a full run from cold start to Delta tables takes **about 75 seconds**:

1. `minio-init` creates the `raw-zone` and `clean-zone` buckets.
2. `flow-deployer` builds and starts the NiFi flow through NiFi's REST API.
3. NiFi converts `data/input/financial_risk_assessment.csv` (15,000 rows) to Parquet and uploads it to `raw-zone/financial_risk/ingest_date=YYYY-MM-DD/`.
4. `spark-job` waits for the raw data, then writes the `loans` and `risk_summary_by_purpose` Delta tables to `clean-zone`.

```bash
docker compose logs -f spark-job    # watch the Spark job
```

| UI | URL | Login |
|---|---|---|
| NiFi | http://localhost:8080/nifi | none |
| MinIO console | http://localhost:9001 | `minioadmin` / `minioadmin` |
| Spark master | http://localhost:8081 | none |

**Re-run the Spark job** (for example after adding a CSV to `data/input/`):

```bash
docker compose up spark-job
```

**Skip NiFi** and read the CSV directly:

```bash
docker compose run --rm spark-job /opt/spark/bin/spark-submit \
  --master spark://spark-master:7077 --conf spark.jars.ivy=/tmp/.ivy \
  /opt/spark/work-dir/processor.py --source csv
```

**Tear down:**

```bash
docker compose down -v
```

<p align="center">
  <img src="docs/spark-job.png" alt="Spark job output: rows read, Delta tables written, sample rows and the summary table" width="100%"/>
</p>

<p align="center">
  <img src="docs/minio-clean-zone.png" alt="MinIO console showing the clean-zone Delta tables" width="49%"/>
  <img src="docs/spark-ui.png" alt="Spark master UI with the finished application" width="49%"/>
</p>

---

## 🏗️ Architecture

```mermaid
flowchart LR
    CSV[/"data/input/*.csv<br/>(landing zone)"/]

    subgraph NIFI["Apache NiFi · csv-to-raw-zone"]
        L["ListFile<br/>stateful, every 10 s"] --> F[FetchFile]
        F --> C["ConvertRecord<br/>CSV → Parquet (snappy)"]
        C --> S3["PutS3Object"]
        F & C & S3 -. failure .-> DLQ["PutFile → data/dead-letter"]
    end

    subgraph LAKE["MinIO (S3 API)"]
        RAW[("raw-zone<br/>financial_risk/ingest_date=…/*.parquet")]
        CLEAN[("clean-zone<br/>Delta tables")]
    end

    subgraph SPARK["Spark 3.4 standalone cluster"]
        J["processor.py<br/>normalise · type · dedupe<br/>impute · enrich"]
    end

    CSV --> L
    S3 --> RAW
    RAW --> J
    J --> T1["loans<br/>(partitioned by risk_rating)"]
    J --> T2["risk_summary_by_purpose"]
    T1 & T2 --> CLEAN
    CLEAN --> BI["BI / ML / SQL<br/>(Trino, DuckDB, Spark SQL…)"]
```

| Service | Role |
|---|---|
| `minio` | S3-compatible object store for the data lake. API on `:9000`, console on `:9001`. |
| `minio-init` | Creates the buckets idempotently with `mc mb --ignore-existing`. |
| `nifi` | Ingestion. `data/input` is mounted **read-only**, so source files are never changed. |
| `flow-deployer` | `scripts/deploy_flow.py` builds, enables and starts the NiFi flow through the REST API. Safe to re-run. |
| `spark-master`, `spark-worker` | Spark standalone cluster. |
| `spark-job` | `spark-scripts/processor.py` runs once and exits. Use `docker compose up spark-job` to run it again. |

### What the Spark job does

| Step | Detail |
|---|---|
| **Normalise names** | `Credit Score`, `Credit_Score` and `credit score` all become `credit_score`. NiFi's Avro-based Parquet writer replaces spaces with `_`, so this step makes the job work the same on NiFi output and on raw CSV. |
| **Type and standardise** | Cast numeric columns to `double`. Trim and lower-case categorical values and snake_case them (`Port Elizabeth` → `port_elizabeth`). |
| **Deduplicate** | Drop exact duplicate records, for example the same file landed twice. |
| **Measure, then impute** | Record `missing_value_count` per row **before** filling gaps. Then fill numeric gaps with the column **median** and categorical gaps with `unknown`. |
| **Enrich** | Add `risk_rating_score` (low=1, medium=2, high=3), `loan_to_income` and `processed_at`. |
| **Write** | `clean-zone/loans`: Delta, partitioned by `risk_rating`, one file per partition. `clean-zone/risk_summary_by_purpose`: Delta, 12-row aggregate. |

**Verified on the sample data:** 15,000 rows in and 15,000 rows out. **9,284 rows (62%) had at least one missing numeric value**, which is why the imputation strategy matters (see below).

---

## 🧠 Design choices

**Raw and clean zones (medallion-style).** The raw zone keeps an exact, replayable copy of what arrived, as typed Parquet partitioned by ingest date. The clean zone holds business-ready tables. If the cleaning logic changes, rebuild the clean zone from raw. You never need to go back to the source system.

**Parquet at the edge, Delta in the clean zone.** NiFi writes Parquet because it is columnar and typed: 2.04 MB of CSV becomes 441 KB of snappy Parquet, **4.6× smaller**. Clean tables use **Delta Lake** for ACID overwrites (readers never see half-written data), schema enforcement, and **time travel** to earlier versions.

**Median imputation plus a completeness column.** The original version filled missing numbers with `0`. With 62% of rows incomplete, that would make thousands of applicants look like they have zero income or a zero credit score, and skew every average downstream. The median is robust to outliers, and `missing_value_count` lets analysts and models filter or weight incomplete rows instead of being misled.

**Infrastructure as code, no manual steps.** Buckets are created by `minio-init`, and the NiFi flow is built by a Python script through the REST API rather than an XML template imported by hand. The stack is the same on every machine and in CI.

**MinIO built from source.** MinIO no longer publishes its official images to Docker Hub, so any `minio/minio` image reference is now broken. `minio/Dockerfile` builds pinned official MinIO releases from MinIO's own source code with Go, so the stack stays reproducible without trusting a third-party image.

**ListFile + FetchFile, with dead-letter handling.** Each file is ingested exactly once (ListFile keeps state), source files are never deleted, and failures are kept in `data/dead-letter/` instead of being dropped silently.

**One file per partition.** Spark writes one file per `shuffle.partitions` task by default. Repartitioning by `risk_rating` before the write avoids the **small-files problem**, which hurts query performance on object storage.

---

## ⚖️ Trade-offs

| Choice | Benefit | Cost / limitation |
|---|---|---|
| Full overwrite of the clean tables | Simple and always consistent with raw | Reprocesses everything. Use incremental `MERGE` at scale (see below). |
| Median imputation | Robust, keeps rows usable | Shrinks variance. Model-based imputation could be more accurate. |
| Schema inferred from CSV in NiFi | Zero configuration | Types can drift if a file looks different. Production would pin the schema or use a registry. |
| Partition by `risk_rating` | Fast filtered reads for risk analysis | Low cardinality. Real data would usually partition by date. |
| Single Spark worker, default resources | Runs on a laptop | Not tuned. Executor memory, cores and shuffle partitions should match the data volume. |
| Default MinIO credentials in compose | Zero-friction demo | Production needs secrets management, TLS and least-privilege IAM policies per service. |

---

## 📈 How it would scale

| Pressure | Change |
|---|---|
| **More data** | Add Spark workers or move the job to Kubernetes, EMR or Databricks. Tune `spark.sql.shuffle.partitions`, enable AQE, and partition the clean tables by date. |
| **Incremental loads** | Process only new `ingest_date` partitions and upsert with Delta `MERGE INTO` on a business key. Run `OPTIMIZE` and `VACUUM` regularly to compact files and remove old versions. |
| **Higher ingest rates** | Run a NiFi cluster (ListFile on the primary node, load-balanced FetchFile), or switch to streaming: NiFi → Kafka → **Spark Structured Streaming** or Flink → Delta. |
| **Orchestration** | Schedule and monitor `processor.py` with **Airflow** (or Dagster), with retries, SLAs and alerting. Trigger it from NiFi or MinIO bucket notifications. |
| **Data quality** | Add expectations (Great Expectations, Soda, or Delta constraints) between the raw and clean zones. Quarantine failing records instead of loading them. |
| **Serving** | Query the clean zone with **Trino** or DuckDB, register the tables in a catalog (Hive Metastore, Unity Catalog, Glue), and connect a BI tool. |
| **Cloud** | Replace MinIO with S3, GCS or ADLS. Only the endpoint and credentials change, because the code already uses the S3 API. |

---

## 🗂️ Project structure

```
nifi-spark-minio-etl/
├── docker-compose.yaml          # whole stack: minio, nifi, spark, init jobs
├── Dockerfile                   # Spark image + S3A and Delta Lake jars
├── minio/Dockerfile             # pinned MinIO + mc built from official source
├── scripts/
│   ├── create_buckets.sh        # raw-zone / clean-zone
│   └── deploy_flow.py           # NiFi flow as code (REST API, stdlib only)
├── spark-scripts/
│   └── processor.py             # raw zone → Delta tables in the clean zone
├── nifi-templates/
│   └── csv-to-raw-zone.flow.json  # exported flow definition for manual import
├── jars/                        # hadoop-aws, delta-core, delta-storage
├── data/
│   ├── input/                   # landing zone (read-only to NiFi)
│   └── dead-letter/             # failed files
└── docs/                        # screenshots
```

---

## 🔍 Troubleshooting

| Symptom | Fix |
|---|---|
| `spark-job` prints *"waiting for NiFi"* | Normal for the first minute. If it persists, check `docker compose logs flow-deployer` and the NiFi bulletin board. |
| Spark build fails while downloading the AWS SDK | Use a Maven mirror: `docker compose build --build-arg MAVEN_REPO=https://<your-mirror>/maven2`. |
| `File ... does not exist` with `--source csv` | Executors run on `spark-worker`, so any local path must be mounted there too (it is, for `data/input`). |
| Want to ingest a file again | ListFile remembers files it has seen. Rename or touch the file, or run `docker compose down -v`. |

---

<sub>Built by <a href="https://github.com/crypticwisdom">Wisdom Nwachukwu Ndubuisi</a> · Senior Data Engineer</sub>
