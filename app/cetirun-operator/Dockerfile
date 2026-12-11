# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

ARG VERSION=dev
ARG GIT_SHA=unknown

# Compile every shipped Go binary with the same fixed toolchain.
FROM --platform=$BUILDPLATFORM mcr.microsoft.com/oss/go/microsoft/golang:1.27.5-1@sha256:efdb73944b69281a7a3befca0b33fb461bea661b9258c5152e35fae37f2a8bb9 AS go-toolchain
ENV GOTOOLCHAIN=local
COPY .go-version /go-version
RUN test "$(go env GOVERSION)" = "go$(cat /go-version)"

# The upstream Helm binary can embed an older, vulnerable Go standard library.
# Download checksum-pinned source, retaining the shared CLI version lock.
FROM --platform=$BUILDPLATFORM mcr.microsoft.com/azurelinux/base/core:3.0@sha256:a333b3233076d8b47d63237760e7b36576c0fe47fbf670d5d3517d2fd6fe5030 AS helm-source
RUN tdnf install -y ca-certificates python3 && tdnf clean all
COPY scripts/ci/install_tools.py scripts/ci/prepare_helm_source.py scripts/ci/tools.json /tools/
RUN python3 /tools/prepare_helm_source.py --output-dir /out

FROM go-toolchain AS helm-build
ARG TARGETOS
ARG TARGETARCH
WORKDIR /src
COPY --from=helm-source /out/ /helm-source/
RUN tar -xzf /helm-source/helm.tar.gz --strip-components=1 -C /src && \
    go mod download
# Use upstream's build target to preserve its Kubernetes version linker flags.
RUN CGO_ENABLED=0 GOOS="${TARGETOS}" GOARCH="${TARGETARCH}" \
    make build BINDIR=/out GOFLAGS=-mod=readonly \
      VERSION="v$(cat /helm-source/version)" GIT_TAG="v$(cat /helm-source/version)" \
      GIT_COMMIT="$(cat /helm-source/git-commit)" GIT_DIRTY=clean VERSION_METADATA=

# Build stage
FROM go-toolchain AS builder
ARG VERSION
ARG GIT_SHA
ARG TARGETOS
ARG TARGETARCH

WORKDIR /workspace/app/cetirun-operator

# Copy go module files and download dependencies first (layer caching).
COPY app/cetirun-operator/go.mod app/cetirun-operator/go.sum ./
COPY app/internal/go.mod app/internal/go.sum ../internal/
RUN go mod download

# Copy operator source.
COPY app/cetirun-operator/ .
COPY app/internal/ ../internal/

# Build the manager binary, the Skill Marketplace worker that the chart
# runs in a separate Pod, and the telemetry program that the
# cetirun-observability chart runs.
RUN CGO_ENABLED=0 GOOS="${TARGETOS}" GOARCH="${TARGETARCH}" go build -a \
    -ldflags "-X github.com/Azure/CetiRun/app/cetirun-operator/internal/buildinfo.Version=${VERSION} -X github.com/Azure/CetiRun/app/cetirun-operator/internal/buildinfo.Commit=${GIT_SHA}" \
    -o /manager ./cmd/main.go
RUN CGO_ENABLED=0 GOOS="${TARGETOS}" GOARCH="${TARGETARCH}" go build \
    -ldflags "-X github.com/Azure/CetiRun/app/cetirun-operator/internal/buildinfo.Version=${VERSION} -X github.com/Azure/CetiRun/app/cetirun-operator/internal/buildinfo.Commit=${GIT_SHA}" \
    -o /skill-marketplace ./cmd/skill-marketplace
RUN CGO_ENABLED=0 GOOS="${TARGETOS}" GOARCH="${TARGETARCH}" go build \
    -ldflags "-X github.com/Azure/CetiRun/app/cetirun-operator/internal/buildinfo.Version=${VERSION} -X github.com/Azure/CetiRun/app/cetirun-operator/internal/buildinfo.Commit=${GIT_SHA}" \
    -o /telemetry ./cmd/telemetry

# ──────────────────────────────────────────────
# Runtime stage
FROM mcr.microsoft.com/azurelinux/distroless/base:3.0@sha256:11ecd8f7cd1cad0e4fbb565ab98768f1a2ce35cb2730c867217baac011ae8645
ARG VERSION
ARG GIT_SHA

LABEL org.opencontainers.image.source="https://github.com/Azure/CetiRun"
LABEL org.opencontainers.image.version="${VERSION}"
LABEL org.opencontainers.image.revision="${GIT_SHA}"
LABEL org.opencontainers.image.licenses="MIT"

WORKDIR /

# Copy the compiled binaries.
COPY --from=builder /manager /manager
COPY --from=builder /skill-marketplace /skill-marketplace
COPY --from=builder /telemetry /telemetry
COPY --from=helm-build --chmod=0755 /out/helm /usr/local/share/cetirun/cetiadmin/bin/helm
COPY --from=helm-build /src/LICENSE /licenses/helm.LICENSE

# Chart is now pulled from OCI registry at runtime.
# No bundled chart in the image.

USER 65532:65532

ENTRYPOINT ["/manager"]
