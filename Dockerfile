FROM python:3.13-slim-bookworm
RUN pip install --no-cache-dir "starlette>=1.0,<2" "uvicorn>=0.35,<1"
WORKDIR /app
COPY slidenotes/__init__.py slidenotes/relay.py slidenotes/job_settings.py slidenotes/r2_storage.py ./slidenotes/
USER 10001
EXPOSE 10000
CMD ["sh","-c","exec uvicorn slidenotes.relay:app --host 0.0.0.0 --port ${PORT:-10000} --no-access-log"]
