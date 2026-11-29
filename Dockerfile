FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PORT=8000
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
RUN useradd --create-home --uid 10001 commerce && mkdir -p /data/uploads && chown -R commerce:commerce /data /app
COPY --chown=commerce:commerce . .
ENV DATABASE_PATH=/data/seucomercio.sqlite3 UPLOAD_DIR=/data/uploads
EXPOSE 8000
# O disco do Render é montado em /data como root: a partida acerta o dono e depois o processo inteiro
# vira commerce antes do gunicorn (no Render o root não pode sinalizar processos de outro usuário,
# então mestre e trabalhadores precisam ser o mesmo usuário). HOME do commerce para o libpq.
CMD ["sh", "-c", "mkdir -p /data/uploads && chown -R commerce:commerce /data; export HOME=/home/commerce; exec python -c \"import os, sys; os.setgroups([]); os.setgid(10001); os.setuid(10001); os.execvp(sys.argv[1], sys.argv[1:])\" gunicorn --config gunicorn.conf.py 'app:create_app()' --bind 0.0.0.0:${PORT:-8000} --workers 1 --threads 4 --timeout 60 --access-logfile -"]
