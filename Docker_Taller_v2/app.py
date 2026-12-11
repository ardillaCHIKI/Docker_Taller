"""
app.py · Interfaz web del Taller mecánico (versión 2, Streamlit).

  · Página de ingreso con cuentas de prueba (datos ficticios).
  · Tres pestañas: Consulta, Registro e Historial, adaptadas al perfil:
      administrador → todo + gestión de usuarios
      encargado     → registrar órdenes y moverlas por el proceso
      usuario final → ver sus coches y aceptar/rechazar presupuestos
  · Cada resultado muestra su código interno (OK, INF, FIN, INC).
  · Si se pierde la conexión con la base, la app lo dice y NO confirma nada
    que no se haya guardado; las operaciones dudosas quedan pendientes de verificar.

Toda la lógica de datos y de permisos está en db.py: esta capa solo es interfaz.
"""
from __future__ import annotations

import datetime as dt

import streamlit as st

import db

st.set_page_config(page_title="Taller · Órdenes de reparación", page_icon="🔧", layout="wide")

ICONO = {"recibida": "📥", "presupuestada": "💶", "aprobada": "👍", "rechazada": "👎",
         "en_reparacion": "🔧", "terminada": "✅", "entregada": "🏁", "cancelada": "⛔"}
NOMBRE = {"recibida": "Recibida", "presupuestada": "Presupuestada", "aprobada": "Aprobada",
          "rechazada": "Rechazada", "en_reparacion": "En reparación", "terminada": "Terminada",
          "entregada": "Entregada", "cancelada": "Cancelada"}
FINALES = ("entregada", "cancelada")
ACCION = {"creacion": "Creación", "cambio_estado": "Cambio de estado",
          "modificacion": "Modificación de datos", "importacion": "Importación (v1)"}
CAMPO = {"diagnostico": "Diagnóstico", "presupuesto": "Presupuesto", "fecha_entrega": "Entrega prevista",
         "motivo_cierre": "Motivo de cierre", "kilometros": "Km", "descripcion": "Avería"}

ss = st.session_state
ss.setdefault("usuario", None)
ss.setdefault("pendientes", [])      # operaciones con resultado desconocido (INC-06)
ss.setdefault("orden_sel", None)     # orden elegida, compartida entre pestañas
ss.setdefault("versiones", {})       # versión de cada orden al abrir su formulario


# --------------------------------------------------------------------------
# Utilidades de presentación
# --------------------------------------------------------------------------
def etiqueta_estado(e: str) -> str:
    return f"{ICONO.get(e, '')} {NOMBRE.get(e, e)}"


def fecha(d) -> str:
    if d is None:
        return "—"
    if isinstance(d, dt.datetime):
        return f"{d:%d/%m/%Y %H:%M:%S}"
    return f"{d:%d/%m/%Y}"


def euros(x) -> str:
    return "—" if x is None else f"{x:,.2f} €".replace(",", "X").replace(".", ",").replace("X", ".")


def resultado_ok(codigo: str, texto: str) -> None:
    tipo, desc = db.CODIGOS[codigo]
    (st.success if tipo == "correcta" else st.info)(f"**{codigo}** · {desc}  \n{texto}", icon="✔️")


def resultado_error(e: db.ErrorTaller, que: str = "", orden_id: int | None = None) -> None:
    """Muestra el error con su código. Nunca dice «guardado» si no lo está."""
    detalle = "\n".join(f"- {x}" for x in e.errores) if len(e.errores) > 1 else str(e)
    texto = f"**{e.codigo}** · {e.descripcion}  \n{detalle}"
    if isinstance(e, db.ErrorResultadoDesconocido):
        ss.pendientes.append({"operacion_id": e.operacion_id, "que": que, "orden_id": orden_id,
                              "hora": dt.datetime.now().strftime("%H:%M:%S")})
        st.warning(texto + "  \nLa operación ha quedado en **Operaciones pendientes de verificar** (barra lateral).",
                   icon="⚠️")
    elif e.codigo.startswith("INF"):
        st.warning(texto, icon="📝")
    else:
        st.error(texto, icon="⛔")


