# MinIO stopped publishing its official images to Docker Hub, so pinned
# MinIO releases are built from MinIO's own source code instead.
#   minio  RELEASE.2025-04-22T22-12-26Z
#   mc     RELEASE.2025-04-16T18-13-26Z
FROM golang:1.24-alpine AS build
ENV CGO_ENABLED=0
RUN go install github.com/minio/minio@v0.0.0-20250422221226-0d7408fc9969 \
 && go install github.com/minio/mc@v0.0.0-20250416181326-b00526b153a3

FROM alpine:3.20
COPY --from=build /go/bin/minio /go/bin/mc /usr/local/bin/
ENTRYPOINT ["minio"]
