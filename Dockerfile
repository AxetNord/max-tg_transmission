FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    SSL_CERT_DIR=/etc/ssl/certs \
    REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl openssl \
    && rm -rf /var/lib/apt/lists/*

RUN set -eux; \
    curl -fsSL https://gu-st.ru/content/Other/doc/russian_trusted_root_ca.cer \
      -o /tmp/russian_trusted_root_ca.cer; \
    fingerprint="$(openssl x509 -in /tmp/russian_trusted_root_ca.cer -noout -fingerprint -sha256 | cut -d= -f2 | tr -d ':')"; \
    test "$fingerprint" = "D26D2D0231B7C39F92CC738512BA54103519E4405D68B5BD703E9788CA8ECF31"; \
    install -m 0644 /tmp/russian_trusted_root_ca.cer \
      /usr/local/share/ca-certificates/russian_trusted_root_ca.crt; \
    update-ca-certificates; \
    rm /tmp/russian_trusted_root_ca.cer

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py config.py main.py max_api.py store.py ./
COPY entrypoint.py ./
RUN useradd --system --uid 10001 --create-home app \
    && mkdir /data \
    && chown app:app /data

ENV DATABASE_PATH=/data/relay.sqlite3
VOLUME ["/data"]
EXPOSE 8000

ENTRYPOINT ["python", "entrypoint.py"]
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