def formatear_cambios(cambios: dict) -> str:
    partes = []
    for campo, (antes, despues) in (cambios or {}).items():
        if campo == "estado":
            continue
        if campo == "presupuesto":
            antes, despues = (euros(v) if v is not None else "—" for v in (antes, despues))
        partes.append(f"{CAMPO.get(campo, campo)}: {antes if antes is not None else '—'} → "
                      f"{despues if despues is not None else '—'}")
    return "; ".join(partes)


# --------------------------------------------------------------------------
# Página de ingreso
# --------------------------------------------------------------------------
def pagina_ingreso() -> None:
    _, centro, _ = st.columns([1, 1.3, 1])
    with centro:
        st.title("🔧 Taller mecánico")
        st.caption(f"Gestión de órdenes de reparación · versión {db.VERSION_APP}")
        st.info("Entorno de **pruebas**: todos los clientes, vehículos y órdenes son **ficticios**.", icon="🧪")
        with st.form("login"):
            usuario = st.text_input("Usuario", placeholder="p. ej. encargado")
            password = st.text_input("Contraseña", type="password")
            entrar = st.form_submit_button("Entrar", type="primary", width="stretch")
        if entrar:
            try:
                ss.usuario = db.login(usuario, password)
                st.rerun()
            except db.ErrorTaller as e:
                resultado_error(e)
        with st.expander("Cuentas de prueba y perfiles"):
            try:
                cuentas = db.cuentas_de_prueba()
                st.dataframe([{"Usuario": c["login"], "Nombre": c["nombre"], "Perfil": db.PERFILES[c["perfil"]]}
                              for c in cuentas], hide_index=True)
                st.caption("Las contraseñas se entregan por un canal privado.")
            except db.ErrorTaller as e:
                resultado_error(e)


# --------------------------------------------------------------------------
# Barra lateral
# --------------------------------------------------------------------------
def barra_lateral(u: dict) -> None:
    with st.sidebar:
        st.markdown(f"### 👤 {u['nombre']}")
        st.markdown(f"`{u['login']}` · **{db.PERFILES[u['perfil']]}**")
        if st.button("Cerrar sesión", width="stretch"):
            db.log_evento("OK-01", u, detalle="cierre de sesión")
            for k in ("usuario", "orden_sel", "versiones", "pendientes"):
                ss.pop(k, None)
            st.rerun()

        if ss.pendientes:
            st.divider()
            st.markdown("#### ⚠️ Operaciones pendientes de verificar")
            for i, p in enumerate(list(ss.pendientes)):
                st.caption(f"{p['hora']} · {p['que']}" + (f" (orden {p['orden_id']})" if p["orden_id"] else ""))
                if st.button("Verificar", key=f"verif_{p['operacion_id']}", width="stretch"):
                    try:
                        fila = db.verificar_operacion(u, p["operacion_id"])
                        ss.pendientes.pop(i)
                        if fila:
                            st.success(f"Sí se guardó: orden {fila['orden_id']}, {fila['codigo']}, {fecha(fila['fecha'])}.")
                        else:
                            st.info("No llegó a guardarse. Puedes repetir la operación.")
                    except db.ErrorTaller as e:
                        st.error(f"{e.codigo}: sigue sin haber conexión. Vuelve a intentarlo más tarde.")

        st.divider()
        with st.expander("🔌 Conexión con la base de datos", expanded=u["perfil"] != "usuario_final"):
            try:
                i = db.info_conexion()
                st.markdown(f"**Host:** `{i['host']}`  \n**Base:** `{i['base']}`  \n"
                            f"**Usuario SQL:** `{i['usuario']}`  \n**PostgreSQL:** {i['version_postgres']}  \n"
                            f"**Respuesta:** {i['latencia_ms']} ms")
                if i["ssl"]:
                    st.success(f"🔒 TLS {i['tls_version']} · sslmode `{i['sslmode']}`")
                else:
                    st.warning(f"🔓 Sin TLS (sslmode `{i['sslmode']}`): solo desarrollo local.")
            except db.ErrorTaller as e:
                st.error(f"**{e.codigo}** · {e.descripcion}")
        st.caption(f"Versión {db.VERSION_APP} · {dt.datetime.now():%d/%m/%Y %H:%M:%S}")


