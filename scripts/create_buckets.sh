#!/bin/sh
# Creates the data-lake buckets in MinIO (idempotent).
set -e
until mc alias set lake http://minio:9000 "$MINIO_ROOT_USER" "$MINIO_ROOT_PASSWORD" >/dev/null 2>&1; do
  echo "waiting for MinIO..."; sleep 2
done
for bucket in raw-zone clean-zone; do
  mc mb --ignore-existing "lake/$bucket"
done
mc ls lake
