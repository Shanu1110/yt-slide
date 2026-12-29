FROM python:3.13-slim-bookworm
RUN pip install --no-cache-dir "starlette>=1.0,<2" "uvicorn>=0.35,<1"
WORKDIR /app
COPY relay.py job_settings.py r2_storage.py ./
USER 10001
EXPOSE 10000
CMD ["sh","-c","exec uvicorn relay:app --host 0.0.0.0 --port ${PORT:-10000} --no-access-log"]
