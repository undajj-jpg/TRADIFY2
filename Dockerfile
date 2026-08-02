FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY config.yaml .
COPY tradify/ tradify/

RUN useradd --create-home bot \
    && mkdir -p /app/data /app/logs \
    && chown -R bot:bot /app
USER bot

# Paper mode by default — live requires --live AND TRADIFY_LIVE_CONFIRM=YES,
# same as outside Docker. There is no way to make live the image default.
CMD ["python", "-m", "tradify.run"]
