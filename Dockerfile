FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY app.py bridge_core.py /app/
RUN useradd --uid 10001 --create-home bridge && mkdir -p /app/data && chown bridge:bridge /app/data
USER bridge
EXPOSE 8787
CMD ["python", "/app/app.py"]
