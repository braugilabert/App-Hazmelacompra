FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

# Usuario sin privilegios. /data (base de datos) y /backups pertenecen a él: los volúmenes
# con nombre heredan ese propietario la primera vez que se crean.
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin app \
 && mkdir -p /data /backups && chown app:app /data /backups

COPY main.py backup.py ./
COPY static ./static

ENV HAZMELACOMPRA_DB=/data/hazmelacompra.db
USER app
EXPOSE 8000

# Un solo worker: la base de datos es SQLite. Para varios workers o servidores, migra a PostgreSQL.
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--no-server-header"]
