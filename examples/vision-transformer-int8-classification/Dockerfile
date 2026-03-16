# ---------- Stage 1: Export ViT-B/16, convert to OpenVINO IR, quantize INT8 ----------
FROM python:3.10.14-slim AS model-builder

RUN pip install --no-cache-dir \
      --extra-index-url https://download.pytorch.org/whl/cpu \
      openvino-dev[onnx]==2024.5.0 \
      nncf==2.13.0 \
      'torch<2.6' \
      'torchvision<0.21'

# Export torchvision ViT-B/16 to ONNX, convert to OpenVINO IR, quantize to INT8
RUN mkdir -p /opt/models && \
    python -c "import torch, torchvision, numpy as np; from openvino.tools import mo; from openvino import save_model; import nncf; m = torchvision.models.vit_b_16(weights=torchvision.models.ViT_B_16_Weights.IMAGENET1K_V1); m.eval(); torch.onnx.export(m, torch.randn(1,3,224,224), '/tmp/vit.onnx', input_names=['input'], output_names=['output'], dynamic_axes={'input':{0:'batch'},'output':{0:'batch'}}, opset_version=17); print('ONNX done'); ov = mo.convert_model('/tmp/vit.onnx'); print('IR done'); cal = nncf.Dataset([np.random.randn(1,3,224,224).astype(np.float32) for _ in range(200)], lambda x: {0: x}); q = nncf.quantize(ov, cal, preset=nncf.QuantizationPreset.PERFORMANCE); save_model(q, '/opt/models/vit-int8.xml'); print('INT8 done')" && \
    python -c "import urllib.request; urllib.request.urlretrieve('https://raw.githubusercontent.com/pytorch/hub/master/imagenet_classes.txt', '/opt/models/imagenet_classes.txt')" && \
    rm -f /tmp/vit.onnx

# ---------- Stage 2: Lambda runtime image ----------
FROM python:3.10.14-slim

ENV LAMBDA_TASK_ROOT=/var/task

# OpenVINO / oneDNN environment for INT8 AMX inference
ENV OMP_NUM_THREADS=4 \
    KMP_AFFINITY="granularity=fine,compact,1,0" \
    KMP_BLOCKTIME=1 \
    ONEDNN_MAX_CPU_ISA=AVX512_CORE_AMX \
    OPENVINO_INFERENCE_PRECISION_HINT=i8 \
    OPENVINO_MHA_FUSION=BHLS

RUN apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg \
      libgl1 \
      libglib2.0-0 && \
    rm -rf /var/lib/apt/lists/*

# Install runtime dependencies + Lambda runtime interface client.
COPY app/requirements.txt ${LAMBDA_TASK_ROOT}/
RUN pip install --no-cache-dir \
      -r ${LAMBDA_TASK_ROOT}/requirements.txt && \
    pip install --no-cache-dir awslambdaric

# Copy model artifacts and handler.
COPY --from=model-builder /opt/models /opt/models
COPY app/handler.py ${LAMBDA_TASK_ROOT}/

# Verify OpenVINO runtime at build time.
RUN python -c "from openvino import Core; print('OpenVINO', Core().get_versions('CPU'))"

WORKDIR ${LAMBDA_TASK_ROOT}
ENTRYPOINT ["/usr/local/bin/python", "-m", "awslambdaric"]
CMD ["handler.handler"]
