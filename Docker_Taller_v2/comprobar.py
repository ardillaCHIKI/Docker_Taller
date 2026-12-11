"""
comprobar.py · Pruebas automáticas de la versión 2 contra la base configurada.

Usa la misma configuración y el mismo código (db.py) que la aplicación.
Cada prueba anota fecha, acción, resultado esperado, observado y OK/FALLO
(sirve para la tabla de evidencias). No muestra contraseñas.

Uso (dentro del contenedor):
    Local: docker compose --profile local run --rm app python comprobar.py
    AWS:   docker compose run --rm app python comprobar.py
Opciones:
    --markdown   imprime también una tabla Markdown para el informe
    --salud      solo comprueba la conexión (código de salida 0 = OK, 1 = INC-01)

Las pruebas de escritura crean registros identificables «PRUEBA comprobar.py
<fecha>» y un usuario «prueba.<hora>» que queda DESACTIVADO al terminar.
Nadie tiene permiso de borrado, así que quedan como evidencia.
"""
from __future__ import annotations

import argparse
import datetime as dt
import random
import sys
from unittest import mock

import psycopg

import db

RESULTADOS: list[dict] = []


def anotar(prueba: str, accion: str, esperado: str, observado: str, ok: bool) -> None:
    RESULTADOS.append({"fecha": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "prueba": prueba,
                       "accion": accion, "esperado": esperado, "observado": observado, "ok": ok})
    print(f"[{'OK   ' if ok else 'FALLO'}] {prueba} · {accion}\n         esperado: {esperado}\n"
          f"         observado: {observado}\n")


def espera_error(prueba: str, accion: str, codigo: str, funcion, *args, **kwargs) -> db.ErrorTaller | None:
    """Ejecuta algo que DEBE fallar con un código concreto."""
    try:
        funcion(*args, **kwargs)
        anotar(prueba, accion, f"Rechazo con {codigo}", "¡Se aceptó!", False)
    except db.ErrorTaller as e:
        anotar(prueba, accion, f"Rechazo con {codigo}", f"{e.codigo}: {e}", e.codigo == codigo)
        return e
    return None


def recuentos(admin: dict) -> dict:
    return db.leer(admin, lambda c: c.execute(
        "SELECT (SELECT count(*) FROM clientes) AS clientes, (SELECT count(*) FROM vehiculos) AS vehiculos, "
        "(SELECT count(*) FROM ordenes_reparacion) AS ordenes, (SELECT count(*) FROM historial_ordenes) AS historial"
    ).fetchone())


def cuenta(perfil: str, login: str) -> dict:
    with db.conectar() as c:
        fila = c.execute("SELECT id, login, nombre, perfil, cliente_id FROM usuarios WHERE login = %s AND activo",
                         (login,)).fetchone() or c.execute(
            "SELECT id, login, nombre, perfil, cliente_id FROM usuarios WHERE perfil = %s AND activo ORDER BY id LIMIT 1",
            (perfil,)).fetchone()
    if not fila:
        raise SystemExit(f"✘ No hay ninguna cuenta activa con perfil {perfil}. Ejecuta antes inicializar.py.")
    return dict(fila)


def matricula_libre(u: dict) -> str:
    existentes = {v["matricula"] for v in db.listar_vehiculos(u)}
    while True:
        m = f"{random.randint(0, 9999):04d}" + "".join(random.choices(db.LETRAS_MATRICULA, k=3))
        if m not in existentes:
            return m


# --------------------------------------------------------------------------
def p_conexion() -> bool:
    try:
        cfg = db.cargar_config()
        i = db.info_conexion()
    except db.ErrorTaller as e:
        anotar("Conexión", "Conectar con el usuario de la app", "Conexión establecida", f"{e.codigo}: {e}", False)
        return False
    es_rds = cfg.host.endswith(".rds.amazonaws.com")
    exige_tls = cfg.sslmode in ("require", "verify-ca", "verify-full")
    tls = f"TLS {i['tls_version']} ({i['tls_cifrado']})" if i["ssl"] else "sin TLS"
    anotar("Conexión y TLS", f"Conectar ({'RDS' if es_rds else 'local'}) y consultar pg_stat_ssl",
           "verify-full con TLS activo" if es_rds else ("TLS activo" if exige_tls else "Conexión correcta"),
           f"host={cfg.host} base={i['base']} usuario={i['usuario']} PostgreSQL {i['version_postgres']} · "
           f"{tls} · sslmode={cfg.sslmode} · {i['latencia_ms']} ms",
           (i["ssl"] and cfg.sslmode == "verify-full") if es_rds else (bool(i["ssl"]) if exige_tls else True))
    return True