# --------------------------------------------------------------------------
# Pestaña Consulta
# --------------------------------------------------------------------------
def tabla_ordenes(filas: list[dict], clave: str, seleccionable: bool = True) -> None:
    datos = [{"Orden": f["id"], "Estado": etiqueta_estado(f["estado"]),
              "Matrícula": db.formatear_matricula(f["matricula"]), "Vehículo": f"{f['marca']} {f['modelo']}",
              "Cliente": f["cliente"], "Entrada": fecha(f["fecha_entrada"]),
              "Entrega prevista": fecha(f["fecha_entrega"]), "Presupuesto": euros(f["presupuesto"]),
              "Avería": f["descripcion"], "Último cambio": fecha(f["actualizado_en"])} for f in filas]
    if not datos:
        st.info("No hay órdenes con estos filtros.")
        return
    ev = st.dataframe(datos, hide_index=True, key=clave,
                      on_select="rerun" if seleccionable else "ignore", selection_mode="single-row")
    if seleccionable and ev and ev.selection.rows:
        ss.orden_sel = datos[ev.selection.rows[0]]["Orden"]
        st.caption(f"Orden **{ss.orden_sel}** seleccionada: ábrela en **Registro** o **Historial**.")


def pestana_consulta(u: dict) -> None:
    if u["perfil"] == "usuario_final":
        st.subheader("Mis vehículos")
        st.dataframe([{"Matrícula": db.formatear_matricula(v["matricula"]), "Vehículo": f"{v['marca']} {v['modelo']}",
                       "Año": v["anio"], "Órdenes": v["ordenes"]} for v in db.listar_vehiculos(u)], hide_index=True)
        st.subheader("Mis órdenes de reparación")
        tabla_ordenes(db.listar_ordenes(u), "tabla_cliente")
        return

    st.subheader("Órdenes de reparación")
    c1, c2 = st.columns([1, 2])
    texto = c1.text_input("Buscar", placeholder="Matrícula, cliente o avería", key="buscar")
    activos = [e for e in NOMBRE if e not in FINALES]
    filtro = c2.multiselect("Estados", list(NOMBRE), default=activos, format_func=etiqueta_estado, key="filtro_estados")
    tabla_ordenes(db.listar_ordenes(u, filtro or None, texto), "tabla_staff")


