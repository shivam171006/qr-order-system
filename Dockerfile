FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DB_PATH=/data/orders.db \
    HTTPS_ONLY=true \
    TRUST_PROXY_HEADERS=true

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py backup_db.py menu.html login.html kitchen.html owner.html bill.html upi-qr.jpg* ./
RUN mkdir -p /data

EXPOSE 8000

CMD ["sh", "-c", "exec uvicorn main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips='*'"]
