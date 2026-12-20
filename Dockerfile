FROM rust:bookworm AS native
WORKDIR /native
COPY native/ ./
ENV PYO3_BUILD_EXTENSION_MODULE=1
RUN cargo build --locked --release

FROM debian:bookworm-slim AS speech
RUN apt-get update && apt-get install -y --no-install-recommends cmake g++ make
ADD --checksum=sha256:7ab15dc88022d2425ad94dcffd8abbf1b6d7018089b4e48d6b40780738e0b445 https://codeload.github.com/ggml-org/whisper.cpp/tar.gz/refs/tags/v1.9.6 /tmp/whisper.tar.gz
WORKDIR /speech
RUN tar -xzf /tmp/whisper.tar.gz --strip-components=1 \
    && cmake -B build -DBUILD_SHARED_LIBS=OFF -DGGML_NATIVE=OFF -DWHISPER_BUILD_TESTS=OFF \
    && cmake --build build --target whisper-cli -j2
ADD --checksum=sha256:60ed5bc3dd14eea856493d334349b405782ddcaf0028d4b5df4088345fba2efe https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.bin /speech/base.bin

FROM python:3.13.5-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    FISHIE_EFFECT_FONT_ROOT=/opt/fishie/fonts/text

RUN apt-get update \
    && apt-get install --yes --no-install-recommends \
        ffmpeg \
        librubberband2 \
        libopus0 \
        fonts-noto-cjk \
        fonts-noto-core \
        fonts-noto-mono \
        librsvg2-bin \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 fishie

WORKDIR /app
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir --requirement requirements.txt
RUN python -m playwright install --with-deps chromium \
    && chmod -R a+rX /ms-playwright \
    && rm -rf /var/lib/apt/lists/*

COPY scripts/fetch_media_fonts.py /tmp/fetch_media_fonts.py
RUN python /tmp/fetch_media_fonts.py \
        --destination "${FISHIE_EFFECT_FONT_ROOT}" \
    && chmod -R a=rX /opt/fishie/fonts \
    && rm /tmp/fetch_media_fonts.py

RUN apt-get update \
    && apt-get install --yes --no-install-recommends tesseract-ocr libgomp1 \
        tesseract-ocr-jpn tesseract-ocr-jpn-vert tesseract-ocr-kor tesseract-ocr-chi-sim \
        tesseract-ocr-chi-tra tesseract-ocr-spa tesseract-ocr-fra tesseract-ocr-deu \
        tesseract-ocr-por tesseract-ocr-ita tesseract-ocr-rus tesseract-ocr-ara \
    && rm -rf /var/lib/apt/lists/*

COPY --from=speech /speech/build/bin/whisper-cli /usr/local/bin/whisper-cli
COPY --from=speech --chmod=644 /speech/base.bin /opt/fishie/whisper-base.bin

COPY --from=native /native/target/release/libfish_native.so /usr/local/lib/python3.13/site-packages/fish_native.abi3.so
RUN python -c "import fish_native"
COPY --chown=fishie:fishie . .
RUN mkdir -p src/files/downloads \
    && chown fishie:fishie src/files/downloads \
    && chmod -R a=rX /app

WORKDIR /app/src
USER fishie
RUN test -r /opt/fishie/whisper-base.bin && whisper-cli --version
EXPOSE 8001
CMD ["python", "launcher.py"]