# --------------------------------------------------------------------------
# Pestaña Registro
# --------------------------------------------------------------------------
def form_nueva_orden(u: dict) -> None:
    modo = st.radio("Vehículo", ["Ya registrado", "Vehículo nuevo"], horizontal=True, key="modo_vehiculo")
    vehiculo_id = vehiculo_nuevo = cliente_id = cliente_nuevo = None
    ultimos_km = 0
    if modo == "Ya registrado":
        vehiculos = db.listar_vehiculos(u)
        por_id = {v["id"]: v for v in vehiculos}
        vehiculo_id = st.selectbox("Vehículo", list(por_id), key="nueva_vehiculo", format_func=lambda i: (
            f"{db.formatear_matricula(por_id[i]['matricula'])} · {por_id[i]['marca']} {por_id[i]['modelo']} · "
            f"{por_id[i]['cliente']}"))
        ultimos_km = (por_id.get(vehiculo_id) or {}).get("ultimos_km") or 0
    else:
        tipo_cliente = st.radio("Cliente", ["Cliente existente", "Cliente nuevo"], horizontal=True, key="modo_cliente")
        if tipo_cliente == "Cliente existente":
            clientes = db.listar_clientes(u)
            cliente_id = st.selectbox("Cliente", [c["id"] for c in clientes], key="nueva_cliente",
                                      format_func=lambda i: next(f"{c['nombre']} · {c['telefono']}" for c in clientes
                                                                 if c["id"] == i))

    with st.form("form_nueva_orden"):
        if modo == "Vehículo nuevo":
            if cliente_id is None:
                st.markdown("**Cliente nuevo**")
                a, b, c = st.columns(3)
                cliente_nuevo = {"nombre": a.text_input("Nombre y apellidos *"),
                                 "telefono": b.text_input("Teléfono *", placeholder="612345678"),
                                 "email": c.text_input("Email", placeholder="opcional")}
            st.markdown("**Vehículo**")
            a, b, c, d = st.columns(4)
            vehiculo_nuevo = {"matricula": a.text_input("Matrícula *", placeholder="1234 BCD"),
                              "marca": b.text_input("Marca *"), "modelo": c.text_input("Modelo *"),
                              "anio": d.number_input("Año *", value=dt.date.today().year, step=1)}
        st.markdown("**Orden de entrada**")
        a, b, c = st.columns(3)
        orden = {"kilometros": a.number_input("Kilómetros *", value=int(ultimos_km), step=1),
                 "fecha_entrada": b.date_input("Fecha de entrada", value=dt.date.today(), format="DD/MM/YYYY"),
                 "fecha_entrega": c.date_input("Entrega prevista", value=None, format="DD/MM/YYYY"),
                 "descripcion": st.text_area("Avería o trabajo pedido *", max_chars=500)}
        if st.form_submit_button("💾 Registrar orden", type="primary"):
            try:
                r = db.registrar_orden(u, orden, vehiculo_id=vehiculo_id if modo == "Ya registrado" else None,
                                       vehiculo_nuevo=vehiculo_nuevo, cliente_id=cliente_id, cliente_nuevo=cliente_nuevo)
                ss.orden_sel = r["orden_id"]
                resultado_ok("OK-01", f"Orden nº **{r['orden_id']}** registrada en estado 📥 Recibida.")
            except db.ErrorTaller as e:
                resultado_error(e, "Registrar orden")


