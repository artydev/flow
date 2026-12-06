FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    CSFLOW_NO_AGENT=1 CSFLOW_NO_BROWSER=1

# Le code vit dans /opt/flowportal ; /app est le volume de données (workflows, output, runs.jsonl...)
WORKDIR /opt/flowportal
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh \
 && useradd -m -u 1000 app \
 && mkdir -p /app && chown app:app /app

USER app
WORKDIR /app
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4)" || exit 1

ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["python", "api.py", "--host", "0.0.0.0", "--port", "8000"]