def p_permisos_sql(app_user: str) -> None:
    with db.conectar() as c:
        q = lambda rol, obj, priv, col=None: c.execute(  # noqa: E731
            "SELECT has_column_privilege(%s, %s, %s, %s) AS p" if col else "SELECT has_table_privilege(%s, %s, %s) AS p",
            (rol, f"taller.{obj}", col, priv) if col else (rol, f"taller.{obj}", priv)).fetchone()["p"]
        comprobaciones = [
            (app_user, "usuarios", "SELECT", None, True), (app_user, "ordenes_reparacion", "SELECT", None, False),
            (app_user, "ordenes_reparacion", "INSERT", None, False),
            ("taller_admin", "usuarios", "INSERT", "login", True), ("taller_encargado", "usuarios", "INSERT", "login", False),
            ("taller_encargado", "ordenes_reparacion", "UPDATE", "estado", True),
            ("taller_cliente", "ordenes_reparacion", "UPDATE", "estado", True),
            ("taller_cliente", "ordenes_reparacion", "UPDATE", "presupuesto", False),
            ("taller_cliente", "vehiculos", "INSERT", None, False),
            ("taller_lectura", "usuarios", "SELECT", "password_hash", False),
            ("taller_admin", "historial_ordenes", "UPDATE", None, False),
            ("taller_admin", "ordenes_reparacion", "DELETE", None, False),
            ("taller_encargado", "historial_ordenes", "DELETE", None, False),
        ]
        fallos = [f"{r}.{o}{'.' + col if col else ''} {p}={q(r, o, p, col)}"
                  for r, o, p, col, esperado in comprobaciones if q(r, o, p, col) != esperado]
        attrs = c.execute("SELECT rolsuper, rolcreatedb, rolcreaterole, rolinherit FROM pg_roles WHERE rolname = %s",
                          (app_user,)).fetchone()
    anotar("Permisos SQL", f"{len(comprobaciones)} comprobaciones de has_table/column_privilege por rol",
           f"{app_user} solo lee usuarios (NOINHERIT); permisos mínimos por perfil; nadie borra ni edita el historial",
           ("todas correctas" if not fallos else "; ".join(fallos))
           + f" · {app_user}: super={attrs['rolsuper']} createrole={attrs['rolcreaterole']} inherit={attrs['rolinherit']}",
           not fallos and not attrs["rolsuper"] and not attrs["rolinherit"])


def p_codigos(admin: dict) -> None:
    tabla = {f["codigo"]: (f["tipo"], f["descripcion"]) for f in db.catalogo_codigos(admin)}
    distintos = sorted(set(tabla.items()) ^ set(db.CODIGOS.items()))
    anotar("Códigos internos", "Comparar db.CODIGOS con la tabla taller.codigos",
           "Mismos códigos en la app y en la base", "coinciden" if not distintos else f"diferencias: {distintos}",
           not distintos)


def p_login() -> None:
    espera_error("Login", "Contraseña incorrecta para 'admin'", "INC-07", db.login, "admin", "contraseña-mala")


