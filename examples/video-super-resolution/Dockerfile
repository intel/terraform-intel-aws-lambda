# syntax=docker/dockerfile:1
################################################################################
# Multi-stage Docker build for Intel RAISR Video Super Resolution on AWS Lambda
#
# Stage 1 (build): Compiles the Intel Video Super Resolution Library and
#   FFmpeg with the RAISR plugin from source using Intel oneAPI IPP.
#   Reference: https://github.com/OpenVisualCloud/Video-Super-Resolution-Library
#
# Stage 2 (runtime): Minimal AWS Lambda Python runtime with the compiled
#   FFmpeg binary, shared libraries, and RAISR filter files.
################################################################################

# ---------- Stage 1: Build RAISR + FFmpeg ----------
ARG IMAGE_CACHE_REGISTRY=docker.io
ARG IMAGE_NAME=intel/oneapi-basekit:2023.2.1-devel-ubuntu22.04
FROM ${IMAGE_CACHE_REGISTRY}/${IMAGE_NAME} AS build

ARG PREFIX=/opt/build
ARG DL_PREFIX=/opt
ARG LD_LIBRARY_PATH="/opt/build/lib:/opt/build/lib64:${LD_LIBRARY_PATH}"

ENV DEBIAN_FRONTEND="noninteractive"
ENV TZ="UTC"
ARG FFMPEG_COMMIT_ID="n7.1"

SHELL ["/bin/bash", "-ex", "-o", "pipefail", "-c"]