def form_actualizar_orden(u: dict) -> None:
    abiertas = db.listar_ordenes(u, [e for e in NOMBRE if e not in FINALES])
    if not abiertas:
        st.info("No hay órdenes abiertas.")
        return
    por_id = {o["id"]: o for o in abiertas}
    ids = list(por_id)
    defecto = ids.index(ss.orden_sel) if ss.orden_sel in por_id else 0
    oid = st.selectbox("Orden", ids, index=defecto, key="act_orden", format_func=lambda i: (
        f"Nº {i} · {etiqueta_estado(por_id[i]['estado'])} · {db.formatear_matricula(por_id[i]['matricula'])} · "
        f"{por_id[i]['cliente']}"))
    ss.orden_sel = oid
    o = por_id[oid]
    # Versión con la que se abrió el formulario: si otra sesión cambia la orden
    # entretanto, al guardar se detecta (INC-04) y no se sobrescribe nada.
    recargar = st.button("🔄 Recargar la orden", key=f"recargar_{oid}")
    if oid not in ss.versiones or recargar:
        ss.versiones[oid] = o["version"]
    version = ss.versiones[oid]
    if version != o["version"]:
        st.warning(f"Esta orden ha cambiado en otra sesión desde que la abriste (versión {version} → "
                   f"{o['version']}). Revisa el Historial y pulsa **Recargar la orden** antes de guardar.", icon="🔁")

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Estado", etiqueta_estado(o["estado"]))
    c2.metric("Presupuesto", euros(o["presupuesto"]))
    c3.metric("Km de entrada", f"{o['kilometros']:,}".replace(",", "."))
    c4.metric("Versión", version)
    st.caption(f"**Avería:** {o['descripcion']}" + (f"  \n**Diagnóstico:** {o['diagnostico']}" if o["diagnostico"] else ""))

    posibles = db.transiciones_posibles(u, o["estado"])
    opciones = {"": "Solo guardar cambios de datos (sin cambiar de estado)"} | {
        t["destino"]: f"{t['accion']} → {etiqueta_estado(t['destino'])}" for t in posibles}
    if not posibles:
        st.info(f"Desde «{NOMBRE[o['estado']]}» tu perfil no puede cambiar el estado "
                f"(p. ej. hay que esperar la respuesta del cliente).")

    with st.form(f"form_act_{oid}"):
        destino = st.selectbox("Acción", list(opciones), format_func=opciones.get)
        editable = o["estado"] == "recibida"
        a, b = st.columns([3, 1])
        diagnostico = a.text_input("Diagnóstico", value=o["diagnostico"] or "", disabled=not editable,
                                   help="Se fija al enviar el presupuesto; después ya no cambia.")
        presupuesto = b.number_input("Presupuesto (€)", value=float(o["presupuesto"]) if o["presupuesto"] is not None
                                     else None, step=10.0, format="%.2f", disabled=not editable)
        a, b = st.columns(2)
        entrega = a.date_input("Entrega prevista", value=o["fecha_entrega"], format="DD/MM/YYYY")
        motivo = b.text_input("Motivo de cancelación", value=o["motivo_cierre"] or "",
                              help="Obligatorio solo para cancelar.")
        comentario = st.text_input("Comentario para el historial", placeholder="opcional")
        if st.form_submit_button("💾 Guardar", type="primary"):
            cambios = {}
            if editable and (diagnostico or None) != o["diagnostico"]:
                cambios["diagnostico"] = diagnostico
            if editable and presupuesto != (float(o["presupuesto"]) if o["presupuesto"] is not None else None):
                cambios["presupuesto"] = presupuesto
            if entrega != o["fecha_entrega"]:
                cambios["fecha_entrega"] = entrega
            if destino == "cancelada" and motivo:
                cambios["motivo_cierre"] = motivo
            try:
                r = db.actualizar_orden(u, oid, version, destino=destino or None, cambios=cambios,
                                        comentario=comentario)
                ss.versiones[oid] = r["version"]
                resultado_ok(r["codigo"], f"Orden nº **{oid}** → {etiqueta_estado(r['estado'])} (versión {r['version']}).")
            except db.ErrorTaller as e:
                resultado_error(e, f"Actualizar orden {oid}", oid)


def form_usuarios(u: dict) -> None:
    usuarios = db.listar_usuarios(u)
    st.dataframe([{"Id": x["id"], "Usuario": x["login"], "Nombre": x["nombre"], "Perfil": db.PERFILES[x["perfil"]],
                   "Cliente": x["cliente"] or "—", "Activo": "Sí" if x["activo"] else "No"} for x in usuarios],
                 hide_index=True)
    c1, c2 = st.columns(2)
    with c1, st.form("form_nuevo_usuario"):
        st.markdown("**Nuevo usuario**")
        login_ = st.text_input("Usuario (minúsculas)")
        nombre = st.text_input("Nombre")
        perfil = st.selectbox("Perfil", list(db.PERFILES), format_func=db.PERFILES.get)
        clientes = db.listar_clientes(u)
        cliente_id = st.selectbox("Cliente (solo para usuario final)", [None] + [c["id"] for c in clientes],
                                  format_func=lambda i: "—" if i is None else next(c["nombre"] for c in clientes if c["id"] == i))
        password = st.text_input("Contraseña inicial (mín. 8)", type="password")
        if st.form_submit_button("Crear usuario"):
            try:
                db.crear_usuario(u, {"login": login_, "nombre": nombre, "perfil": perfil,
                                     "cliente_id": cliente_id, "password": password})
                resultado_ok("OK-04", f"Usuario **{login_}** creado. Comunica la contraseña por un canal privado.")
            except db.ErrorTaller as e:
                resultado_error(e, "Crear usuario")
    with c2, st.form("form_mod_usuario"):
        st.markdown("**Activar, desactivar o cambiar contraseña**")
        uid = st.selectbox("Usuario", [x["id"] for x in usuarios],
                           format_func=lambda i: next(f"{x['login']} ({'activo' if x['activo'] else 'inactivo'})"
                                                      for x in usuarios if x["id"] == i))
        accion = st.radio("Acción", ["Desactivar", "Activar", "Nueva contraseña"], horizontal=True)
        nueva = st.text_input("Nueva contraseña", type="password")
        if st.form_submit_button("Aplicar"):
            try:
                if accion == "Nueva contraseña":
                    db.modificar_usuario(u, uid, password=nueva)
                else:
                    db.modificar_usuario(u, uid, activo=accion == "Activar")
                resultado_ok("OK-04", "Usuario actualizado.")
            except db.ErrorTaller as e:
                resultado_error(e, "Modificar usuario")


