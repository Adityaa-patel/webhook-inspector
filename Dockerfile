FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    WI_DB=/data/webhooks.db

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py db.py seed.py run.py ./
COPY static ./static

VOLUME ["/data"]
EXPOSE 8787

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8787"]
