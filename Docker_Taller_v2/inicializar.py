"""
inicializar.py · Prepara (o actualiza) la base de datos antes de arrancar la app.

Se conecta con la credencial de ADMINISTRADOR de la base (separada de la de la
app; se pide por teclado y no se guarda en ningún sitio) y:

  1. Aplica las migraciones de la carpeta sql/ (001 esquema inicial, 002
     perfiles/estados/historial). Son idempotentes: sobre la base v1 de RDS la
     actualizan CONSERVANDO los datos; sobre una base vacía la crean.
  2. Crea los roles por perfil (taller_admin, taller_encargado, taller_cliente),
     el rol de solo lectura (taller_lectura) y el usuario de la app, con los
     permisos mínimos de cada uno.
  3. Carga datos de prueba ficticios si la base está vacía.
  4. Crea las cuentas de prueba de la web (si no existen) y muestra sus
     contraseñas UNA sola vez: guardadlas y enviadlas por canal privado.
  5. Prepara órdenes de demostración que recorren el proceso con los 3 perfiles.

Uso (dentro del contenedor):
    Local: docker compose --profile local run --rm app python inicializar.py
    AWS:   docker compose run --rm app python inicializar.py
Opciones:
    --crear-lector LOGIN   crea/actualiza el usuario SQL de SOLO LECTURA del docente
    --restablecer-pruebas  genera contraseñas nuevas para las cuentas de prueba
    --sin-datos            no carga datos de prueba ni demostración
    --reiniciar            BORRA el esquema y lo recrea (solo desarrollo, nunca en RDS)
    --admin-user X         usuario administrador (por defecto DB_ADMIN_USER o 'postgres')
"""
from __future__ import annotations

import argparse
import datetime as dt
import getpass
import os
import sys
from pathlib import Path

import psycopg
from psycopg import sql

import db

CARPETA_SQL = Path(__file__).resolve().parent / "sql"
MIGRACIONES = ["001_esquema_inicial.sql", "002_perfiles_estados_historial.sql"]
ROLES_PERFIL = ("taller_admin", "taller_encargado", "taller_cliente")
ROL_LECTURA = "taller_lectura"
TABLAS_NEGOCIO = ("clientes", "vehiculos", "ordenes_reparacion")
CATALOGOS = ("estados", "codigos", "transiciones", "version_esquema")
COLS_USUARIO_PUBLICAS = ("id", "login", "nombre", "perfil", "cliente_id", "activo", "creado_en")

# Cuentas de prueba (datos ficticios). login → (nombre, perfil, cliente asociado)
CUENTAS_PRUEBA = [
    ("admin",         "Laura Gómez (administración)",      "administrador", None),
    ("encargado",     "Pablo Ruiz (jefe de taller)",       "encargado",     None),
    ("cliente.maria", "María López García",                "usuario_final", "María López García"),
    ("cliente.vidal", "Transportes Hermanos Vidal S.L.",   "usuario_final", "Transportes Hermanos Vidal S.L."),
]