def p_flujo(admin: dict, enc: dict, maria: dict | None) -> None:
    ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    hoy = dt.date.today()
    matricula = matricula_libre(enc)
    antes = recuentos(admin)

    # 1 · Alta (cliente + vehículo + orden en una transacción)
    r = db.registrar_orden(enc, {"kilometros": 50000, "descripcion": "PRUEBA: revisión general", "fecha_entrada": hoy},
                           vehiculo_nuevo={"matricula": matricula, "marca": "Prueba", "modelo": "Comprobación", "anio": 2020},
                           cliente_nuevo={"nombre": f"PRUEBA comprobar.py {ts}", "telefono": "600000000"})
    oid = r["orden_id"]
    despues = recuentos(admin)
    o = db.obtener_orden(enc, oid)
    anotar("Registro", f"Encargado da de alta cliente + vehículo {db.formatear_matricula(matricula)} + orden",
           "1 cliente, 1 vehículo, 1 orden y 1 fila de historial; estado «recibida»",
           f"orden {oid} en «{o['estado']}» · recuentos {antes} → {despues}",
           o["estado"] == "recibida" and all(despues[k] == antes[k] + 1 for k in antes))

    # 2 · Información incompleta
    espera_error("Información incompleta", "Enviar presupuesto sin diagnóstico ni importe", "INF-02",
                 db.actualizar_orden, enc, oid, o["version"], destino="presupuestada")

    # 3 · Presupuestar
    v = db.actualizar_orden(enc, oid, o["version"], destino="presupuestada",
                            cambios={"diagnostico": "Cambio de aceite y filtros", "presupuesto": "180.50"},
                            comentario="comprobar.py")["version"]

    # 4 · Cuenta de usuario final para ese cliente (administrador)
    login_cli = f"prueba.{dt.datetime.now():%H%M%S}"
    pw = db.generar_password()
    db.crear_usuario(admin, {"login": login_cli, "nombre": f"PRUEBA cliente {ts}", "perfil": "usuario_final",
                             "cliente_id": r["cliente_id"], "password": pw})
    cli = db.login(login_cli, pw)
    anotar("Login y perfiles", f"Administrador crea '{login_cli}' (usuario final) y se inicia sesión",
           "Login correcto con perfil usuario_final", f"perfil={cli['perfil']} cliente_id={cli['cliente_id']}",
           cli["perfil"] == "usuario_final" and cli["cliente_id"] == r["cliente_id"])

    # 5 · Perfil no autorizado (comprobación de la app)
    espera_error("Perfil no autorizado (app)", "Usuario final intenta registrar una orden", "INC-02",
                 db.registrar_orden, cli, {"kilometros": 1, "descripcion": "no debería"}, vehiculo_id=1)
    espera_error("Perfil no autorizado (app)", "Encargado intenta crear un usuario", "INC-02",
                 db.crear_usuario, enc, {"login": "nadie", "nombre": "Nadie", "perfil": "encargado", "password": "x" * 9})
    espera_error("Perfil no autorizado (app)", "Encargado intenta aceptar el presupuesto en lugar del cliente",
                 "INC-02", db.actualizar_orden, enc, oid, v, destino="aprobada")
    if maria:
        espera_error("Perfil no autorizado (app)", "Otra clienta intenta ver/aceptar esta orden", "INF-01",
                     db.actualizar_orden, maria, oid, v, destino="aprobada")

    # 6 · El cliente acepta; el encargado repara y entrega
    v = db.actualizar_orden(cli, oid, v, destino="aprobada", comentario="Acepto")["version"]
    v = db.actualizar_orden(enc, oid, v, destino="en_reparacion")["version"]
    v = db.actualizar_orden(enc, oid, v, destino="terminada")["version"]
    fin = db.actualizar_orden(enc, oid, v, destino="entregada", comentario="Entregado en mano")
    anotar("Finalización", "Encargado entrega el coche reparado", "Código FIN-01, estado «entregada»",
           f"{fin['codigo']}, estado «{fin['estado']}»", fin["codigo"] == "FIN-01" and fin["estado"] == "entregada")

    # 7 · Historial desde otra sesión (cada llamada abre una conexión nueva)
    h = db.historial(admin, oid)
    resumen = " → ".join(f"{x['estado_nuevo']}[{x['usuario']}/{x['perfil']}/{x['codigo']}]" for x in h)
    estado_actual = db.obtener_orden(admin, oid)["estado"]
    esperados = ["recibida", "presupuestada", "aprobada", "en_reparacion", "terminada", "entregada"]
    perfiles_ok = [x["perfil"] for x in h] == ["encargado", "encargado", "usuario_final", "encargado", "encargado", "encargado"]
    anotar("Historial", f"Consultar el historial de la orden {oid} desde otra sesión (administrador)",
           "6 filas cronológicas con usuario, perfil y código; el último estado = estado actual",
           f"{len(h)} filas: {resumen} · estado actual «{estado_actual}»",
           [x["estado_nuevo"] for x in h] == esperados and perfiles_ok and h[-1]["estado_nuevo"] == estado_actual
           and all(h[i]["fecha"] <= h[i + 1]["fecha"] for i in range(len(h) - 1)))
    cambios = h[1]["cambios"]
    anotar("Historial", "Qué cambió al presupuestar", "diagnóstico y presupuesto con valor anterior y nuevo",
           str({k: v for k, v in cambios.items() if k != "estado"}),
           cambios.get("presupuesto") == [None, 180.5] and "diagnostico" in cambios)

    # 8 · Orden cerrada
    espera_error("Reglas de estado", "Modificar una orden ya entregada", "INC-03",
                 db.actualizar_orden, enc, oid, fin["version"], cambios={"fecha_entrega": hoy})

    # 9 · Duplicado sin escritura parcial
    antes = recuentos(admin)
    espera_error("Unicidad", f"Alta con cliente nuevo y matrícula repetida {db.formatear_matricula(matricula)}",
                 "INC-05", db.registrar_orden, enc, {"kilometros": 1, "descripcion": "duplicado"},
                 vehiculo_nuevo={"matricula": matricula.lower(), "marca": "Otra", "modelo": "X", "anio": 2010},
                 cliente_nuevo={"nombre": "PRUEBA duplicado", "telefono": "611111111"})
    anotar("Unicidad", "Recuentos tras el rechazo", "Sin cambios (no queda el cliente suelto)",
           f"{antes} → {recuentos(admin)}", recuentos(admin) == antes)

    # 10 · Reglas aplicadas por la BASE DE DATOS (saltándose la app) ---------
    o2 = db.registrar_orden(enc, {"kilometros": 50100, "descripcion": "PRUEBA: reglas en la base"},
                            vehiculo_id=_vehiculo_de(enc, oid))["orden_id"]

    def sql_directo(usuario, sentencia, params=()):
        return db.ejecutar(usuario, lambda c: c.execute(sentencia, params))

    espera_error("Reglas de estado (BD)", "UPDATE directo recibida → terminada (encargado)", "INC-03",
                 sql_directo, enc, "UPDATE ordenes_reparacion SET estado = 'terminada' WHERE id = %s", (o2,))
    espera_error("Perfil no autorizado (BD)", "INSERT directo en vehiculos con el rol del usuario final", "INC-02",
                 sql_directo, cli, "INSERT INTO vehiculos (matricula, cliente_id, marca, modelo, anio) "
                                   "VALUES ('0000BBB', 1, 'X', 'Y', 2000)")
    espera_error("Perfil no autorizado (BD)", "UPDATE directo del presupuesto con el rol del usuario final", "INC-02",
                 sql_directo, cli, "UPDATE ordenes_reparacion SET presupuesto = 1 WHERE id = %s", (o2,))
    espera_error("Perfil no autorizado (BD)", "DELETE directo en historial (administrador)", "INC-02",
                 sql_directo, admin, "DELETE FROM historial_ordenes WHERE orden_id = %s", (o2,))
    v2 = db.obtener_orden(enc, o2)["version"]
    v2 = db.actualizar_orden(enc, o2, v2, destino="presupuestada",
                             cambios={"diagnostico": "Prueba de reglas", "presupuesto": "10"})["version"]
    espera_error("Perfil no autorizado (BD)", "UPDATE directo presupuestada → cancelada con rol encargado "
                 "(solo administrador)", "INC-02", sql_directo, enc,
                 "UPDATE ordenes_reparacion SET estado = 'cancelada', motivo_cierre = 'x' WHERE id = %s", (o2,))
    if maria:
        espera_error("Perfil no autorizado (BD)", "UPDATE directo: otra clienta acepta un presupuesto ajeno",
                     "INC-02", sql_directo, maria, "UPDATE ordenes_reparacion SET estado = 'aprobada' WHERE id = %s", (o2,))
    espera_error("Información incompleta (BD)", "Administrador cancela sin motivo (UPDATE directo)", "INF-02",
                 sql_directo, admin, "UPDATE ordenes_reparacion SET estado = 'cancelada' WHERE id = %s", (o2,))

    # 11 · Atomicidad: cambio + historial se deshacen juntos
    antes_o = db.obtener_orden(admin, o2)
    antes_h = len(db.historial(admin, o2))

    def falla_despues_de_actualizar(c):
        c.execute("UPDATE ordenes_reparacion SET fecha_entrega = current_date + 7 WHERE id = %s", (o2,))
        raise db.ErrorTaller("fallo provocado después del UPDATE")

    try:
        db.ejecutar(enc, falla_despues_de_actualizar)
    except db.ErrorTaller:
        pass
    despues_o = db.obtener_orden(admin, o2)
    despues_h = len(db.historial(admin, o2))
    anotar("Integridad transaccional", "UPDATE que escribe historial y luego falla en la misma transacción",
           "Ni la orden ni el historial cambian (rollback completo)",
           f"versión {antes_o['version']} → {despues_o['version']}; filas de historial {antes_h} → {despues_h}",
           antes_o["version"] == despues_o["version"] and antes_h == despues_h)

    # 12 · Conflicto entre sesiones (bloqueo optimista)
    db.actualizar_orden(admin, o2, v2, cambios={"fecha_entrega": hoy}, comentario="sesión A")
    espera_error("Concurrencia", "Sesión B guarda con la versión antigua de la orden", "INC-04",
                 db.actualizar_orden, enc, o2, v2, cambios={"fecha_entrega": hoy + dt.timedelta(days=1)})
    v2 = db.obtener_orden(admin, o2)["version"]
    fin2 = db.actualizar_orden(admin, o2, v2, destino="cancelada", cambios={"motivo_cierre": "Prueba de cancelación"})
    anotar("Finalización", "Administrador cancela la orden con motivo", "Código FIN-03",
           f"{fin2['codigo']}, estado «{fin2['estado']}»", fin2["codigo"] == "FIN-03")

    # 13 · Pérdida de conexión
    antes = recuentos(admin)
    cfg_caida = db.Config(**{**db.cargar_config().__dict__, "host": "127.0.0.1", "port": 1})
    try:
        db.ejecutar(enc, lambda c: c.execute("SELECT 1"), cfg=cfg_caida)
        anotar("Pérdida de conexión", "Operar con la base inaccesible", "INC-01", "¡Funcionó!", False)
    except db.ErrorTaller as e:
        anotar("Pérdida de conexión", "Operar con la base inaccesible (puerto cerrado)",
               "INC-01 y nada guardado", f"{e.codigo}: {e} · recuentos iguales: {recuentos(admin) == antes}",
               e.codigo == "INC-01" and recuentos(admin) == antes)

    with mock.patch.object(psycopg.Connection, "commit", side_effect=psycopg.OperationalError("conexión perdida")):
        try:
            db.registrar_orden(enc, {"kilometros": 50200, "descripcion": "PRUEBA: caída al confirmar"},
                               vehiculo_id=_vehiculo_de(enc, oid))
            e6 = None
        except db.ErrorTaller as e:
            e6 = e
    verificada = db.verificar_operacion(admin, e6.operacion_id) if e6 and e6.operacion_id else "?"
    anotar("Pérdida de conexión", "La conexión cae justo al confirmar (simulado) y luego se verifica",
           "INC-06 con identificador de operación; al verificar: no se guardó",
           f"{e6.codigo if e6 else 'sin error'} · operación {e6.operacion_id if e6 else '-'} · "
           f"verificación: {'no se guardó' if verificada is None else verificada}",
           bool(e6) and e6.codigo == "INC-06" and verificada is None)

    db.modificar_usuario(admin, cli["id"], activo=False)


