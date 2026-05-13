# ---------- Stage 1: Download & convert model with Python 3.10 ----------
# OMZ tools / openvino-telemetry 2025.x require Python >=3.9 (cancel_futures)
FROM python:3.10-slim AS model-builder

RUN pip install --no-cache-dir 'openvino-dev[onnx]>=2024.6.0' 'torch<2.6' 'torchvision<0.21' --extra-index-url https://download.pytorch.org/whl/cpu && \
    omz_downloader --name resnet-50-pytorch -o /tmp/omz && \
    omz_converter --name resnet-50-pytorch -d /tmp/omz -o /tmp/omz_ir && \
    mkdir -p /opt/models && \
    if [ -f /tmp/omz_ir/public/resnet-50-pytorch/FP16/resnet-50-pytorch.xml ]; then \
      cp /tmp/omz_ir/public/resnet-50-pytorch/FP16/resnet-50-pytorch.xml /opt/models/resnet50-int8.xml && \
      cp /tmp/omz_ir/public/resnet-50-pytorch/FP16/resnet-50-pytorch.bin /opt/models/resnet50-int8.bin; \
    else \
      cp /tmp/omz_ir/public/resnet-50-pytorch/FP32/resnet-50-pytorch.xml /opt/models/resnet50-int8.xml && \
      cp /tmp/omz_ir/public/resnet-50-pytorch/FP32/resnet-50-pytorch.bin /opt/models/resnet50-int8.bin; \
    fi && \
    python -c "import urllib.request; urllib.request.urlretrieve('https://raw.githubusercontent.com/pytorch/hub/master/imagenet_classes.txt', '/opt/models/imagenet_classes.txt')" && \
    rm -rf /tmp/omz /tmp/omz_ir

# ---------- Stage 2: Lambda runtime image (Python 3.12) ----------
FROM public.ecr.aws/lambda/python:3.12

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