def responder_presupuestos(u: dict) -> None:
    pendientes = db.listar_ordenes(u, ["presupuestada"])
    if not pendientes:
        st.info("No tienes presupuestos pendientes de respuesta.")
        return
    for o in pendientes:
        with st.container(border=True):
            st.markdown(f"#### Orden nº {o['id']} · {db.formatear_matricula(o['matricula'])} · {o['marca']} {o['modelo']}")
            st.markdown(f"**Avería:** {o['descripcion']}  \n**Diagnóstico:** {o['diagnostico']}  \n"
                        f"**Presupuesto:** {euros(o['presupuesto'])}")
            ss.versiones.setdefault(o["id"], o["version"])
            with st.form(f"resp_{o['id']}"):
                decision = st.radio("Tu respuesta", ["Acepto el presupuesto", "No acepto el presupuesto"], horizontal=True)
                comentario = st.text_input("Comentario (opcional)")
                if st.form_submit_button("Enviar respuesta", type="primary"):
                    destino = "aprobada" if decision.startswith("Acepto") else "rechazada"
                    try:
                        r = db.actualizar_orden(u, o["id"], ss.versiones[o["id"]], destino=destino, comentario=comentario)
                        ss.versiones[o["id"]] = r["version"]
                        resultado_ok(r["codigo"], f"Respuesta registrada: orden nº {o['id']} → {etiqueta_estado(r['estado'])}.")
                    except db.ErrorTaller as e:
                        resultado_error(e, f"Responder presupuesto {o['id']}", o["id"])


def pestana_registro(u: dict) -> None:
    if u["perfil"] == "usuario_final":
        st.subheader("Responder presupuestos")
        responder_presupuestos(u)
        return
    secciones = ["Nueva orden", "Actualizar orden"] + (["Usuarios"] if u["perfil"] == "administrador" else [])
    seccion = st.radio("¿Qué quieres hacer?", secciones, horizontal=True, key="seccion_registro")
    if seccion == "Nueva orden":
        form_nueva_orden(u)
    elif seccion == "Actualizar orden":
        form_actualizar_orden(u)
    else:
        form_usuarios(u)


