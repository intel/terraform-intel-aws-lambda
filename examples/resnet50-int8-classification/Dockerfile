# ---------- Stage 1: Download & convert model with Python 3.10 ----------
# OMZ tools / openvino-telemetry 2025.x require Python >=3.9 (cancel_futures)
FROM python:3.10-slim AS model-builder

ARG HTTP_PROXY
ARG HTTPS_PROXY
ARG NO_PROXY
ARG http_proxy
ARG https_proxy
ARG no_proxy
ENV HTTP_PROXY=${HTTP_PROXY} \
    HTTPS_PROXY=${HTTPS_PROXY} \
    NO_PROXY=${NO_PROXY} \
    http_proxy=${http_proxy} \
    https_proxy=${https_proxy} \
    no_proxy=${no_proxy}

RUN pip install --no-cache-dir 'openvino-dev[onnx]==2024.6.0' 'torch<2.6' 'torchvision<0.21' 'nncf==2.14.0' --extra-index-url https://download.pytorch.org/whl/cpu && \
    omz_downloader --name resnet-50-pytorch -o /tmp/omz && \
    omz_converter --name resnet-50-pytorch -d /tmp/omz -o /tmp/omz_ir && \
    mkdir -p /opt/models && \
    python3 -c "import os, nncf, numpy as np; from openvino import Core, save_model; core=Core(); fp32='/tmp/omz_ir/public/resnet-50-pytorch/FP32/resnet-50-pytorch.xml'; fp16='/tmp/omz_ir/public/resnet-50-pytorch/FP16/resnet-50-pytorch.xml'; src=fp32 if os.path.exists(fp32) else fp16; print('Quantizing', src, 'to INT8 with NNCF PTQ (300 calibration samples)...'); m=core.read_model(src); np.random.seed(42); cal=[np.random.uniform(0, 255, (1, 3, 224, 224)).astype(np.float32) for _ in range(300)]; ds=nncf.Dataset(cal, lambda x: {0: x}); q=nncf.quantize(m, ds, preset=nncf.QuantizationPreset.PERFORMANCE); save_model(q, '/opt/models/resnet50-int8.xml'); print('INT8 model saved to /opt/models/')" && \
    python3 -c "import urllib.request; urllib.request.urlretrieve('https://raw.githubusercontent.com/pytorch/hub/master/imagenet_classes.txt', '/opt/models/imagenet_classes.txt')" && \
    rm -rf /tmp/omz /tmp/omz_ir

# ---------- Stage 2: Lambda runtime image (Python 3.12) ----------
FROM public.ecr.aws/lambda/python:3.12

# NOTE: proxy ARGs are intentionally NOT promoted to ENV here.
# Baking the corporate proxy into the runtime image breaks S3 access inside
# the Lambda VPC (traffic must go through the S3 Gateway VPC Endpoint, not
# the proxy).  The build-stage (above) already used the proxy to download
# model artifacts; the runtime stage does not need it.

# OpenVINO / oneDNN environment for INT8 AMX inference
ENV OMP_NUM_THREADS=4 \
    KMP_AFFINITY="granularity=fine,compact,1,0" \
    KMP_BLOCKTIME=1 \
    ONEDNN_MAX_CPU_ISA=AVX512_CORE_AMX \
    OPENVINO_MHA_FUSION=BHLS

# Copy pre-built model from builder stage
COPY --from=model-builder /opt/models /opt/models

# Install Python dependencies (runtime only)
COPY app/requirements.txt ${LAMBDA_TASK_ROOT}/
RUN pip install --no-cache-dir -r ${LAMBDA_TASK_ROOT}/requirements.txt

# Verify OpenVINO imports
RUN python -c "from openvino import Core; print('OpenVINO', Core().get_versions('CPU'))"

# Copy handler code
COPY app/handler.py ${LAMBDA_TASK_ROOT}/

# Set the handler
CMD ["handler.handler"]
