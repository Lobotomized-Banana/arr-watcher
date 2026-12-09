FROM python:3.12-slim
COPY watcher.py /app/watcher.py
# runs as 568:568 via compose `user:` (TrueNAS apps user); nothing to install (stdlib only)
CMD ["python3", "/app/watcher.py"]