# Install build dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
      git \
      cmake \
      nasm \
      zlib1g-dev \
      pkg-config \
      libx264-dev \
      libx265-dev \
      libnuma-dev \
      ca-certificates \
      patchelf \
      curl && \
    rm -rf /var/lib/apt/lists/*

# Clone and build the Intel Video Super Resolution Library (RAISR)
WORKDIR ${DL_PREFIX}
RUN git clone --depth 1 https://github.com/OpenVisualCloud/Video-Super-Resolution-Library.git

# ---------- AVX-512 variant (for Intel Managed Instances on c7i) ----------
# Build RAISR targeting Sapphire Rapids (AVX-512/FP16).  We cannot use
# -march=native because the Docker build host may lack AVX-512.  The
# ENABLE_AVX512* flags override CMake's check_cxx_source_runs tests that
# would otherwise fail on non-AVX-512 build machines.
WORKDIR ${DL_PREFIX}/Video-Super-Resolution-Library
RUN sed -i 's/-march=native/-march=sapphirerapids/g' CMakeLists.txt && \
    CMAKE_EXTRA_FLAGS="-DENABLE_AVX512=ON -DENABLE_AVX512FP16=ON" ./build.sh

# Download and patch FFmpeg with RAISR plugin
WORKDIR ${DL_PREFIX}/ffmpeg
RUN curl -sSfL "https://github.com/ffmpeg/ffmpeg/archive/${FFMPEG_COMMIT_ID}.tar.gz" | \
      tar -zx --strip-components=1 -C "${DL_PREFIX}/ffmpeg"

RUN git -C "${DL_PREFIX}/ffmpeg" init && \
    git -C "${DL_PREFIX}/ffmpeg" add -A && \
    git -C "${DL_PREFIX}/ffmpeg" -c user.email="build@build" -c user.name="build" commit -m "init" && \
    git -C "${DL_PREFIX}/ffmpeg" apply \
      "${DL_PREFIX}/Video-Super-Resolution-Library/ffmpeg/"*.patch && \
    cp "${DL_PREFIX}/Video-Super-Resolution-Library/ffmpeg/vf_raisr"*.c \
      "${DL_PREFIX}/ffmpeg/libavfilter"

# Configure and build FFmpeg with the AVX-512 RAISR library
WORKDIR ${DL_PREFIX}/ffmpeg
RUN ./configure \
      --enable-libipp \
      --extra-cflags=-fopenmp \
      --extra-ldflags=-fopenmp \
      --enable-gpl \
      --enable-libx264 \
      --enable-libx265 \
      --extra-libs='-lraisr -lstdc++ -lippcore -lippvm -lipps -lippi -lm -lintlc -lsvml' \
      --enable-cross-compile \
      --prefix="${PREFIX}" && \
    make clean && make -j"$(nproc)" && \
    make install && \
    # Save the AVX-512 variant
    cp "${PREFIX}/bin/ffmpeg" "${PREFIX}/bin/ffmpeg-avx512" && \
    cp "${PREFIX}/bin/ffprobe" "${PREFIX}/bin/ffprobe-avx512"

# ---------- AVX2 variant (portable, for Standard Serverless Lambda) ----------
# Rebuild RAISR with -march=x86-64-v3 (AVX2+FMA) so it runs on any x86-64 CPU.
WORKDIR ${DL_PREFIX}/Video-Super-Resolution-Library
RUN sed -i 's/-march=sapphirerapids/-march=x86-64-v3/g' CMakeLists.txt && \
    ./build.sh

# Rebuild FFmpeg linking the portable RAISR library
WORKDIR ${DL_PREFIX}/ffmpeg
RUN make clean && make -j"$(nproc)" && \
    make install

# Collect ALL shared libraries (including glibc 2.35) into a self-contained
# directory.  We use patchelf to give ffmpeg/ffprobe their own dynamic linker
# and rpath so they are completely isolated from the host OS (AL2023 glibc 2.34).
ENV LIBIPP="/opt/intel/oneapi/ipp/latest/lib/intel64"
RUN mkdir -p /opt/ffmpeg-libs
WORKDIR /opt/ffmpeg-libs
RUN ldd "${PREFIX}/bin/ffmpeg" | grep '=>' | awk '{print $3}' | \
    grep -v '^$' | sort -u | xargs -I{} cp -L {} . && \
    # Copy the dynamic linker itself (follow symlinks)
    cp -L /lib64/ld-linux-x86-64.so.2 . && \
    # IPP Signal Processing dispatcher + CPU-specific libs
    cp "${LIBIPP}"/libippsk0.so.* . 2>/dev/null || true && \
    cp "${LIBIPP}"/libippsn0.so.* . 2>/dev/null || true && \
    cp "${LIBIPP}"/libippsl9.so.* . 2>/dev/null || true && \
    cp "${LIBIPP}"/libippse9.so.* . 2>/dev/null || true && \
    cp "${LIBIPP}"/libippsy8.so.* . 2>/dev/null || true && \
    cp "${LIBIPP}"/libippsn8.so.* . 2>/dev/null || true && \
    cp "${LIBIPP}"/libippsm7.so.* . 2>/dev/null || true && \
    # IPP Image Processing dispatcher + CPU-specific libs (required by RAISR)
    cp "${LIBIPP}"/libippik0.so.* . 2>/dev/null || true && \
    cp "${LIBIPP}"/libippin0.so.* . 2>/dev/null || true && \
    cp "${LIBIPP}"/libippil9.so.* . 2>/dev/null || true && \
    cp "${LIBIPP}"/libippie9.so.* . 2>/dev/null || true && \
    cp "${LIBIPP}"/libippiy8.so.* . 2>/dev/null || true && \
    cp "${LIBIPP}"/libippin8.so.* . 2>/dev/null || true && \
    cp "${LIBIPP}"/libippim7.so.* . 2>/dev/null || true && \
    # IPP Core + VM dispatcher + CPU-specific libs
    cp "${LIBIPP}"/libippcore*.so.* . 2>/dev/null || true && \
    cp "${LIBIPP}"/libippvm*.so.* . 2>/dev/null || true && \
    echo "=== Libraries collected ===" && ls -1 . && \
    # Patch all ffmpeg/ffprobe variants to use their own dynamic linker + rpath
    for bin in "${PREFIX}/bin/ffmpeg" "${PREFIX}/bin/ffprobe" \
               "${PREFIX}/bin/ffmpeg-avx512" "${PREFIX}/bin/ffprobe-avx512"; do \
      patchelf --set-interpreter /opt/ffmpeg-libs/ld-linux-x86-64.so.2 \
               --force-rpath --set-rpath /opt/ffmpeg-libs \
               "${bin}"; \
    done && \
    # Verify both variants work
    "${PREFIX}/bin/ffmpeg" -buildconf && \
    "${PREFIX}/bin/ffmpeg-avx512" -buildconf && \
    rm -rf "${PREFIX:?}/include/" "${PREFIX:?}/share/" "${PREFIX:?}/lib/"

# Copy transitive runtime deps not captured by ldd (loaded via dlopen).
# Must be a separate step to avoid Docker layer caching issues.
RUN cp -L /usr/lib/x86_64-linux-gnu/libnuma.so.1 /opt/ffmpeg-libs/ && \
    ls -la /opt/ffmpeg-libs/libnuma* && \
    echo "libnuma.so.1 copied successfully"

# Copy RAISR filter files
RUN mkdir -p /opt/raisrfolder && \
    cp -r "${DL_PREFIX}/Video-Super-Resolution-Library/filters"* /opt/raisrfolder/

# ---------- Stage 2: Lambda runtime ----------
FROM public.ecr.aws/lambda/python:3.12

# Install Python runtime dependencies FIRST — before copying IPP/FFmpeg libs
# that would corrupt the linker's view of the world for pip/Python.
COPY app/requirements.txt ${LAMBDA_TASK_ROOT}/
RUN pip install --no-cache-dir -r ${LAMBDA_TASK_ROOT}/requirements.txt

# Copy FFmpeg binaries and shared libraries from build stage
# AVX2 binaries (portable — used by Standard Serverless Lambda):
COPY --from=build /opt/build/bin/ffmpeg /usr/local/bin/ffmpeg
COPY --from=build /opt/build/bin/ffprobe /usr/local/bin/ffprobe
# AVX-512 binaries (used by Intel Managed Instances on c7i):
COPY --from=build /opt/build/bin/ffmpeg-avx512 /usr/local/bin/ffmpeg-avx512
COPY --from=build /opt/build/bin/ffprobe-avx512 /usr/local/bin/ffprobe-avx512
COPY --from=build /opt/ffmpeg-libs/ /opt/ffmpeg-libs/

# Copy RAISR filter files
COPY --from=build /opt/raisrfolder/ /opt/raisrfolder/

# Verify FFmpeg + RAISR plugin is available in both variants
RUN LD_LIBRARY_PATH=/opt/ffmpeg-libs ffmpeg -filters 2>&1 | grep -q raisr && \
    echo "RAISR filter available (AVX2)" && \
    LD_LIBRARY_PATH=/opt/ffmpeg-libs ffmpeg-avx512 -filters 2>&1 | grep -q raisr && \
    echo "RAISR filter available (AVX-512)" || \
    (echo "WARNING: RAISR filter not found" && exit 1)

# Copy handler code
COPY app/handler.py ${LAMBDA_TASK_ROOT}/

# Set the Lambda handler
CMD ["handler.handler"]
