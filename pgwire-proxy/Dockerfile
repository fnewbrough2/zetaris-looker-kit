FROM python:3.12-slim

WORKDIR /app
COPY zetaris_pgwire ./zetaris_pgwire

ENV PYTHONUNBUFFERED=1
ENV PGWIRE_HOST=0.0.0.0
ENV PGWIRE_PORT=5432

EXPOSE 5432

ENTRYPOINT ["python3", "-m", "zetaris_pgwire"]