# Datos de prueba ficticios (los mismos de la versión 1)
CLIENTES = [
    ("María López García", "612345678", "maria.lopez@example.com"),
    ("Javier Martín Ruiz", "655112233", None),
    ("Lucía Fernández Gil", "699887766", "lucia.fg@example.com"),
    ("Antonio Sánchez Pérez", "634221100", None),
    ("Elena Romero Díaz", "677450012", "elena.romero@example.com"),
    ("Transportes Hermanos Vidal S.L.", "913456789", "flota@hvidal.example.com"),
]
VEHICULOS = [  # matrícula, índice cliente, marca, modelo, año
    ("1234BCD", 0, "Seat", "Ibiza", 2017), ("3141BBC", 0, "Peugeot", "208", 2023),
    ("5678FGH", 1, "Renault", "Clio", 2015), ("2468JKL", 2, "Toyota", "Corolla", 2021),
    ("1357MNP", 3, "Ford", "Focus", 2012), ("9021RST", 4, "Volkswagen", "Golf", 2019),
    ("4455VWX", 5, "Mercedes-Benz", "Sprinter", 2020), ("7788XYZ", 5, "Iveco", "Daily", 2018),
]
ORDENES = [  # vehículo, días atrás, días de taller, km, descripción, presupuesto, estado
    (0, 400, 2, 61200, "Revisión de los 60.000 km: aceite, filtros y frenos", 245.00, "entregada"),
    (0, 35, 1, 74850, "Cambio de pastillas delanteras", 120.50, "entregada"),
    (1, 20, 1, 9800, "Primera revisión oficial", 95.00, "entregada"),
    (2, 180, 3, 142300, "Sustitución del embrague", 780.00, "entregada"),
    (2, 3, None, 151020, "Ruido en la suspensión trasera", 320.00, "en_reparacion"),
    (3, 60, 1, 38900, "Cambio de neumáticos (4 uds.)", 410.00, "entregada"),
    (4, 2, None, 213400, "Testigo de motor encendido, diagnosis", None, "recibida"),
    (5, 90, 2, 55600, "Correa de distribución y bomba de agua", 690.00, "entregada"),
    (6, 15, 4, 188000, "Reparación de inyectores", 1250.00, "terminada"),
    (6, 1, None, 189150, "Revisión ITV previa", None, "recibida"),
    (7, 120, 1, 99500, "Cambio de batería", 140.00, "entregada"),
]


# --------------------------------------------------------------------------
def aplicar_migraciones(conn: psycopg.Connection, reiniciar: bool) -> None:
    if reiniciar:
        conn.execute("DROP SCHEMA IF EXISTS taller CASCADE")
        print("  · Esquema 'taller' borrado (--reiniciar).")
    for nombre in MIGRACIONES:
        conn.execute((CARPETA_SQL / nombre).read_text(encoding="utf-8"))
        print(f"  · Migración aplicada: sql/{nombre}")
    versiones = [f["version"] for f in conn.execute("SELECT version FROM taller.version_esquema ORDER BY 1")]
    print(f"  · Versión del esquema: {versiones}")


def asegurar_rol(conn, nombre: str, *, login: bool = False, password: str | None = None) -> bool:
    existe = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (nombre,)).fetchone()
    rol = sql.Identifier(nombre)
    if existe:
        if login and password is not None:
            conn.execute(sql.SQL("ALTER ROLE {} WITH LOGIN PASSWORD {}").format(rol, sql.Literal(password)))
        return False
    if login:
        conn.execute(sql.SQL("CREATE ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT "
                             "CONNECTION LIMIT 20 PASSWORD {}").format(rol, sql.Literal(password)))
    else:
        conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(rol))
    return True