def _vehiculo_de(u: dict, orden_id: int) -> int:
    return db.leer(u, lambda c: c.execute("SELECT vehiculo_id FROM ordenes_reparacion WHERE id = %s",
                                          (orden_id,)).fetchone()["vehiculo_id"])


# --------------------------------------------------------------------------
def imprimir_markdown() -> None:
    print("| Fecha | Prueba | Acción | Resultado esperado | Resultado observado | Estado |")
    print("|---|---|---|---|---|---|")
    for r in RESULTADOS:
        celdas = [r["fecha"], r["prueba"], r["accion"], r["esperado"], r["observado"], "OK" if r["ok"] else "FALLO"]
        print("| " + " | ".join(str(c).replace("|", "\\|") for c in celdas) + " |")


def main() -> None:
    p = argparse.ArgumentParser(description="Comprobaciones del Taller mecánico (v2).")
    p.add_argument("--markdown", action="store_true")
    p.add_argument("--salud", action="store_true", help="solo conexión: sale con 0 si hay base y 1 si no")
    args = p.parse_args()

    if args.salud:
        try:
            i = db.info_conexion()
            print(f"SALUD OK · base {i['base']} en {i['host']} · {i['latencia_ms']} ms · TLS={'sí' if i['ssl'] else 'no'}")
            sys.exit(0)
        except db.ErrorTaller as e:
            print(f"SALUD {e.codigo} · {e}")
            sys.exit(1)

    print(f"=== Comprobaciones Taller mecánico v{db.VERSION_APP} ===\n")
    if p_conexion():
        try:
            admin = cuenta("administrador", "admin")
            enc = cuenta("encargado", "encargado")
            try:
                maria = cuenta("usuario_final", "cliente.maria")
            except SystemExit:
                maria = None
            p_permisos_sql(db.cargar_config().user)
            p_codigos(admin)
            p_login()
            p_flujo(admin, enc, maria)
        except psycopg.errors.UndefinedTable:
            anotar("Esquema", "Buscar las tablas", "Tablas de la versión 2", "No existen: ejecuta inicializar.py", False)
        except db.ErrorTaller as e:
            anotar("Ejecución", "Pruebas", "Sin errores inesperados", f"{e.codigo}: {e}", False)
    fallos = sum(not r["ok"] for r in RESULTADOS)
    print(f"=== {len(RESULTADOS) - fallos}/{len(RESULTADOS)} pruebas OK ===")
    if args.markdown:
        print()
        imprimir_markdown()
    sys.exit(1 if fallos else 0)


if __name__ == "__main__":
    main()
