FROM public.ecr.aws/lambda/python:3.12

# Download MobileNet V2 ONNX model and ImageNet class labels at build time
RUN mkdir -p /opt/models && \
    curl -sL -o /opt/models/mobilenetv2-7.onnx \
      "https://github.com/onnx/models/raw/main/validated/vision/classification/mobilenet/model/mobilenetv2-7.onnx" && \
    curl -sL -o /opt/models/imagenet_classes.txt \
      "https://raw.githubusercontent.com/pytorch/hub/master/imagenet_classes.txt"

# Install Python dependencies
COPY app/requirements.txt ${LAMBDA_TASK_ROOT}/
RUN pip install --no-cache-dir -r ${LAMBDA_TASK_ROOT}/requirements.txt

# Verify OpenCV imports successfully
RUN python -c "import cv2; print('OpenCV', cv2.__version__)"

# Copy handler code
COPY app/handler.py ${LAMBDA_TASK_ROOT}/

# Set the handler
CMD ["handler.handler"]