def configurar_permisos(conn: psycopg.Connection, cfg_app: db.Config) -> None:
    """Permisos mínimos por perfil. Nadie tiene DELETE; el historial solo admite INSERT."""
    for r in (*ROLES_PERFIL, ROL_LECTURA):
        asegurar_rol(conn, r)
    nuevo = asegurar_rol(conn, cfg_app.user, login=True, password=cfg_app.password)
    print(f"  · Usuario de la app '{cfg_app.user}' {'creado' if nuevo else 'actualizado (contraseña = .env)'}.")

    I, S = sql.Identifier, sql.SQL
    app = I(cfg_app.user)
    base = I(cfg_app.dbname)
    adm, enc, cli, lec = (I(r) for r in (*ROLES_PERFIL, ROL_LECTURA))
    todos = S(", ").join([app, adm, enc, cli, lec])

    def t(*nombres):
        return S(", ").join(I("taller", n) for n in nombres)

    def cols(*nombres):
        return S(", ").join(I(n) for n in nombres)

    ordenes = [
        # Base de datos y esquema
        S("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(base),
        S("GRANT CONNECT ON DATABASE {} TO {}, {}").format(base, app, lec),
        S("REVOKE ALL ON SCHEMA taller FROM PUBLIC"),
        S("GRANT USAGE ON SCHEMA taller TO {}").format(todos),
        # Se parte de cero en cada ejecución
        S("REVOKE ALL ON ALL TABLES IN SCHEMA taller FROM {}").format(todos),
        # Catálogos: lectura para todos
        S("GRANT SELECT ON {} TO {}").format(t(*CATALOGOS), todos),
        # Usuario de la app SIN rol: solo puede leer usuarios (login)
        S("GRANT SELECT ON {} TO {}").format(t("usuarios"), app),
        # Administrador
        S("GRANT SELECT, INSERT ON {} TO {}").format(t("clientes", "vehiculos"), adm),
        S("GRANT SELECT ON {} TO {}").format(t("ordenes_reparacion", "v_ordenes", "historial_ordenes"), adm),
        S("GRANT INSERT ({}) ON {} TO {}").format(
            cols("vehiculo_id", "fecha_entrada", "fecha_entrega", "kilometros", "descripcion"), t("ordenes_reparacion"), adm),
        S("GRANT UPDATE ({}) ON {} TO {}").format(
            cols("estado", "diagnostico", "presupuesto", "fecha_entrega", "motivo_cierre"), t("ordenes_reparacion"), adm),
        S("GRANT INSERT ON {} TO {}").format(t("historial_ordenes"), adm),
        S("GRANT SELECT ({}) ON {} TO {}").format(cols(*COLS_USUARIO_PUBLICAS), t("usuarios"), adm),
        S("GRANT INSERT ({}) ON {} TO {}").format(
            cols("login", "nombre", "perfil", "cliente_id", "password_hash"), t("usuarios"), adm),
        S("GRANT UPDATE ({}) ON {} TO {}").format(cols("activo", "password_hash"), t("usuarios"), adm),
        # Encargado: igual que el administrador, salvo la gestión de usuarios
        S("GRANT SELECT, INSERT ON {} TO {}").format(t("clientes", "vehiculos"), enc),
        S("GRANT SELECT ON {} TO {}").format(t("ordenes_reparacion", "v_ordenes", "historial_ordenes"), enc),
        S("GRANT INSERT ({}) ON {} TO {}").format(
            cols("vehiculo_id", "fecha_entrada", "fecha_entrega", "kilometros", "descripcion"), t("ordenes_reparacion"), enc),
        S("GRANT UPDATE ({}) ON {} TO {}").format(
            cols("estado", "diagnostico", "presupuesto", "fecha_entrega", "motivo_cierre"), t("ordenes_reparacion"), enc),
        S("GRANT INSERT ON {} TO {}").format(t("historial_ordenes"), enc),
        # Cliente (usuario final): leer y SOLO cambiar el estado (aceptar/rechazar presupuesto)
        S("GRANT SELECT ON {} TO {}").format(
            t("clientes", "vehiculos", "ordenes_reparacion", "v_ordenes", "historial_ordenes"), cli),
        S("GRANT UPDATE (estado) ON {} TO {}").format(t("ordenes_reparacion"), cli),
        S("GRANT INSERT ON {} TO {}").format(t("historial_ordenes"), cli),
        # Solo lectura (docente): todo menos las contraseñas
        S("GRANT SELECT ON {} TO {}").format(
            t("clientes", "vehiculos", "ordenes_reparacion", "v_ordenes", "historial_ordenes"), lec),
        S("GRANT SELECT ({}) ON {} TO {}").format(cols(*COLS_USUARIO_PUBLICAS), t("usuarios"), lec),
        # La app puede "ponerse" cada rol de perfil, pero no hereda sus permisos sin SET ROLE
        S("GRANT {}, {}, {} TO {}").format(adm, enc, cli, app),
        S("ALTER ROLE {} NOINHERIT").format(app),
        S("ALTER ROLE {} SET search_path = taller").format(app),
    ]
    for o in ordenes:
        conn.execute(o)
    try:
        with conn.transaction():
            conn.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
    except psycopg.Error:
        pass
    rol = conn.execute("SELECT rolsuper, rolcreatedb, rolcreaterole FROM pg_roles WHERE rolname = %s",
                       (cfg_app.user,)).fetchone()
    if any(rol.values()):
        raise SystemExit(f"✘ El usuario {cfg_app.user} tiene atributos de administrador: {rol}.")
    print("  · Roles y permisos: taller_admin, taller_encargado, taller_cliente, taller_lectura.")


def cargar_datos(conn: psycopg.Connection) -> bool:
    if conn.execute("SELECT count(*) AS n FROM taller.clientes").fetchone()["n"] > 0:
        print("  · Ya hay datos: no se cargan los de prueba.")
        return False
    conn.execute("SELECT set_config('taller.carga_inicial', 'on', true), set_config('taller.usuario', 'carga_inicial', true)")
    hoy = dt.date.today()
    ids_c = [conn.execute("INSERT INTO taller.clientes (nombre, telefono, email) VALUES (%s,%s,%s) RETURNING id",
                          c).fetchone()["id"] for c in CLIENTES]
    ids_v = [conn.execute("INSERT INTO taller.vehiculos (matricula, cliente_id, marca, modelo, anio) "
                          "VALUES (%s,%s,%s,%s,%s) RETURNING id", (m, ids_c[i], ma, mo, a)).fetchone()["id"]
             for m, i, ma, mo, a in VEHICULOS]
    for iv, atras, dias, km, desc, pres, estado in ORDENES:
        entrada = hoy - dt.timedelta(days=atras)
        entrega = entrada + dt.timedelta(days=dias) if dias is not None else None
        conn.execute(
            "INSERT INTO taller.ordenes_reparacion (vehiculo_id, fecha_entrada, fecha_entrega, kilometros, "
            "descripcion, presupuesto, diagnostico, estado) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            (ids_v[iv], entrada, entrega, km, desc, pres, desc if pres is not None else None, estado))
    conn.execute("SELECT set_config('taller.carga_inicial', 'off', true)")
    print(f"  · Datos de prueba: {len(CLIENTES)} clientes, {len(VEHICULOS)} vehículos, {len(ORDENES)} órdenes.")
    return True


def crear_cuentas_prueba(conn: psycopg.Connection, restablecer: bool) -> list[tuple[str, str, str]]:
    nuevas = []
    for login_, nombre, perfil, cliente in CUENTAS_PRUEBA:
        cliente_id = None
        if cliente:
            fila = conn.execute("SELECT id FROM taller.clientes WHERE nombre = %s ORDER BY id LIMIT 1",
                                (cliente,)).fetchone()
            if not fila:
                print(f"  ⚠ No existe el cliente «{cliente}»: no se crea la cuenta {login_}.")
                continue
            cliente_id = fila["id"]
        existe = conn.execute("SELECT id FROM taller.usuarios WHERE login = %s", (login_,)).fetchone()
        if existe and not restablecer:
            continue
        password = db.generar_password()
        if existe:
            conn.execute("UPDATE taller.usuarios SET password_hash = %s, activo = true WHERE id = %s",
                         (db.hash_password(password), existe["id"]))
        else:
            conn.execute("INSERT INTO taller.usuarios (login, nombre, perfil, cliente_id, password_hash) "
                         "VALUES (%s,%s,%s,%s,%s)", (login_, nombre, perfil, cliente_id, db.hash_password(password)))
        nuevas.append((login_, perfil, password))
    total = conn.execute("SELECT count(*) AS n FROM taller.usuarios").fetchone()["n"]
    print(f"  · Cuentas de la web: {total} ({len(nuevas)} creadas o restablecidas ahora).")
    return nuevas


def crear_lector(conn: psycopg.Connection, nombre: str, password: str) -> None:
    rol = sql.Identifier(nombre)
    if conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (nombre,)).fetchone():
        conn.execute(sql.SQL("ALTER ROLE {} WITH LOGIN PASSWORD {}").format(rol, sql.Literal(password)))
    else:
        conn.execute(sql.SQL("CREATE ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE INHERIT "
                             "CONNECTION LIMIT 5 PASSWORD {} IN ROLE {}").format(
            rol, sql.Literal(password), sql.Identifier(ROL_LECTURA)))
    conn.execute(sql.SQL("GRANT {} TO {}").format(sql.Identifier(ROL_LECTURA), rol))
    conn.execute(sql.SQL("ALTER ROLE {} SET search_path = taller").format(rol))
    conn.execute(sql.SQL("ALTER ROLE {} SET default_transaction_read_only = on").format(rol))
    print(f"  · Usuario SQL de solo lectura '{nombre}' listo (miembro de {ROL_LECTURA}).")


# --------------------------------------------------------------------------
# Demostración: recorrer el proceso con la propia lógica de la app (db.py),
# para que el historial muestre cambios reales de cada perfil.
# --------------------------------------------------------------------------
def preparar_demo() -> None:
    with db.conectar() as c:
        cuentas = {f["login"]: dict(f) for f in c.execute(
            "SELECT id, login, nombre, perfil, cliente_id FROM usuarios WHERE login = ANY(%s)",
            (["encargado", "cliente.maria", "cliente.vidal"],)).fetchall()}
    enc, maria, vidal = (cuentas.get(k) for k in ("encargado", "cliente.maria", "cliente.vidal"))
    if not enc:
        print("  ⚠ Sin cuenta 'encargado': no se prepara la demostración.")
        return

    def coche_y_km(cliente_id: int) -> tuple[int, int]:
        v = db.listar_vehiculos({**enc})
        propios = [x for x in v if x["cliente_id"] == cliente_id]
        return propios[0]["id"], (propios[0]["ultimos_km"] or 10000) + 1500

    hechos = []
    if maria and not db.listar_ordenes(maria, ["presupuestada"]):
        vid, km = coche_y_km(maria["cliente_id"])
        o = db.registrar_orden(enc, {"kilometros": km, "descripcion": "DEMO: ruido al frenar y vibración"},
                               vehiculo_id=vid)
        orden = db.obtener_orden(enc, o["orden_id"])
        db.actualizar_orden(enc, o["orden_id"], orden["version"], destino="presupuestada",
                            cambios={"diagnostico": "Discos y pastillas delanteras desgastados", "presupuesto": "286.40"},
                            comentario="Presupuesto enviado por SMS")
        hechos.append(f"orden {o['orden_id']} de María en «presupuestada» (lista para aceptar/rechazar)")
    if vidal and not any(h for h in db.listar_ordenes(vidal, ["en_reparacion", "aprobada"])):
        vid, km = coche_y_km(vidal["cliente_id"])
        o = db.registrar_orden(enc, {"kilometros": km, "descripcion": "DEMO: fallo del aire acondicionado"},
                               vehiculo_id=vid)
        oid = o["orden_id"]
        v = db.obtener_orden(enc, oid)["version"]
        v = db.actualizar_orden(enc, oid, v, destino="presupuestada",
                                cambios={"diagnostico": "Fuga en el condensador", "presupuesto": "415.00"})["version"]
        v = db.actualizar_orden(vidal, oid, v, destino="aprobada", comentario="Aceptado por la flota")["version"]
        db.actualizar_orden(enc, oid, v, destino="en_reparacion", comentario="Asignado a mecánico 2")
        hechos.append(f"orden {oid} de Vidal en «en_reparacion» (historial con los 3 pasos)")
    print("  · Demostración: " + ("; ".join(hechos) if hechos else "ya preparada."))


# --------------------------------------------------------------------------
def conectar_admin(cfg_app: db.Config, admin_user: str, admin_pw: str) -> psycopg.Connection:
    cfg = db.cargar_config(usuario=admin_user, password=admin_pw)
    try:
        return psycopg.connect(**cfg.parametros(), connect_timeout=5, row_factory=db.dict_row)
    except psycopg.OperationalError as e:
        if f'database "{cfg.dbname}" does not exist' not in str(e):
            raise
    print(f"  · La base '{cfg.dbname}' no existe: creándola…")
    with psycopg.connect(**{**cfg.parametros(), "dbname": "postgres"}, connect_timeout=5, autocommit=True) as c:
        c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(cfg.dbname)))
    return psycopg.connect(**cfg.parametros(), connect_timeout=5, row_factory=db.dict_row)


