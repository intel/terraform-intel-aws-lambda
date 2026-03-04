FROM public.ecr.aws/lambda/python:3.12

# Install system dependencies for Pillow (libjpeg, zlib, etc.)
RUN dnf install -y \
    libjpeg-turbo-devel \
    zlib-devel \
    freetype-devel \
    dejavu-sans-fonts \
    && dnf clean all

# Install Python dependencies
COPY app/requirements.txt ${LAMBDA_TASK_ROOT}/
RUN pip install --no-cache-dir -r ${LAMBDA_TASK_ROOT}/requirements.txt

# Copy handler code
COPY app/handler.py ${LAMBDA_TASK_ROOT}/

# Set the handler
CMD ["handler.handler"]
