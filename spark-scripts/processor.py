"""
Raw zone -> clean zone.

Reads the Parquet files NiFi landed in s3a://raw-zone, cleans them and writes
two Delta Lake tables to s3a://clean-zone:

  loans                      cleaned, typed, deduplicated records (partitioned by risk_rating)
  risk_summary_by_purpose    aggregate ready for BI / dashboards

Usage (inside the stack):
  spark-submit processor.py                 # read NiFi's Parquet from the raw zone (default)
  spark-submit processor.py --source csv    # bypass NiFi and read the CSV directly
"""
import argparse
import os
import re
import time

from pyspark.sql import DataFrame, SparkSession
from pyspark.sql import functions as F
from pyspark.sql.utils import AnalysisException

MINIO_ENDPOINT = os.getenv("MINIO_ENDPOINT", "http://minio:9000")
MINIO_ACCESS_KEY = os.getenv("MINIO_ACCESS_KEY", "minioadmin")
MINIO_SECRET_KEY = os.getenv("MINIO_SECRET_KEY", "minioadmin")

RAW_PATH = "s3a://raw-zone/financial_risk/"
CSV_PATH = "/data/input/financial_risk_assessment.csv"
CLEAN_LOANS = "s3a://clean-zone/loans"
CLEAN_SUMMARY = "s3a://clean-zone/risk_summary_by_purpose"

NUMERIC_COLS = [
    "age", "income", "credit_score", "loan_amount", "years_at_current_job",
    "debt_to_income_ratio", "assets_value", "number_of_dependents",
    "previous_defaults", "marital_status_change",
]
CATEGORICAL_COLS = [
    "gender", "education_level", "marital_status", "loan_purpose",
    "employment_status", "payment_history", "city", "state", "country", "risk_rating",
]
RISK_SCORE = {"low": 1, "medium": 2, "high": 3}


def spark_session() -> SparkSession:
    return (
        SparkSession.builder.appName("financial-risk-clean-zone")
        .config("spark.sql.extensions", "io.delta.sql.DeltaSparkSessionExtension")
        .config("spark.sql.catalog.spark_catalog", "org.apache.spark.sql.delta.catalog.DeltaCatalog")
        .config("spark.hadoop.fs.s3a.endpoint", MINIO_ENDPOINT)
        .config("spark.hadoop.fs.s3a.access.key", MINIO_ACCESS_KEY)
        .config("spark.hadoop.fs.s3a.secret.key", MINIO_SECRET_KEY)
        .config("spark.hadoop.fs.s3a.path.style.access", "true")
        .config("spark.hadoop.fs.s3a.connection.ssl.enabled", "false")
        .config("spark.sql.shuffle.partitions", "8")
        .getOrCreate()
    )


def snake_case(name: str) -> str:
    """'Debt-to-Income Ratio' / 'Debt_to_Income_Ratio' -> 'debt_to_income_ratio'."""
    return re.sub(r"[^0-9a-z]+", "_", name.strip().lower()).strip("_")


def read_raw(spark: SparkSession, source: str, wait_s: int = 600) -> DataFrame:
    if source == "csv":
        return spark.read.csv(CSV_PATH, header=True, inferSchema=True)
    # NiFi lands files asynchronously: wait until the raw zone has data.
    deadline = time.time() + wait_s
    while True:
        try:
            return spark.read.parquet(RAW_PATH)
        except AnalysisException:
            if time.time() > deadline:
                raise
            print(f"No data in {RAW_PATH} yet, waiting for NiFi...", flush=True)
            time.sleep(10)


def clean(df: DataFrame) -> DataFrame:
    # 1. Consistent column names, whatever the source (CSV header or NiFi/Avro names).
    df = df.toDF(*[snake_case(c) for c in df.columns])

    # 2. Types and text normalisation.
    for c in NUMERIC_COLS:
        df = df.withColumn(c, F.col(c).cast("double"))
    for c in CATEGORICAL_COLS:
        df = df.withColumn(c, F.lower(F.regexp_replace(F.trim(F.col(c)), r"\s+", "_")))

    # 3. Exact duplicates (e.g. the same file landed twice).
    df = df.dropDuplicates([c for c in df.columns if c != "ingest_date"])

    # 4. Record how incomplete each row was *before* imputing.
    df = df.withColumn(
        "missing_value_count",
        sum(F.col(c).isNull().cast("int") for c in NUMERIC_COLS),
    )

    # 5. Impute numeric gaps with the column median (robust to outliers;
    #    filling with 0 would make a missing income look like zero income).
    medians = df.approxQuantile(NUMERIC_COLS, [0.5], 0.001)
    df = df.fillna({c: m[0] for c, m in zip(NUMERIC_COLS, medians) if m})
    df = df.fillna({c: "unknown" for c in CATEGORICAL_COLS})

    # 6. Derived columns.
    score = F.create_map(*[F.lit(x) for kv in RISK_SCORE.items() for x in kv])
    return (
        df.withColumn("risk_rating_score", F.coalesce(score[F.col("risk_rating")], F.lit(0)))
        .withColumn("loan_to_income", F.round(F.col("loan_amount") / F.col("income"), 4))
        .withColumn("processed_at", F.current_timestamp())
    )


def summarise(loans: DataFrame) -> DataFrame:
    return (
        loans.groupBy("loan_purpose", "risk_rating")
        .agg(
            F.count("*").alias("applications"),
            F.round(F.avg("loan_amount"), 2).alias("avg_loan_amount"),
            F.round(F.avg("credit_score"), 1).alias("avg_credit_score"),
            F.round(F.avg("loan_to_income"), 4).alias("avg_loan_to_income"),
        )
        .orderBy("loan_purpose", "risk_rating")
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", choices=["raw", "csv"], default="raw")
    args = parser.parse_args()

    spark = spark_session()
    spark.sparkContext.setLogLevel("WARN")

    raw = read_raw(spark, args.source)
    print(f"Read {raw.count():,} raw rows from {args.source}")

    loans = clean(raw).cache()
    # One file per partition: avoids the small-files problem on object storage.
    (loans.repartition("risk_rating").write.format("delta").mode("overwrite")
        .option("overwriteSchema", "true").partitionBy("risk_rating").save(CLEAN_LOANS))
    print(f"Wrote {loans.count():,} rows to {CLEAN_LOANS} (Delta, partitioned by risk_rating)")

    summary = summarise(loans)
    summary.coalesce(1).write.format("delta").mode("overwrite").option("overwriteSchema", "true").save(CLEAN_SUMMARY)
    print(f"Wrote {summary.count()} rows to {CLEAN_SUMMARY} (Delta)")

    # Read back from the lake to prove the tables are queryable.
    spark.read.format("delta").load(CLEAN_LOANS).select(
        "age", "income", "credit_score", "loan_purpose", "risk_rating",
        "risk_rating_score", "loan_to_income", "missing_value_count",
    ).show(5, truncate=False)
    spark.read.format("delta").load(CLEAN_SUMMARY).show(20, truncate=False)

    spark.stop()


if __name__ == "__main__":
    main()
