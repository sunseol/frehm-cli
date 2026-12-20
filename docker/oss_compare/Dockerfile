# Isolated comparison-only Docker image for Phase 1 & Phase 7 open-source engine benchmarking.
# Contains FFmpeg, MLT (melt), GStreamer + GES (ges-launch-1.0 / gst-launch-1.0), and Python 3.12
# so all 4 engines (FFmpeg, Frehm, MLT, GStreamer) run on identical OS/CPU/codec binaries
# without modifying the host system or adding product dependencies.

FROM python:3.12-slim

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends \
    gcc \
    libc6-dev \
    ffmpeg \
    melt \
    libmlt7 \
    gstreamer1.0-tools \
    gstreamer1.0-plugins-base \
    gstreamer1.0-plugins-good \
    gstreamer1.0-plugins-bad \
    gstreamer1.0-plugins-ugly \
    gstreamer1.0-libav \
    ges1.0-tools \
    python3-gi \
    gir1.2-gst-plugins-base-1.0 \
    gir1.2-ges-1.0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /work
