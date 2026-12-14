FROM python:3.13-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && mkdir /data && chown 65534:65534 /data
COPY energyboard_collector.py .

USER 65534:65534
VOLUME /data
ENTRYPOINT ["python", "-u", "/app/energyboard_collector.py"]
