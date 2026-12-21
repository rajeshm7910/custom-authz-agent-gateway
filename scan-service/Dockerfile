FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY protos/ ./protos/
COPY compile_protos.py .
COPY src/ ./src/

RUN python3 compile_protos.py && \
    PYTHONPATH=/app/src:/app/src/generated python3 -c "import generated.scan_pb2, envoy.service.ext_proc.v3.external_processor_pb2"

ENV PYTHONPATH=/app/src:/app/src/generated \
    PYTHONUNBUFFERED=1 \
    PORT=8080 \
    MODEL_ARMOR_LOCATION=us-central1 \
    MODEL_ARMOR_TEMPLATE_ID=scan-service-template \
    ACTION_ON_REQUEST_MATCH=block \
    ACTION_ON_RESPONSE_MATCH=redact \
    FAIL_OPEN=false

EXPOSE 8080

RUN useradd -m -u 1000 appuser && chown -R appuser:appuser /app
USER appuser

ENTRYPOINT ["python3", "src/server.py"]
