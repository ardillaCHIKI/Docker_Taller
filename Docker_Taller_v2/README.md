# Taller mecánico · Órdenes de reparación (v2)

Aplicación web (Streamlit + Python) en **un único contenedor** que se conecta a
**PostgreSQL** (Amazon RDS privado en AWS, o un contenedor PostgreSQL 18 en local).

Versión 2: perfiles con página de ingreso, pestañas **Consulta / Registro / Historial**,
estados del proceso con reglas de cambio aplicadas por la base de datos, códigos
internos e historial completo de cada orden.

## Contenido

| Fichero | Para qué sirve |
|---|---|
| `app.py` | Interfaz web (login, pestañas, vistas por perfil) |
| `db.py` | Acceso a datos: perfiles, transacciones, códigos, pérdida de conexión |
| `sql/001_esquema_inicial.sql` | Esquema de la versión 1 (clientes, vehículos, órdenes) |
| `sql/002_perfiles_estados_historial.sql` | Migración v1 → v2: estados, códigos, usuarios, historial y triggers |
| `inicializar.py` | Aplica las migraciones, crea roles y permisos, datos y cuentas de prueba |
| `comprobar.py` | Pruebas automáticas (tabla de evidencias con `--markdown`) |
| `configurar.py` | Genera el `.env` para local o AWS |
| `.env.example` | Ejemplo de configuración **sin secretos** |
| `Dockerfile`, `compose.yaml` | Imagen y arranque del contenedor |
| `compose.aws.yaml` | Opcional en la EC2: envía los registros a CloudWatch Logs |
| `requirements.txt` | Dependencias de Python con versión fijada |

## Proceso, perfiles y estados

Ciclo de una **orden de reparación** con aprobación del presupuesto por el cliente:

```
recibida ─► presupuestada ─► aprobada ─► en_reparacion ─► terminada ─► entregada
   │              │    └───► rechazada ───────────────────────────────►┘
   └──────────────┴──► cancelada
```

| Perfil | Rol SQL | Qué puede hacer |
|---|---|---|
| Administrador | `taller_admin` | Todo lo del encargado + gestionar usuarios + cancelar una orden ya presupuestada |
| Encargado | `taller_encargado` | Registrar órdenes, presupuestar, reparar, entregar, cancelar antes de presupuestar |
| Usuario final (cliente) | `taller_cliente` | Ver sus coches y órdenes; aceptar o rechazar sus presupuestos |

La app se conecta con un único usuario SQL (`DB_USER`) que **sin rol solo puede leer
la tabla de usuarios** (login). En cada operación hace `SET LOCAL ROLE` al rol del
perfil, de modo que **PostgreSQL** concede o rechaza la operación. El trigger
`fn_ordenes_historial` valida cada cambio de estado (tabla `transiciones`) y escribe
el historial **en la misma transacción**.

## Códigos internos

No son estados del proceso ni códigos HTTP: describen el **resultado de una operación**.
Están en la tabla `taller.codigos` y en `db.CODIGOS`.

| Tipo | Códigos |
|---|---|
| Operación correcta | `OK-00` importada · `OK-01` creado · `OK-02` cambio de estado · `OK-03` datos actualizados · `OK-04` usuario |
| Información incompleta | `INF-01` datos que faltan o son incorrectos · `INF-02` falta información para el cambio de estado |
| Finalización | `FIN-01` entregada reparada · `FIN-02` devuelta sin reparar · `FIN-03` cancelada |
| Incidencia | `INC-01` sin conexión · `INC-02` perfil no autorizado · `INC-03` regla del proceso · `INC-04` cambio en otra sesión · `INC-05` duplicado · `INC-06` resultado desconocido · `INC-07` login · `INC-99` inesperado |

Cada resultado se escribe también como una línea JSON en la salida del contenedor
(`docker logs taller-app`), lista para CloudWatch Logs.

## Arranque en local (Linux)

```bash
python3 configurar.py local                                   # crea .env y certs/
docker compose --profile local build
docker compose --profile local run --rm app python inicializar.py   # contraseña admin: DB_ADMIN_PASSWORD del .env
docker compose --profile local up -d
docker compose --profile local run --rm app python comprobar.py
# Web: http://localhost:8501
```

`inicializar.py` muestra **una sola vez** las contraseñas de las cuentas de prueba
(`admin`, `encargado`, `cliente.maria`, `cliente.vidal`). Para generarlas de nuevo:
`... python inicializar.py --restablecer-pruebas`.

## Actualizar el despliegue de AWS (EC2 + RDS) de v1 a v2

En la EC2, dentro de la carpeta del proyecto (con el `.env` de AWS ya existente):

```bash
git pull                                            # o copiar los ficheros nuevos
docker compose build
docker compose run --rm app python inicializar.py --crear-lector docente
#   → pide el usuario maestro de RDS y su contraseña
#   → migra la base CONSERVANDO los datos (las órdenes existentes pasan al historial con OK-00)
docker compose up -d                                # sustituye el contenedor v1 por el v2
docker compose run --rm app python comprobar.py
```

Con registros en CloudWatch Logs (la EC2 necesita un rol de IAM con `logs:CreateLogGroup`, `logs:CreateLogStream` y `logs:PutLogEvents`):
`docker compose -f compose.yaml -f compose.aws.yaml up -d`.

## Identificar el contenedor, la imagen y el puerto

```bash
docker ps --filter name=taller-app --format 'table {{.Names}}\t{{.Image}}\t{{.Ports}}\t{{.Status}}'
docker inspect taller-app --format '{{.Config.Image}} · versión {{index .Config.Labels "org.opencontainers.image.version"}}'
docker exec taller-app python comprobar.py --salud   # conexión con la base (0 = OK, 1 = INC-01)
```

## Consultas de solo lectura (usuario SQL del docente)

Desde la EC2 (la RDS es privada), con el usuario creado por `--crear-lector`:

```bash
docker run --rm -it -v ./certs:/certs:ro postgres:18-alpine psql \
  "host=<endpoint-RDS> port=5432 dbname=taller_db user=docente sslmode=verify-full sslrootcert=/certs/global-bundle.pem"
```

```sql
SELECT id, estado, matricula, cliente, presupuesto, version, actualizado_en FROM v_ordenes WHERE id = 13;
SELECT fecha, usuario, perfil, accion, estado_anterior, estado_nuevo, cambios, codigo, comentario
  FROM historial_ordenes WHERE orden_id = 13 ORDER BY fecha, id;
SELECT ssl, version, cipher FROM pg_stat_ssl WHERE pid = pg_backend_pid();
```

## Pérdida de conexión con la base

* Si la base no responde, la app muestra **INC-01** y no confirma nada.
* Si la conexión cae justo al confirmar, muestra **INC-06** y guarda la operación en
  «Operaciones pendientes de verificar»; al volver la conexión, «Verificar» consulta el
  historial por su identificador (`operacion_id`) y dice si se guardó o no.

## Seguridad

* Secretos solo en `.env` (fuera del repositorio y de la imagen) y por canal privado.
* Contraseñas de la web con PBKDF2-SHA256 y sal; nunca en claro.
* Contenedor sin root, sin capacidades del kernel y con `no-new-privileges`.
* Nadie tiene `DELETE`; el historial solo admite `INSERT`.
