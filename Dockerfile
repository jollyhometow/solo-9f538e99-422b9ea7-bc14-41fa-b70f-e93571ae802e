python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    QC_DB_PATH=/data/qc.db \
    PORT=8080

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY qc ./qc
COPY templates ./templates
COPY static ./static

# Demo ledger lives on a volume so it survives container restarts.
RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 8080

CMD ["python", "-m", "qc"]