def main() -> None:
    p = argparse.ArgumentParser(description="Prepara o actualiza la base de datos del Taller (v2).")
    p.add_argument("--crear-lector", metavar="LOGIN", help="usuario SQL de solo lectura para el docente")
    p.add_argument("--restablecer-pruebas", action="store_true", help="nuevas contraseñas para las cuentas de prueba")
    p.add_argument("--sin-datos", action="store_true", help="no cargar datos de prueba ni demostración")
    p.add_argument("--reiniciar", action="store_true", help="BORRAR el esquema y recrearlo (solo desarrollo)")
    p.add_argument("--admin-user", default=os.environ.get("DB_ADMIN_USER", "postgres"))
    args = p.parse_args()

    try:
        cfg_app = db.cargar_config()
    except db.ErrorTaller as e:
        sys.exit(f"✘ {e}")
    if args.reiniciar:
        if cfg_app.host.endswith(".rds.amazonaws.com"):
            sys.exit("✘ --reiniciar está desactivado contra RDS para no borrar datos reales.")
        if input("Esto BORRA todos los datos del esquema taller. Escribe 'borrar' para seguir: ") != "borrar":
            sys.exit("Cancelado.")

    print(f"Base de datos: {cfg_app.host}:{cfg_app.port}/{cfg_app.dbname} (sslmode={cfg_app.sslmode})")
    admin_user = args.admin_user
    if sys.stdin.isatty():
        admin_user = input(f"Usuario ADMINISTRADOR de la base [{admin_user}]: ").strip() or admin_user
    admin_pw = os.environ.get("DB_ADMIN_PASSWORD") or getpass.getpass(f"Contraseña de {admin_user}: ")
    lector_pw = None
    if args.crear_lector:
        lector_pw = getpass.getpass(f"Contraseña para el usuario de solo lectura '{args.crear_lector}' "
                                    "(Intro = generar una): ") if sys.stdin.isatty() else ""
        lector_pw = lector_pw or db.generar_password(16)
    if admin_user == cfg_app.user:
        sys.exit("✘ El administrador y el usuario de la aplicación deben ser distintos.")

    nuevas = []
    try:
        with conectar_admin(cfg_app, admin_user, admin_pw) as conn:
            print(f"Conectado como '{admin_user}'. Todo en una sola transacción…")
            with conn.transaction():
                aplicar_migraciones(conn, args.reiniciar)
                configurar_permisos(conn, cfg_app)
                if not args.sin_datos:
                    cargar_datos(conn)
                nuevas = crear_cuentas_prueba(conn, args.restablecer_pruebas)
                if args.crear_lector:
                    crear_lector(conn, args.crear_lector, lector_pw)
    except psycopg.OperationalError as e:
        sys.exit(f"✘ No se pudo conectar como administrador: {e}")
    except psycopg.Error as e:
        sys.exit(f"✘ Error preparando la base (no se ha aplicado nada): {e}")

    if not args.sin_datos:
        db.log_evento = lambda *a, **k: None   # sin líneas de registro durante la preparación
        try:
            preparar_demo()
        except db.ErrorTaller as e:
            print(f"  ⚠ No se pudo preparar la demostración: [{e.codigo}] {e}")

    print("\n✔ Base preparada.")
    if nuevas or lector_pw:
        print("\n" + "=" * 66)
        print(" CREDENCIALES (se muestran UNA vez). Guardadlas y enviadlas por")
        print(" canal privado. NO las pongáis en el PDF, el ZIP ni en capturas.")
        print("=" * 66)
        for login_, perfil, pw in nuevas:
            print(f"  Web  · {login_:<15} {perfil:<14} {pw}")
        if lector_pw:
            print(f"  SQL  · {args.crear_lector:<15} {'solo lectura':<14} {lector_pw}")
        print("=" * 66)


if __name__ == "__main__":
    main()
