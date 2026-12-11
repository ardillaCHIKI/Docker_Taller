"""
db.py · Acceso a datos del Taller mecánico (versión 2).

Todo lo que toca PostgreSQL pasa por aquí. Ideas clave:

  * PERFILES. La app se conecta siempre con el mismo usuario SQL (DB_USER),
    que por sí solo SOLO puede leer la tabla de usuarios (para el login).
    En cada operación hace `SET LOCAL ROLE` al rol del perfil conectado:
        administrador → taller_admin · encargado → taller_encargado
        usuario final → taller_cliente
    Así es PostgreSQL quien concede o deniega cada acción.

  * DOS BARRERAS. Esta capa comprueba permisos y reglas antes de ir a la base
    (mensajes claros para el usuario) y la base lo vuelve a comprobar con sus
    permisos y su trigger (por si alguien se salta la aplicación).

  * TRANSACCIONES. Cada operación es una transacción: el cambio de la orden y
    su fila de historial se guardan juntos o no se guarda nada.

  * PÉRDIDA DE CONEXIÓN. Si la base no responde, se lanza INC-01 y NO se da
    nada por guardado. Si la conexión cae justo al confirmar (COMMIT), se lanza
    INC-06 con el identificador de la operación para verificarla después.

  * CÓDIGOS INTERNOS (OK, INF, FIN, INC). Son de la aplicación: no son estados
    del proceso ni códigos HTTP. Cada resultado se escribe además como una
    línea JSON en la salida del contenedor (docker logs / CloudWatch Logs).
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import time
import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable

import psycopg
from psycopg import errors, sql
from psycopg.rows import dict_row

try:  # fuera de Docker carga el .env; dentro, las variables llegan desde Compose
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parent / ".env", override=False)
except ImportError:  # pragma: no cover
    pass

VERSION_APP = os.environ.get("APP_VERSION", "2.0.0")
ESQUEMA = "taller"
ZONA_HORARIA = os.environ.get("TZ", "Europe/Madrid")

# --------------------------------------------------------------------------
# Perfiles, roles SQL y permisos de la aplicación
# --------------------------------------------------------------------------
PERFILES = {
    "administrador": "Administrador",
    "encargado": "Encargado del taller",
    "usuario_final": "Cliente (usuario final)",
}
ROL_SQL = {
    "administrador": "taller_admin",
    "encargado": "taller_encargado",
    "usuario_final": "taller_cliente",
}
PERMISOS = {
    "administrador": {"ver_todo", "registrar", "actualizar_orden", "gestionar_usuarios", "cambiar_estado"},
    "encargado": {"ver_todo", "registrar", "actualizar_orden", "cambiar_estado"},
    "usuario_final": {"ver_propio", "cambiar_estado"},
}

# --------------------------------------------------------------------------
# Códigos internos (copia de la tabla taller.codigos, para poder mostrarlos
# aunque la base no responda). comprobar.py verifica que coinciden.
# --------------------------------------------------------------------------
CODIGOS = {
    "OK-00": ("correcta", "Orden importada de la versión anterior de la aplicación"),
    "OK-01": ("correcta", "Registro creado"),
    "OK-02": ("correcta", "Cambio de estado realizado"),
    "OK-03": ("correcta", "Datos de la orden actualizados sin cambiar de estado"),
    "OK-04": ("correcta", "Usuario creado o modificado"),
    "INF-01": ("incompleta", "Faltan datos obligatorios o tienen un formato incorrecto"),
    "INF-02": ("incompleta", "Falta información necesaria para este cambio de estado"),
    "FIN-01": ("finalizacion", "Orden finalizada: coche reparado y entregado"),
    "FIN-02": ("finalizacion", "Orden finalizada: coche devuelto sin reparar (presupuesto rechazado)"),
    "FIN-03": ("finalizacion", "Orden cancelada"),
    "INC-01": ("incidencia", "Sin conexión con la base de datos: la operación NO se ha guardado"),
    "INC-02": ("incidencia", "Operación no permitida para el perfil conectado"),
    "INC-03": ("incidencia", "Cambio no permitido por las reglas del proceso"),
    "INC-04": ("incidencia", "La orden cambió en otra sesión mientras se editaba"),
    "INC-05": ("incidencia", "Registro duplicado (matrícula o usuario ya existentes)"),
    "INC-06": ("incidencia", "Se perdió la conexión al confirmar: no se sabe si se guardó"),
    "INC-07": ("incidencia", "Usuario o contraseña incorrectos, o cuenta desactivada"),
    "INC-99": ("incidencia", "Error inesperado"),
}

# Reglas de datos (las mismas que comprueba la base)
LETRAS_MATRICULA = "BCDFGHJKLMNPRSTVWXYZ"
RE_MATRICULA = re.compile(rf"^[0-9]{{4}}[{LETRAS_MATRICULA}]{{3}}$")
RE_TELEFONO = re.compile(r"^[6789][0-9]{8}$")
RE_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")
RE_LOGIN = re.compile(r"^[a-z0-9._-]{3,40}$")
ANIO_MIN = 1950
KM_MAX = 2_000_000
PRESUPUESTO_MAX = Decimal("99999999.99")
SSLMODES = ("disable", "allow", "prefer", "require", "verify-ca", "verify-full")


# --------------------------------------------------------------------------
# Errores: cada uno lleva su código interno
# --------------------------------------------------------------------------
class ErrorTaller(Exception):
    codigo = "INC-99"

    def __init__(self, mensaje: str = "", errores: list[str] | None = None, operacion_id: str | None = None):
        self.errores = errores or ([mensaje] if mensaje else [])
        self.operacion_id = operacion_id
        super().__init__(mensaje or "; ".join(self.errores) or CODIGOS[self.codigo][1])

    @property
    def descripcion(self) -> str:
        return CODIGOS[self.codigo][1]


class ErrorConfiguracion(ErrorTaller):
    codigo = "INC-99"


class ErrorValidacion(ErrorTaller):
    codigo = "INF-01"


class ErrorInfoIncompleta(ErrorTaller):
    codigo = "INF-02"


class ErrorConexion(ErrorTaller):
    codigo = "INC-01"


class ErrorPermiso(ErrorTaller):
    codigo = "INC-02"


class ErrorRegla(ErrorTaller):
    codigo = "INC-03"


class ErrorConflicto(ErrorTaller):
    codigo = "INC-04"


class ErrorDuplicado(ErrorTaller):
    codigo = "INC-05"


class ErrorResultadoDesconocido(ErrorTaller):
    codigo = "INC-06"


class ErrorCredenciales(ErrorTaller):
    codigo = "INC-07"


class ErrorNoEncontrado(ErrorTaller):
    codigo = "INF-01"


# --------------------------------------------------------------------------
# Registro de eventos: una línea JSON por resultado → docker logs / CloudWatch
# --------------------------------------------------------------------------
def log_evento(codigo: str, usuario: dict | None = None, **detalle: Any) -> None:
    linea = {
        "ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "app": "taller",
        "version": VERSION_APP,
        "codigo": codigo,
        "tipo": CODIGOS.get(codigo, ("?", ""))[0],
        "usuario": (usuario or {}).get("login"),
        "perfil": (usuario or {}).get("perfil"),
        **{k: (str(v) if not isinstance(v, (int, float, bool, type(None))) else v) for k, v in detalle.items()},
    }
    print(json.dumps(linea, ensure_ascii=False), file=sys.stdout, flush=True)


# --------------------------------------------------------------------------
# Configuración y conexión
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Config:
    host: str
    port: int
    dbname: str
    user: str
    password: str
    sslmode: str
    sslrootcert: str

    def parametros(self) -> dict:
        p = {"host": self.host, "port": self.port, "dbname": self.dbname, "user": self.user,
             "password": self.password, "sslmode": self.sslmode}
        if self.sslrootcert:
            p["sslrootcert"] = self.sslrootcert
        return p

    def resumen(self) -> dict:
        return {"host": self.host, "puerto": self.port, "base": self.dbname, "usuario": self.user,
                "sslmode": self.sslmode, "sslrootcert": self.sslrootcert or "(ninguno)"}


def cargar_config(usuario: str | None = None, password: str | None = None) -> Config:
    faltan = [v for v in ("DB_HOST", "DB_NAME", "DB_USER", "DB_PASSWORD") if not os.environ.get(v)]
    if usuario:
        faltan = [v for v in faltan if v not in ("DB_USER", "DB_PASSWORD")]
    if faltan:
        raise ErrorConfiguracion("Faltan variables de configuración: " + ", ".join(faltan)
                                 + ". Genera el .env con 'python3 configurar.py local' o 'aws'.")
    try:
        port = int(os.environ.get("DB_PORT", "5432"))
    except ValueError:
        raise ErrorConfiguracion("DB_PORT debe ser un número.")
    sslmode = os.environ.get("DB_SSLMODE", "verify-full").strip()
    if sslmode not in SSLMODES:
        raise ErrorConfiguracion(f"DB_SSLMODE='{sslmode}' no es válido.")
    sslrootcert = os.environ.get("DB_SSLROOTCERT", "").strip()
    if sslmode in ("verify-ca", "verify-full"):
        if not sslrootcert:
            raise ErrorConfiguracion(f"Con DB_SSLMODE={sslmode} hay que indicar DB_SSLROOTCERT.")
        if not Path(sslrootcert).is_file():
            raise ErrorConfiguracion(f"No existe el certificado {sslrootcert}.")
    return Config(
        host=os.environ["DB_HOST"].strip(), port=port, dbname=os.environ["DB_NAME"].strip(),
        user=(usuario or os.environ["DB_USER"]).strip(),
        password=password if password is not None else os.environ["DB_PASSWORD"],
        sslmode=sslmode, sslrootcert=sslrootcert,
    )


def conectar(cfg: Config | None = None) -> psycopg.Connection:
    """Conexión nueva. Si la base no responde → ErrorConexion (INC-01)."""
    cfg = cfg or cargar_config()
    try:
        return psycopg.connect(
            **cfg.parametros(),
            connect_timeout=5,
            application_name=f"taller-app/{VERSION_APP}",
            row_factory=dict_row,
            # esquema, hora local y límite de 10 s por consulta
            options=f"-c search_path={ESQUEMA} -c TimeZone={ZONA_HORARIA} -c statement_timeout=10000",
            keepalives=1, keepalives_idle=10, keepalives_interval=5, keepalives_count=2,
        )
    except psycopg.OperationalError as e:
        raise ErrorConexion(f"No se puede conectar con la base de datos ({cfg.host}).") from e


# --------------------------------------------------------------------------
# Contraseñas: PBKDF2-SHA256 con sal (biblioteca estándar)
# --------------------------------------------------------------------------
ITERACIONES = 240_000


def hash_password(password: str) -> str:
    sal = secrets.token_bytes(16)
    h = hashlib.pbkdf2_hmac("sha256", password.encode(), sal, ITERACIONES)
    return "pbkdf2_sha256${}${}${}".format(
        ITERACIONES, base64.b64encode(sal).decode(), base64.b64encode(h).decode())


def verificar_password(password: str, guardado: str) -> bool:
    try:
        _, it, sal, h = guardado.split("$")
        calc = hashlib.pbkdf2_hmac("sha256", password.encode(), base64.b64decode(sal), int(it))
        return hmac.compare_digest(calc, base64.b64decode(h))
    except (ValueError, TypeError):
        return False


def generar_password(n: int = 14) -> str:
    alfabeto = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alfabeto) for _ in range(n))


# --------------------------------------------------------------------------
# Núcleo: ejecutar una operación con el rol del perfil, en una transacción
# --------------------------------------------------------------------------
def _exigir(usuario: dict, permiso: str) -> None:
    if not usuario or permiso not in PERMISOS.get(usuario.get("perfil"), set()):
        raise ErrorPermiso(f"Tu perfil ({PERFILES.get(usuario.get('perfil'), '?')}) no permite esta operación.")


def _traducir(e: psycopg.Error, op_id: str | None = None) -> ErrorTaller:
    """Convierte un error de PostgreSQL en un error con código interno."""
    estado = getattr(e, "sqlstate", None) or ""
    mensaje = (getattr(e.diag, "message_primary", None) or str(e)).strip()
    restriccion = getattr(e.diag, "constraint_name", None) or ""
    if estado == "TL001":
        return ErrorInfoIncompleta(mensaje, operacion_id=op_id)
    if estado == "TL002" or isinstance(e, errors.InsufficientPrivilege):
        return ErrorPermiso(f"La base de datos ha rechazado la operación: {mensaje}", operacion_id=op_id)
    if estado == "TL003":
        return ErrorRegla(mensaje, operacion_id=op_id)
    if isinstance(e, errors.UniqueViolation):
        if restriccion == "vehiculos_matricula_unica":
            return ErrorDuplicado("Ya existe un vehículo con esa matrícula. No se ha guardado nada.", operacion_id=op_id)
        if restriccion == "usuarios_login_unico":
            return ErrorDuplicado("Ya existe un usuario con ese nombre de acceso.", operacion_id=op_id)
        return ErrorDuplicado("Registro duplicado. No se ha guardado nada.", operacion_id=op_id)
    if isinstance(e, (errors.CheckViolation, errors.NotNullViolation, errors.StringDataRightTruncation,
                      errors.ForeignKeyViolation, errors.InvalidTextRepresentation)):
        return ErrorValidacion(f"La base de datos rechazó un dato ({restriccion or mensaje}).", operacion_id=op_id)
    if isinstance(e, (errors.QueryCanceled,)):
        return ErrorConexion("La base de datos tardó demasiado en responder. No se ha guardado nada.", operacion_id=op_id)
    if isinstance(e, psycopg.OperationalError):
        return ErrorConexion("Se perdió la conexión con la base de datos. No se ha guardado nada.", operacion_id=op_id)
    return ErrorTaller(f"Error inesperado: {mensaje}", operacion_id=op_id)


def _preparar_sesion(conn: psycopg.Connection, usuario: dict, op_id: str, comentario: str | None) -> None:
    """Dentro de la transacción: rol del perfil + datos para el historial."""
    conn.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(ROL_SQL[usuario["perfil"]])))
    conn.execute(
        """SELECT set_config('taller.usuario', %s, true), set_config('taller.usuario_id', %s, true),
                  set_config('taller.cliente_id', %s, true), set_config('taller.operacion_id', %s, true),
                  set_config('taller.comentario', %s, true)""",
        (usuario["login"], str(usuario["id"]), str(usuario.get("cliente_id") or ""), op_id, comentario or ""),
    )


def ejecutar(usuario: dict, fn: Callable[[psycopg.Connection], Any], *, comentario: str | None = None,
             escritura: bool = True, cfg: Config | None = None) -> tuple[Any, str]:
    """Ejecuta `fn(conn)` con el rol del perfil en UNA transacción.
    Devuelve (resultado, operacion_id). Errores → excepciones con código interno."""
    op_id = str(uuid.uuid4())
    conn = conectar(cfg)  # ErrorConexion (INC-01) si no hay base
    try:
        try:
            _preparar_sesion(conn, usuario, op_id, comentario)
            resultado = fn(conn)
        except ErrorTaller:
            conn.rollback()
            raise
        except psycopg.Error as e:
            try:
                conn.rollback()
            except psycopg.Error:
                pass
            raise _traducir(e, op_id) from e

        if not escritura:
            conn.rollback()
            return resultado, op_id
        try:
            conn.commit()
        except psycopg.OperationalError as e:
            # El COMMIT se envió pero no hubo respuesta: puede haberse guardado o no.
            raise ErrorResultadoDesconocido(
                "Se perdió la conexión al confirmar la operación. No la repitas: verifica primero si se guardó.",
                operacion_id=op_id) from e
        except psycopg.Error as e:
            raise _traducir(e, op_id) from e
        return resultado, op_id
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def leer(usuario: dict, fn: Callable[[psycopg.Connection], Any]) -> Any:
    return ejecutar(usuario, fn, escritura=False)[0]


# --------------------------------------------------------------------------
# Login y estado del servicio
# --------------------------------------------------------------------------
def login(nombre: str, password: str) -> dict:
    nombre = (nombre or "").strip().lower()
    with conectar() as conn:
        fila = conn.execute(
            "SELECT id, login, nombre, perfil, cliente_id, activo, password_hash FROM usuarios WHERE login = %s",
            (nombre,),
        ).fetchone()
    if not fila or not fila["activo"] or not verificar_password(password or "", fila["password_hash"]):
        time.sleep(0.5)  # frena los intentos a ciegas
        log_evento("INC-07", {"login": nombre}, detalle="login fallido")
        raise ErrorCredenciales("Usuario o contraseña incorrectos, o cuenta desactivada.")
    usuario = {k: fila[k] for k in ("id", "login", "nombre", "perfil", "cliente_id")}
    log_evento("OK-01", usuario, detalle="inicio de sesión")
    return usuario


def cuentas_de_prueba() -> list[dict]:
    """Para la página de ingreso: login y perfil (nunca contraseñas)."""
    with conectar() as conn:
        return conn.execute(
            "SELECT login, nombre, perfil FROM usuarios WHERE activo ORDER BY "
            "array_position(ARRAY['administrador','encargado','usuario_final']::varchar[], perfil), login"
        ).fetchall()


def info_conexion() -> dict:
    cfg = cargar_config()
    t0 = time.perf_counter()
    with conectar(cfg) as conn:
        fila = conn.execute(
            """SELECT current_user AS usuario, current_database() AS base,
                      host(inet_server_addr()) AS ip_servidor, inet_server_port() AS puerto_servidor,
                      current_setting('server_version') AS version_postgres,
                      s.ssl, s.version AS tls_version, s.cipher AS tls_cifrado
                 FROM pg_stat_ssl s WHERE s.pid = pg_backend_pid()"""
        ).fetchone()
    return {"host": cfg.host, "sslmode": cfg.sslmode, "latencia_ms": round((time.perf_counter() - t0) * 1000), **fila}


# --------------------------------------------------------------------------
# Validación (primera barrera)
# --------------------------------------------------------------------------
def normalizar_matricula(texto: str | None) -> str:
    return re.sub(r"[\s\-]", "", (texto or "")).upper()


def formatear_matricula(m: str) -> str:
    m = (m or "").strip()
    return f"{m[:4]} {m[4:]}" if len(m) == 7 else m


def _texto(v) -> str:
    return (v or "").strip()


def validar_cliente(datos: dict) -> tuple[dict, list[str]]:
    errores = []
    nombre = _texto(datos.get("nombre"))
    telefono = re.sub(r"[\s\-]", "", _texto(datos.get("telefono")))
    if telefono.startswith("+34"):
        telefono = telefono[3:]
    email = _texto(datos.get("email")) or None
    if not 2 <= len(nombre) <= 100:
        errores.append("Nombre del cliente: entre 2 y 100 caracteres.")
    if not RE_TELEFONO.match(telefono):
        errores.append("Teléfono: 9 dígitos que empiecen por 6, 7, 8 o 9.")
    if email and (len(email) > 120 or not RE_EMAIL.match(email)):
        errores.append("Email: formato no válido.")
    return {"nombre": nombre, "telefono": telefono, "email": email}, errores


def validar_vehiculo(datos: dict) -> tuple[dict, list[str]]:
    errores = []
    matricula = normalizar_matricula(datos.get("matricula"))
    marca, modelo = _texto(datos.get("marca")), _texto(datos.get("modelo"))
    anio_max = dt.date.today().year + 1
    if not RE_MATRICULA.match(matricula):
        errores.append("Matrícula: formato 0000 BBB (4 números y 3 consonantes, sin vocales, Ñ ni Q).")
    if not 2 <= len(marca) <= 40:
        errores.append("Marca: entre 2 y 40 caracteres.")
    if not 1 <= len(modelo) <= 60:
        errores.append("Modelo: entre 1 y 60 caracteres.")
    try:
        anio = int(datos.get("anio"))
        if not ANIO_MIN <= anio <= anio_max:
            errores.append(f"Año: entre {ANIO_MIN} y {anio_max}.")
    except (TypeError, ValueError):
        anio = None
        errores.append("Año: debe ser un número entero.")
    return {"matricula": matricula, "marca": marca, "modelo": modelo, "anio": anio}, errores


def validar_orden_nueva(datos: dict) -> tuple[dict, list[str]]:
    errores = []
    hoy = dt.date.today()
    fecha_entrada = datos.get("fecha_entrada") or hoy
    fecha_entrega = datos.get("fecha_entrega") or None
    descripcion = _texto(datos.get("descripcion"))
    try:
        km = int(datos.get("kilometros"))
        if km < 0:
            errores.append("Kilómetros: no pueden ser negativos.")
        elif km > KM_MAX:
            errores.append("Kilómetros: valor demasiado alto.")
    except (TypeError, ValueError):
        km = None
        errores.append("Kilómetros: debe ser un número entero.")
    if not isinstance(fecha_entrada, dt.date) or fecha_entrada > hoy:
        errores.append("Fecha de entrada: no puede ser futura.")
    if fecha_entrega is not None and isinstance(fecha_entrada, dt.date) and fecha_entrega < fecha_entrada:
        errores.append("Entrega prevista: no puede ser anterior a la fecha de entrada.")
    if not 5 <= len(descripcion) <= 500:
        errores.append("Avería: entre 5 y 500 caracteres.")
    return {"fecha_entrada": fecha_entrada, "fecha_entrega": fecha_entrega, "kilometros": km,
            "descripcion": descripcion}, errores


def _validar_presupuesto(valor) -> tuple[Decimal | None, list[str]]:
    if valor in (None, ""):
        return None, []
    try:
        p = Decimal(str(valor)).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None, ["Presupuesto: debe ser un número."]
    if p < 0:
        return None, ["Presupuesto: no puede ser negativo."]
    if p > PRESUPUESTO_MAX:
        return None, ["Presupuesto: importe demasiado alto."]
    return p, []


# --------------------------------------------------------------------------
# Catálogos
# --------------------------------------------------------------------------
def estados(usuario: dict) -> dict[str, dict]:
    filas = leer(usuario, lambda c: c.execute("SELECT * FROM estados ORDER BY orden").fetchall())
    return {f["estado"]: f for f in filas}


def transiciones_posibles(usuario: dict, estado_actual: str) -> list[dict]:
    """Cambios de estado que el perfil conectado puede hacer desde `estado_actual`."""
    return leer(usuario, lambda c: c.execute(
        "SELECT t.destino, t.accion, e.nombre FROM transiciones t JOIN estados e ON e.estado = t.destino "
        "WHERE t.origen = %s AND t.perfil = %s ORDER BY e.orden",
        (estado_actual, usuario["perfil"])).fetchall())


def catalogo_codigos(usuario: dict) -> list[dict]:
    return leer(usuario, lambda c: c.execute("SELECT * FROM codigos ORDER BY codigo").fetchall())


# --------------------------------------------------------------------------
# Consultas
# --------------------------------------------------------------------------
def _filtro_cliente(usuario: dict) -> tuple[str, tuple]:
    """El usuario final solo ve lo suyo."""
    if usuario["perfil"] == "usuario_final":
        return " AND cliente_id = %s", (usuario["cliente_id"],)
    return "", ()


def resumen(usuario: dict) -> dict:
    extra, params = _filtro_cliente(usuario)

    def q(c):
        por_estado = {f["estado"]: f["n"] for f in c.execute(
            f"SELECT estado, count(*) AS n FROM v_ordenes WHERE true{extra} GROUP BY estado", params).fetchall()}
        abiertas = sum(n for e, n in por_estado.items() if e not in ("entregada", "cancelada"))
        return {"por_estado": por_estado, "abiertas": abiertas, "total": sum(por_estado.values()),
                "pendientes_cliente": por_estado.get("presupuestada", 0)}
    return leer(usuario, q)


def listar_ordenes(usuario: dict, estados_filtro: list[str] | None = None, texto: str = "",
                   limite: int = 200) -> list[dict]:
    extra, params = _filtro_cliente(usuario)
    condiciones, valores = [f"true{extra}"], list(params)
    if estados_filtro:
        condiciones.append("estado = ANY(%s)")
        valores.append(estados_filtro)
    if texto:
        condiciones.append("(matricula ILIKE %s OR cliente ILIKE %s OR descripcion ILIKE %s)")
        t = f"%{normalizar_matricula(texto) if RE_MATRICULA.match(normalizar_matricula(texto)) else texto.strip()}%"
        valores += [t, t, t]
    valores.append(limite)
    consulta = ("SELECT id, estado, estado_nombre, matricula, marca, modelo, cliente, telefono, fecha_entrada, "
                "fecha_entrega, kilometros, descripcion, diagnostico, presupuesto, motivo_cierre, version, "
                "actualizado_en FROM v_ordenes WHERE " + " AND ".join(condiciones)
                + " ORDER BY actualizado_en DESC, id DESC LIMIT %s")
    return leer(usuario, lambda c: c.execute(consulta, valores).fetchall())


def obtener_orden(usuario: dict, orden_id: int) -> dict:
    extra, params = _filtro_cliente(usuario)
    fila = leer(usuario, lambda c: c.execute(
        f"SELECT * FROM v_ordenes WHERE id = %s{extra}", (orden_id, *params)).fetchone())
    if fila is None:
        raise ErrorNoEncontrado(f"No existe la orden {orden_id} o no tienes acceso a ella.")
    return fila


def historial(usuario: dict, orden_id: int) -> list[dict]:
    obtener_orden(usuario, orden_id)  # comprueba que existe y que el perfil puede verla
    return leer(usuario, lambda c: c.execute(
        """SELECT h.id, h.fecha, h.usuario, h.perfil, h.accion, h.estado_anterior, h.estado_nuevo,
                  h.cambios, h.codigo, k.descripcion AS codigo_descripcion, h.comentario, h.operacion_id
             FROM historial_ordenes h JOIN codigos k ON k.codigo = h.codigo
            WHERE h.orden_id = %s ORDER BY h.fecha, h.id""", (orden_id,)).fetchall())


def listar_clientes(usuario: dict) -> list[dict]:
    _exigir(usuario, "ver_todo")
    return leer(usuario, lambda c: c.execute(
        "SELECT id, nombre, telefono, email FROM clientes ORDER BY nombre").fetchall())


def listar_vehiculos(usuario: dict) -> list[dict]:
    extra, params = _filtro_cliente(usuario)
    extra = extra.replace("cliente_id", "v.cliente_id")
    return leer(usuario, lambda c: c.execute(
        f"""SELECT v.id, v.matricula, v.marca, v.modelo, v.anio, v.cliente_id, c.nombre AS cliente,
                   count(o.id) AS ordenes, max(o.kilometros) AS ultimos_km
              FROM vehiculos v JOIN clientes c ON c.id = v.cliente_id
              LEFT JOIN ordenes_reparacion o ON o.vehiculo_id = v.id
             WHERE true{extra}
             GROUP BY v.id, c.id ORDER BY v.matricula""", params).fetchall())


# --------------------------------------------------------------------------
# Escrituras
# --------------------------------------------------------------------------
def registrar_orden(usuario: dict, orden: dict, *, vehiculo_id: int | None = None,
                    vehiculo_nuevo: dict | None = None, cliente_id: int | None = None,
                    cliente_nuevo: dict | None = None) -> dict:
    """Abre una orden en estado «recibida». Si el coche es nuevo, crea también
    el vehículo (y el cliente) en la MISMA transacción."""
    _exigir(usuario, "registrar")
    errores: list[str] = []
    if (vehiculo_id is None) == (vehiculo_nuevo is None):
        errores.append("Indica un vehículo existente o los datos de uno nuevo.")
    if vehiculo_nuevo is not None:
        vehiculo_nuevo, e = validar_vehiculo(vehiculo_nuevo)
        errores += e
        if (cliente_id is None) == (cliente_nuevo is None):
            errores.append("Indica un cliente existente o los datos de uno nuevo.")
        if cliente_nuevo is not None:
            cliente_nuevo, e = validar_cliente(cliente_nuevo)
            errores += e
    orden, e = validar_orden_nueva(orden)
    errores += e
    if errores:
        log_evento("INF-01", usuario, detalle="; ".join(errores))
        raise ErrorValidacion(errores=errores)

    def tx(c: psycopg.Connection) -> dict:
        nonlocal cliente_id, vehiculo_id
        if vehiculo_nuevo is not None:
            if cliente_nuevo is not None:
                cliente_id = c.execute(
                    "INSERT INTO clientes (nombre, telefono, email) VALUES (%s, %s, %s) RETURNING id",
                    (cliente_nuevo["nombre"], cliente_nuevo["telefono"], cliente_nuevo["email"])).fetchone()["id"]
            vehiculo_id = c.execute(
                "INSERT INTO vehiculos (matricula, cliente_id, marca, modelo, anio) VALUES (%s,%s,%s,%s,%s) RETURNING id",
                (vehiculo_nuevo["matricula"], cliente_id, vehiculo_nuevo["marca"], vehiculo_nuevo["modelo"],
                 vehiculo_nuevo["anio"])).fetchone()["id"]
        else:
            previo = c.execute("SELECT max(kilometros) AS km FROM ordenes_reparacion WHERE vehiculo_id = %s",
                               (vehiculo_id,)).fetchone()["km"]
            if previo is not None and orden["kilometros"] < previo:
                raise ErrorValidacion(f"Kilómetros: {orden['kilometros']} es menos que en la última visita ({previo} km).")
        orden_id = c.execute(
            """INSERT INTO ordenes_reparacion (vehiculo_id, fecha_entrada, fecha_entrega, kilometros, descripcion)
               VALUES (%s, %s, %s, %s, %s) RETURNING id""",
            (vehiculo_id, orden["fecha_entrada"], orden["fecha_entrega"], orden["kilometros"],
             orden["descripcion"])).fetchone()["id"]
        return {"orden_id": orden_id, "vehiculo_id": vehiculo_id, "cliente_id": cliente_id}

    try:
        res, op = ejecutar(usuario, tx, comentario="Alta de la orden")
    except ErrorTaller as e:
        log_evento(e.codigo, usuario, detalle=str(e), operacion_id=e.operacion_id)
        raise
    res["operacion_id"] = op
    log_evento("OK-01", usuario, orden_id=res["orden_id"], operacion_id=op)
    return res


CAMPOS_EDITABLES = ("diagnostico", "presupuesto", "fecha_entrega", "motivo_cierre")


def actualizar_orden(usuario: dict, orden_id: int, version: int, *, destino: str | None = None,
                     cambios: dict | None = None, comentario: str | None = None) -> dict:
    """Cambia el estado y/o datos de una orden.
    `version` es la que tenía la orden al abrir el formulario: si otra sesión la
    ha cambiado entretanto, no se sobrescribe nada (INC-04)."""
    cambios = {k: v for k, v in (cambios or {}).items() if k in CAMPOS_EDITABLES}
    if usuario["perfil"] == "usuario_final":
        if cambios:
            raise ErrorPermiso("Un cliente solo puede aceptar o rechazar el presupuesto.")
        _exigir(usuario, "cambiar_estado")
    else:
        _exigir(usuario, "actualizar_orden")
    comentario = _texto(comentario) or None

    # Validación de los datos (primera barrera)
    errores = []
    if "presupuesto" in cambios:
        cambios["presupuesto"], e = _validar_presupuesto(cambios["presupuesto"])
        errores += e
    for campo, minimo in (("diagnostico", 5), ("motivo_cierre", 5)):
        if campo in cambios:
            cambios[campo] = _texto(cambios[campo]) or None
            if cambios[campo] is not None and len(cambios[campo]) < minimo:
                errores.append(f"{campo.replace('_', ' ').capitalize()}: al menos {minimo} caracteres.")
    if comentario and len(comentario) > 500:
        errores.append("Comentario: como máximo 500 caracteres.")
    if errores:
        log_evento("INF-01", usuario, orden_id=orden_id, detalle="; ".join(errores))
        raise ErrorValidacion(errores=errores)

    actual = obtener_orden(usuario, orden_id)   # el cliente solo encuentra sus órdenes
    if actual["final"]:
        raise ErrorRegla(f"La orden {orden_id} está cerrada ({actual['estado_nombre']}).")
    if version != actual["version"]:
        log_evento("INC-04", usuario, orden_id=orden_id)
        raise ErrorConflicto("La orden ha cambiado en otra sesión desde que la abriste. Recárgala y revisa su historial.")

    if destino and destino != actual["estado"]:
        posibles = {t["destino"] for t in transiciones_posibles(usuario, actual["estado"])}
        if destino not in posibles:
            todos = leer(usuario, lambda c: c.execute(
                "SELECT perfil FROM transiciones WHERE origen = %s AND destino = %s",
                (actual["estado"], destino)).fetchall())
            if todos:
                raise ErrorPermiso(f"Tu perfil no puede pasar una orden de «{actual['estado']}» a «{destino}».")
            raise ErrorRegla(f"No se puede pasar de «{actual['estado']}» a «{destino}».")
        final = {**actual, **cambios}
        if destino == "presupuestada" and (final.get("presupuesto") is None or not final.get("diagnostico")):
            raise ErrorInfoIncompleta("Para enviar el presupuesto hacen falta el diagnóstico y el importe.")
        if destino == "cancelada" and not final.get("motivo_cierre"):
            raise ErrorInfoIncompleta("Para cancelar hay que indicar el motivo.")
    else:
        destino = None
    if not destino and not cambios:
        raise ErrorValidacion("No hay ningún cambio que guardar.")

    columnas = dict(cambios)
    if destino:
        columnas["estado"] = destino
    asignaciones = sql.SQL(", ").join(
        sql.SQL("{} = {}").format(sql.Identifier(k), sql.Placeholder()) for k in columnas)
    consulta = sql.SQL("UPDATE ordenes_reparacion SET {} WHERE id = %s AND version = %s "
                       "RETURNING estado, version").format(asignaciones)

    def tx(c: psycopg.Connection) -> dict:
        fila = c.execute(consulta, (*columnas.values(), orden_id, version)).fetchone()
        if fila is None:   # otra sesión se adelantó entre la lectura y el UPDATE
            raise ErrorConflicto("La orden ha cambiado en otra sesión. No se ha guardado nada.")
        h = c.execute("SELECT codigo FROM historial_ordenes WHERE orden_id = %s ORDER BY id DESC LIMIT 1",
                      (orden_id,)).fetchone()
        return {"estado": fila["estado"], "version": fila["version"], "codigo": h["codigo"]}

    try:
        res, op = ejecutar(usuario, tx, comentario=comentario)
    except ErrorTaller as e:
        log_evento(e.codigo, usuario, orden_id=orden_id, detalle=str(e), operacion_id=e.operacion_id)
        raise
    res["operacion_id"] = op
    log_evento(res["codigo"], usuario, orden_id=orden_id, estado=res["estado"], operacion_id=op)
    return res


# --------------------------------------------------------------------------
# Usuarios (solo administrador)
# --------------------------------------------------------------------------
def listar_usuarios(usuario: dict) -> list[dict]:
    _exigir(usuario, "gestionar_usuarios")
    return leer(usuario, lambda c: c.execute(
        """SELECT u.id, u.login, u.nombre, u.perfil, u.cliente_id, c.nombre AS cliente, u.activo, u.creado_en
             FROM usuarios u LEFT JOIN clientes c ON c.id = u.cliente_id ORDER BY u.perfil, u.login""").fetchall())


def crear_usuario(admin: dict, datos: dict) -> dict:
    _exigir(admin, "gestionar_usuarios")
    login_ = _texto(datos.get("login")).lower()
    nombre = _texto(datos.get("nombre"))
    perfil = datos.get("perfil")
    cliente_id = datos.get("cliente_id") if perfil == "usuario_final" else None
    password = datos.get("password") or ""
    errores = []
    if not RE_LOGIN.match(login_):
        errores.append("Usuario: 3–40 caracteres en minúscula (letras, números, punto, guion).")
    if len(nombre) < 2:
        errores.append("Nombre: al menos 2 caracteres.")
    if perfil not in PERFILES:
        errores.append("Perfil no válido.")
    if perfil == "usuario_final" and not cliente_id:
        errores.append("Un usuario final debe estar asociado a un cliente.")
    if len(password) < 8:
        errores.append("Contraseña: al menos 8 caracteres.")
    if errores:
        raise ErrorValidacion(errores=errores)

    def tx(c):
        return c.execute(
            "INSERT INTO usuarios (login, nombre, perfil, cliente_id, password_hash) VALUES (%s,%s,%s,%s,%s) RETURNING id",
            (login_, nombre, perfil, cliente_id, hash_password(password))).fetchone()["id"]

    try:
        uid, op = ejecutar(admin, tx)
    except ErrorTaller as e:
        log_evento(e.codigo, admin, detalle=str(e))
        raise
    log_evento("OK-04", admin, detalle=f"usuario creado: {login_} ({perfil})", operacion_id=op)
    return {"id": uid, "operacion_id": op}


def modificar_usuario(admin: dict, usuario_id: int, *, activo: bool | None = None,
                      password: str | None = None) -> None:
    _exigir(admin, "gestionar_usuarios")
    if usuario_id == admin["id"] and activo is False:
        raise ErrorRegla("No puedes desactivar tu propia cuenta.")
    columnas = {}
    if activo is not None:
        columnas["activo"] = activo
    if password is not None:
        if len(password) < 8:
            raise ErrorValidacion("Contraseña: al menos 8 caracteres.")
        columnas["password_hash"] = hash_password(password)
    if not columnas:
        return
    consulta = sql.SQL("UPDATE usuarios SET {} WHERE id = %s").format(sql.SQL(", ").join(
        sql.SQL("{} = {}").format(sql.Identifier(k), sql.Placeholder()) for k in columnas))
    ejecutar(admin, lambda c: c.execute(consulta, (*columnas.values(), usuario_id)))
    log_evento("OK-04", admin, detalle=f"usuario {usuario_id} modificado: {', '.join(columnas)}")


# --------------------------------------------------------------------------
# Verificación tras una caída (INC-06): ¿se guardó la operación?
# --------------------------------------------------------------------------
def verificar_operacion(usuario: dict, operacion_id: str) -> dict | None:
    """Busca en el historial la operación por su identificador.
    Devuelve la fila si se guardó; None si no llegó a guardarse."""
    return leer(usuario, lambda c: c.execute(
        "SELECT orden_id, fecha, accion, estado_nuevo, codigo FROM historial_ordenes WHERE operacion_id = %s "
        "ORDER BY id LIMIT 1", (operacion_id,)).fetchone())
