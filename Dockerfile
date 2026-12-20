# Local-build-only Dockerfile for users who already have Docker installed.
# Build locally from a verified Frehm source snapshot; do NOT push or redistribute
# built images without checking Frehm and FFmpeg redistribution terms.

FROM rust:1.92.0-slim-trixie AS build
RUN apt-get update -qq \
    && apt-get install -yqq --no-install-recommends \
        gcc \
        libc6-dev \
        pkg-config \
        libavformat-dev \
        libavcodec-dev \
        libavutil-dev \
        libswscale-dev \
        libswresample-dev \
    >/dev/null \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /build/rust
ENV CARGO_TARGET_DIR=/build/target
COPY LICENSE /build/LICENSE
COPY rust/ ./
RUN cargo build --release --locked --offline --workspace -j 1

FROM debian:trixie-slim
RUN apt-get update -qq \
    && apt-get install -yqq --no-install-recommends \
        ffmpeg \
    >/dev/null \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /build/target/release/frehm /usr/local/bin/frehm
COPY LICENSE THIRD_PARTY_NOTICES.md /usr/local/share/frehm/
COPY scripts/source_preview.sh /usr/local/share/frehm/source_preview.sh
COPY examples/edit_my_video.sh /usr/local/share/frehm/edit_my_video.sh
RUN chmod 755 /usr/local/bin/frehm /usr/local/share/frehm/source_preview.sh /usr/local/share/frehm/edit_my_video.sh
WORKDIR /work
ENV HOME=/tmp
USER 65534:65534
ENTRYPOINT ["/usr/local/bin/frehm"]
CMD ["--help"]
