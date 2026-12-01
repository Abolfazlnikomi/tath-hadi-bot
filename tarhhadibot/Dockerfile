FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN apt-get update && apt-get install -y --no-install-recommends age postgresql-client \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir -r requirements.txt && useradd --create-home bot \
    && install -d -m 0700 -o bot -g bot /home/bot/.schoolbot
COPY schoolbot ./schoolbot
COPY tarhhadibot.py .
USER bot
CMD ["python", "tarhhadibot.py"]
