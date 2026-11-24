FROM python:3.12.16-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PAPER_STATE_DIR=/app/var
WORKDIR /app
COPY requirements.txt .
RUN python -m pip install --no-cache-dir -r requirements.txt
RUN groupadd --gid 10001 paper && useradd --system --uid 10001 --gid 10001 --no-create-home paper && mkdir -p /app/var && chown paper:paper /app/var
COPY backend backend
COPY frontend frontend
COPY configs configs
COPY artifacts artifacts
USER 10001:10001
EXPOSE 8765
CMD ["python","-m","backend.app","serve","--host","0.0.0.0","--port","8765"]
