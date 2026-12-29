FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY harness_core/ harness_core/
COPY harness_sdk/ harness_sdk/
COPY harness_plugins/ harness_plugins/
COPY quant_harness/ quant_harness/
COPY harness_service/ harness_service/
USER 10001:10001
ENTRYPOINT ["python", "-m", "harness_service"]
