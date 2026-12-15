FROM python:3.12-slim
WORKDIR /app
COPY requirements.lock ./
RUN pip install --no-cache-dir -r requirements.lock && useradd --uid 10001 --create-home paper && mkdir /data && chown paper /data
COPY --chown=paper:paper paper ./paper
COPY --chown=paper:paper web ./web
COPY --chown=paper:paper config ./config
COPY --chown=paper:paper assets/theme.js ./assets/theme.js
USER paper
ENV PYTHONUNBUFFERED=1
EXPOSE 8000
CMD ["python", "-m", "paper.cli", "serve", "--host", "0.0.0.0"]