# --------------------------------------------------------------------------
# Pestaña Historial
# --------------------------------------------------------------------------
def pestana_historial(u: dict) -> None:
    ordenes = db.listar_ordenes(u, limite=500)
    if not ordenes:
        st.info("No hay órdenes.")
        return
    por_id = {o["id"]: o for o in ordenes}
    ids = sorted(por_id, reverse=True)
    c1, c2 = st.columns([4, 1])
    defecto = ids.index(ss.orden_sel) if ss.orden_sel in por_id else 0
    oid = c1.selectbox("Orden", ids, index=defecto, key="hist_orden", format_func=lambda i: (
        f"Nº {i} · {db.formatear_matricula(por_id[i]['matricula'])} · {por_id[i]['marca']} {por_id[i]['modelo']} · "
        f"{por_id[i]['cliente']} · {etiqueta_estado(por_id[i]['estado'])}"))
    c2.button("🔄 Actualizar", width="stretch", key="hist_refrescar")
    ss.orden_sel = oid

    o = db.obtener_orden(u, oid)
    filas = db.historial(u, oid)
    recorrido = " → ".join(etiqueta_estado(h["estado_nuevo"]) for h in filas
                           if h["accion"] in ("creacion", "cambio_estado", "importacion"))
    st.markdown(f"**Estado actual:** {etiqueta_estado(o['estado'])} · versión {o['version']} · "
                f"último cambio {fecha(o['actualizado_en'])}  \n**Recorrido:** {recorrido}")
    st.dataframe([{
        "Fecha y hora": fecha(h["fecha"]), "Usuario": h["usuario"],
        "Perfil": db.PERFILES.get(h["perfil"], "Sistema"), "Acción": ACCION.get(h["accion"], h["accion"]),
        "Estado": (f"{etiqueta_estado(h['estado_anterior'])} → "
                   if h["estado_anterior"] and h["estado_anterior"] != h["estado_nuevo"] else "")
                  + etiqueta_estado(h["estado_nuevo"]),
        "Qué cambió": formatear_cambios(h["cambios"]) or "—", "Código": h["codigo"],
        "Significado": h["codigo_descripcion"], "Comentario": h["comentario"] or "—",
    } for h in filas], hide_index=True)
    st.caption(f"Leído directamente de la base de datos a las {dt.datetime.now():%H:%M:%S}. "
               "Cualquier otra sesión ve el mismo historial.")

    with st.expander("Leyenda: estados, cambios permitidos y códigos internos"):
        st.markdown("Los **estados** describen en qué punto del proceso está la orden. Los **códigos internos** "
                    "describen el resultado de una operación de la app (no son estados ni códigos HTTP).")
        st.dataframe([{"Código": k, "Tipo": v[0], "Significado": v[1]} for k, v in db.CODIGOS.items()],
                     hide_index=True)


# --------------------------------------------------------------------------
# Programa principal
# --------------------------------------------------------------------------
u = ss.usuario
if u is None:
    pagina_ingreso()
    st.stop()

barra_lateral(u)
st.title("🔧 Taller mecánico · Órdenes de reparación")

try:
    r = db.resumen(u)
except db.ErrorTaller as e:
    resultado_error(e)
    st.button("🔄 Reintentar")
    st.stop()

pe = r["por_estado"]
if u["perfil"] == "usuario_final":
    c1, c2, c3 = st.columns(3)
    c1.metric("Mis órdenes abiertas", r["abiertas"])
    c2.metric("Presupuestos por responder", r["pendientes_cliente"])
    c3.metric("Coches listos para recoger", pe.get("terminada", 0))
    if r["pendientes_cliente"]:
        st.info(f"Tienes **{r['pendientes_cliente']}** presupuesto(s) esperando tu respuesta en **Registro**.", icon="💶")
else:
    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Órdenes abiertas", r["abiertas"])
    c2.metric("📥 Por presupuestar", pe.get("recibida", 0))
    c3.metric("💶 Esperando al cliente", pe.get("presupuestada", 0))
    c4.metric("🔧 En reparación", pe.get("en_reparacion", 0) + pe.get("aprobada", 0))
    c5.metric("✅ Por entregar", pe.get("terminada", 0) + pe.get("rechazada", 0))

tab_c, tab_r, tab_h = st.tabs(["🔎 Consulta", "📝 Registro", "🕓 Historial"])
for tab, funcion in ((tab_c, pestana_consulta), (tab_r, pestana_registro), (tab_h, pestana_historial)):
    with tab:
        try:
            funcion(u)
        except db.ErrorTaller as e:
            resultado_error(e)
