# Taller mecánico · imagen de la aplicación (v2)
# Un único contenedor con la interfaz web (Streamlit) y la lógica; se conecta a PostgreSQL.
FROM python:3.12-slim

ARG APP_VERSION=2.0.0

# Etiquetas: permiten identificar la imagen con «docker inspect» (apartados 4 y 5)
LABEL org.opencontainers.image.title="taller-app" \
      org.opencontainers.image.description="Taller mecánico: órdenes de reparación con perfiles e historial" \
      org.opencontainers.image.version="${APP_VERSION}"

ENV APP_VERSION=${APP_VERSION} \
    TZ=Europe/Madrid \
    HOME=/tmp \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    STREAMLIT_SERVER_HEADLESS=true \
    STREAMLIT_SERVER_FILE_WATCHER_TYPE=none \
    STREAMLIT_BROWSER_GATHER_USAGE_STATS=false \
    STREAMLIT_CLIENT_TOOLBAR_MODE=minimal

WORKDIR /app

# Dependencias primero: si solo cambia el código, Docker reutiliza esta capa
COPY requirements.txt .
RUN pip install -r requirements.txt

# Código y migraciones SQL. El .env y los certificados NO entran en la imagen.
COPY app.py db.py inicializar.py comprobar.py ./
COPY sql/ ./sql/

# Usuario sin privilegios; los ficheros de /app son de root y solo se pueden leer
RUN useradd --uid 10001 --no-create-home --home-dir /tmp --shell /usr/sbin/nologin taller \
    && mkdir -p /app/certs
USER taller

EXPOSE 8501

# Salud del proceso web (la de la base la muestra la app y «comprobar.py --salud»)
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8501/_stcore/health', timeout=4).status == 200 else 1)"

CMD ["streamlit", "run", "app.py", "--server.address=0.0.0.0", "--server.port=8501"]
