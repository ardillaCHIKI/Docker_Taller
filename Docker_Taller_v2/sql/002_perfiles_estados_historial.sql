-- ============================================================================
-- 002 · Perfiles, estados del proceso, códigos internos e historial  (v1 → v2)
--
-- Proceso: ciclo de una ORDEN DE REPARACIÓN con aprobación del presupuesto.
--
--   recibida ─► presupuestada ─► aprobada ─► en_reparacion ─► terminada ─► entregada
--      │              │    └───► rechazada ───────────────────────────────►┘
--      └──────────────┴──► cancelada
--
-- Qué hace esta migración (idempotente, conserva los datos existentes):
--   1. Catálogos: estados, códigos internos y transiciones permitidas por perfil.
--   2. Amplía ordenes_reparacion (diagnóstico, motivo de cierre, versión) y
--      convierte el estado antiguo 'abierta' en 'recibida'.
--   3. Tablas usuarios e historial_ordenes.
--   4. Triggers: la BASE DE DATOS valida cada cambio de estado según el perfil
--      y escribe el historial en la MISMA transacción que el cambio.
--   5. Importa al historial las órdenes que ya existían.
-- ============================================================================

-- 1 · Catálogo de estados ----------------------------------------------------
CREATE TABLE IF NOT EXISTS taller.estados (
    estado       varchar(15)  PRIMARY KEY,
    nombre       varchar(40)  NOT NULL,
    descripcion  varchar(200) NOT NULL,
    final        boolean      NOT NULL DEFAULT false,
    orden        smallint     NOT NULL
);
INSERT INTO taller.estados (estado, nombre, descripcion, final, orden) VALUES
  ('recibida',      'Recibida',      'El coche ha entrado en el taller; falta diagnosticarlo y presupuestarlo', false, 1),
  ('presupuestada', 'Presupuestada', 'Diagnóstico y presupuesto enviados; se espera la respuesta del cliente', false, 2),
  ('aprobada',      'Aprobada',      'El cliente ha aceptado el presupuesto', false, 3),
  ('rechazada',     'Rechazada',     'El cliente no acepta el presupuesto; el coche se devolverá sin reparar', false, 4),
  ('en_reparacion', 'En reparación', 'Los mecánicos están trabajando en el coche', false, 5),
  ('terminada',     'Terminada',     'Reparación acabada; pendiente de entregar al cliente', false, 6),
  ('entregada',     'Entregada',     'El coche se ha devuelto al cliente (estado final)', true, 7),
  ('cancelada',     'Cancelada',     'La orden se ha anulado (estado final)', true, 8)
ON CONFLICT (estado) DO UPDATE
   SET nombre = EXCLUDED.nombre, descripcion = EXCLUDED.descripcion,
       final = EXCLUDED.final, orden = EXCLUDED.orden;

-- 2 · Códigos internos (NO son estados ni códigos HTTP) ----------------------
--   OK-xx  operación correcta        INF-xx información incompleta
--   FIN-xx finalización del proceso  INC-xx incidencia
CREATE TABLE IF NOT EXISTS taller.codigos (
    codigo              varchar(6)   PRIMARY KEY,
    tipo                varchar(12)  NOT NULL,
    descripcion         varchar(200) NOT NULL,
    accion_recomendada  varchar(250) NOT NULL,
    CONSTRAINT codigos_formato CHECK (codigo ~ '^(OK|INF|FIN|INC)-[0-9]{2}$'),
    CONSTRAINT codigos_tipo    CHECK (tipo IN ('correcta', 'incompleta', 'finalizacion', 'incidencia'))
);
INSERT INTO taller.codigos (codigo, tipo, descripcion, accion_recomendada) VALUES
  ('OK-00',  'correcta',     'Orden importada de la versión anterior de la aplicación', 'Ninguna.'),
  ('OK-01',  'correcta',     'Registro creado', 'Ninguna.'),
  ('OK-02',  'correcta',     'Cambio de estado realizado', 'Ninguna.'),
  ('OK-03',  'correcta',     'Datos de la orden actualizados sin cambiar de estado', 'Ninguna.'),
  ('OK-04',  'correcta',     'Usuario creado o modificado', 'Comunicar la contraseña por un canal privado.'),
  ('INF-01', 'incompleta',   'Faltan datos obligatorios o tienen un formato incorrecto', 'Corregir los campos indicados y volver a guardar.'),
  ('INF-02', 'incompleta',   'Falta información necesaria para este cambio de estado', 'Completar diagnóstico y presupuesto, o el motivo de cancelación.'),
  ('FIN-01', 'finalizacion', 'Orden finalizada: coche reparado y entregado', 'Ninguna.'),
  ('FIN-02', 'finalizacion', 'Orden finalizada: coche devuelto sin reparar (presupuesto rechazado)', 'Ninguna.'),
  ('FIN-03', 'finalizacion', 'Orden cancelada', 'Ninguna.'),
  ('INC-01', 'incidencia',   'Sin conexión con la base de datos: la operación NO se ha guardado', 'Reintentar más tarde; si persiste, avisar al administrador (revisar RDS y grupos de seguridad).'),
  ('INC-02', 'incidencia',   'Operación no permitida para el perfil conectado', 'Pedir la operación a un usuario con el perfil adecuado.'),
  ('INC-03', 'incidencia',   'Cambio no permitido por las reglas del proceso', 'Consultar el estado actual y los cambios permitidos en el historial.'),
  ('INC-04', 'incidencia',   'La orden cambió en otra sesión mientras se editaba', 'Recargar la orden, revisar su historial y repetir el cambio si sigue siendo necesario.'),
  ('INC-05', 'incidencia',   'Registro duplicado (matrícula o usuario ya existentes)', 'Buscar el registro existente en lugar de crear otro.'),
  ('INC-06', 'incidencia',   'Se perdió la conexión al confirmar: no se sabe si se guardó', 'Pulsar «Verificar operaciones pendientes» al recuperar la conexión antes de repetirla.'),
  ('INC-07', 'incidencia',   'Usuario o contraseña incorrectos, o cuenta desactivada', 'Revisar los datos de acceso o pedir al administrador que revise la cuenta.'),
  ('INC-99', 'incidencia',   'Error inesperado', 'Avisar al administrador con la hora y el código; revisar los registros del contenedor.')
ON CONFLICT (codigo) DO UPDATE
   SET tipo = EXCLUDED.tipo, descripcion = EXCLUDED.descripcion,
       accion_recomendada = EXCLUDED.accion_recomendada;

-- 3 · Transiciones permitidas: qué perfil puede pasar de qué estado a cuál ----
CREATE TABLE IF NOT EXISTS taller.transiciones (
    origen   varchar(15) NOT NULL REFERENCES taller.estados(estado),
    destino  varchar(15) NOT NULL REFERENCES taller.estados(estado),
    perfil   varchar(20) NOT NULL,
    accion   varchar(40) NOT NULL,          -- texto que ve el usuario en la app
    PRIMARY KEY (origen, destino, perfil),
    CONSTRAINT transiciones_perfil_check CHECK (perfil IN ('administrador', 'encargado', 'usuario_final'))
);
INSERT INTO taller.transiciones (origen, destino, perfil, accion) VALUES
  ('recibida',      'presupuestada', 'encargado',     'Enviar presupuesto al cliente'),
  ('recibida',      'presupuestada', 'administrador', 'Enviar presupuesto al cliente'),
  ('recibida',      'cancelada',     'encargado',     'Cancelar la orden'),
  ('recibida',      'cancelada',     'administrador', 'Cancelar la orden'),
  ('presupuestada', 'aprobada',      'usuario_final', 'Aceptar el presupuesto'),
  ('presupuestada', 'rechazada',     'usuario_final', 'Rechazar el presupuesto'),
  ('presupuestada', 'cancelada',     'administrador', 'Cancelar la orden'),
  ('aprobada',      'en_reparacion', 'encargado',     'Empezar la reparación'),
  ('aprobada',      'en_reparacion', 'administrador', 'Empezar la reparación'),
  ('en_reparacion', 'terminada',     'encargado',     'Marcar como terminada'),
  ('en_reparacion', 'terminada',     'administrador', 'Marcar como terminada'),
  ('terminada',     'entregada',     'encargado',     'Entregar al cliente'),
  ('terminada',     'entregada',     'administrador', 'Entregar al cliente'),
  ('rechazada',     'entregada',     'encargado',     'Devolver el coche sin reparar'),
  ('rechazada',     'entregada',     'administrador', 'Devolver el coche sin reparar')
ON CONFLICT (origen, destino, perfil) DO UPDATE SET accion = EXCLUDED.accion;

-- 4 · Ampliar las órdenes y migrar el estado antiguo --------------------------
ALTER TABLE taller.ordenes_reparacion
    ADD COLUMN IF NOT EXISTS diagnostico     varchar(500),
    ADD COLUMN IF NOT EXISTS motivo_cierre   varchar(300),
    ADD COLUMN IF NOT EXISTS version         integer     NOT NULL DEFAULT 1,
    ADD COLUMN IF NOT EXISTS actualizado_en  timestamptz NOT NULL DEFAULT now();

ALTER TABLE taller.ordenes_reparacion DROP CONSTRAINT IF EXISTS ordenes_estado_check;
UPDATE taller.ordenes_reparacion SET estado = 'recibida' WHERE estado = 'abierta';
ALTER TABLE taller.ordenes_reparacion ALTER COLUMN estado SET DEFAULT 'recibida';

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ordenes_estado_fk') THEN
        ALTER TABLE taller.ordenes_reparacion
            ADD CONSTRAINT ordenes_estado_fk FOREIGN KEY (estado) REFERENCES taller.estados(estado);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ordenes_diagnostico_check') THEN
        ALTER TABLE taller.ordenes_reparacion
            ADD CONSTRAINT ordenes_diagnostico_check
            CHECK (diagnostico IS NULL OR char_length(btrim(diagnostico)) >= 5);
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS ordenes_estado_idx ON taller.ordenes_reparacion (estado);

-- 5 · Usuarios de la aplicación (perfiles) ------------------------------------
-- Un usuario final está ligado a un cliente; el personal del taller, no.
CREATE TABLE IF NOT EXISTS taller.usuarios (
    id             integer      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    login          varchar(40)  NOT NULL,
    nombre         varchar(100) NOT NULL,
    perfil         varchar(20)  NOT NULL,
    cliente_id     integer      REFERENCES taller.clientes(id) ON DELETE RESTRICT,
    password_hash  varchar(200) NOT NULL,        -- PBKDF2-SHA256 con sal; nunca la contraseña
    activo         boolean      NOT NULL DEFAULT true,
    creado_en      timestamptz  NOT NULL DEFAULT now(),
    CONSTRAINT usuarios_login_unico       UNIQUE (login),
    CONSTRAINT usuarios_login_formato     CHECK (login ~ '^[a-z0-9._-]{3,40}$'),
    CONSTRAINT usuarios_nombre_check      CHECK (char_length(btrim(nombre)) >= 2),
    CONSTRAINT usuarios_perfil_check      CHECK (perfil IN ('administrador', 'encargado', 'usuario_final')),
    CONSTRAINT usuarios_cliente_coherente CHECK ((perfil = 'usuario_final') = (cliente_id IS NOT NULL))
);

-- 6 · Historial: una fila por cada cambio de cada orden -----------------------
-- Solo se INSERTA (nadie tiene UPDATE ni DELETE): es un registro inalterable.
CREATE TABLE IF NOT EXISTS taller.historial_ordenes (
    id               bigint       GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    orden_id         integer      NOT NULL REFERENCES taller.ordenes_reparacion(id) ON DELETE RESTRICT,
    fecha            timestamptz  NOT NULL DEFAULT clock_timestamp(),
    usuario_id       integer      REFERENCES taller.usuarios(id),
    usuario          varchar(63)  NOT NULL,       -- login (copia: se conserva aunque cambie el usuario)
    perfil           varchar(20)  NOT NULL,       -- perfil EN EL MOMENTO del cambio
    accion           varchar(15)  NOT NULL,
    estado_anterior  varchar(15)  REFERENCES taller.estados(estado),
    estado_nuevo     varchar(15)  NOT NULL REFERENCES taller.estados(estado),
    cambios          jsonb        NOT NULL DEFAULT '{}'::jsonb,   -- {"campo": [antes, después]}
    codigo           varchar(6)   NOT NULL REFERENCES taller.codigos(codigo),
    comentario       varchar(500),
    operacion_id     uuid,                        -- identifica la operación de la app (verificación tras caída)
    CONSTRAINT historial_perfil_check CHECK (perfil IN ('administrador', 'encargado', 'usuario_final', 'sistema')),
    CONSTRAINT historial_accion_check CHECK (accion IN ('creacion', 'cambio_estado', 'modificacion', 'importacion'))
);
CREATE INDEX IF NOT EXISTS historial_orden_idx     ON taller.historial_ordenes (orden_id, fecha, id);
CREATE INDEX IF NOT EXISTS historial_operacion_idx ON taller.historial_ordenes (operacion_id);

-- 7 · Funciones y triggers ------------------------------------------------------
-- La aplicación entra con un rol por perfil (SET LOCAL ROLE). El trigger sabe
-- así qué perfil hace el cambio, sin fiarse de lo que diga la interfaz.
CREATE OR REPLACE FUNCTION taller.fn_perfil_actual() RETURNS varchar
LANGUAGE sql STABLE AS $$
    SELECT CASE current_user::text
             WHEN 'taller_admin'     THEN 'administrador'
             WHEN 'taller_encargado' THEN 'encargado'
             WHEN 'taller_cliente'   THEN 'usuario_final'
           END
$$;

-- Antes de cada UPDATE: sube la versión (bloqueo optimista) y la fecha de cambio
CREATE OR REPLACE FUNCTION taller.fn_ordenes_version() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.version        := OLD.version + 1;
    NEW.actualizado_en := now();
    RETURN NEW;
END
$$;

-- Después de cada INSERT/UPDATE: valida las reglas y escribe el historial.
-- Si algo no se cumple, lanza un error y se deshace TODO (cambio + historial).
--   TL001 → INF-02 (falta información)   TL002 → INC-02 (perfil no autorizado)
--   TL003 → INC-03 (regla del proceso)
CREATE OR REPLACE FUNCTION taller.fn_ordenes_historial() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    v_perfil      varchar := taller.fn_perfil_actual();
    v_carga       boolean := coalesce(current_setting('taller.carga_inicial', true), '') = 'on';
    v_usuario     varchar := coalesce(nullif(current_setting('taller.usuario', true), ''), session_user::text);
    v_usuario_id  integer := nullif(current_setting('taller.usuario_id', true), '')::integer;
    v_cliente_id  integer := nullif(current_setting('taller.cliente_id', true), '')::integer;
    v_op          uuid    := nullif(current_setting('taller.operacion_id', true), '')::uuid;
    v_comentario  varchar := nullif(current_setting('taller.comentario', true), '');
    v_cambios     jsonb;
    v_accion      varchar;
    v_codigo      varchar;
BEGIN
    -- Conexiones que no son de la app (administrador de la base por SQL):
    -- en carga inicial se registran como 'sistema'; si no, cumplen las reglas del administrador.
    IF v_perfil IS NULL THEN
        v_perfil := CASE WHEN v_carga THEN 'sistema' ELSE 'administrador' END;
    ELSE
        v_carga := false;   -- la app nunca puede saltarse las reglas
    END IF;

    IF TG_OP = 'INSERT' THEN
        IF NOT v_carga AND NEW.estado <> 'recibida' THEN
            RAISE EXCEPTION 'Una orden nueva debe empezar en estado «recibida»' USING ERRCODE = 'TL003';
        END IF;
        INSERT INTO taller.historial_ordenes
               (orden_id, usuario_id, usuario, perfil, accion, estado_anterior, estado_nuevo, codigo, comentario, operacion_id)
        VALUES (NEW.id, v_usuario_id, v_usuario, v_perfil, 'creacion', NULL, NEW.estado, 'OK-01', v_comentario, v_op);
        RETURN NULL;
    END IF;

    -- UPDATE: qué columnas han cambiado (sin contar versión y fecha de cambio)
    SELECT jsonb_object_agg(n.key, jsonb_build_array(o.value, n.value))
      INTO v_cambios
      FROM jsonb_each(to_jsonb(NEW)) AS n
      JOIN jsonb_each(to_jsonb(OLD)) AS o USING (key)
     WHERE n.value IS DISTINCT FROM o.value
       AND n.key NOT IN ('version', 'actualizado_en');

    IF v_cambios IS NULL THEN
        RETURN NULL;   -- no ha cambiado nada relevante
    END IF;

    IF NOT v_carga THEN
        -- Una orden cerrada no se toca
        IF (SELECT final FROM taller.estados WHERE estado = OLD.estado) THEN
            RAISE EXCEPTION 'La orden % está cerrada (%) y no admite cambios', OLD.id, OLD.estado USING ERRCODE = 'TL003';
        END IF;
        -- El presupuesto y el diagnóstico se fijan al presupuestar y ya no cambian
        IF (NEW.presupuesto IS DISTINCT FROM OLD.presupuesto OR NEW.diagnostico IS DISTINCT FROM OLD.diagnostico)
           AND OLD.estado <> 'recibida' THEN
            RAISE EXCEPTION 'El presupuesto ya se envió al cliente y no se puede modificar' USING ERRCODE = 'TL003';
        END IF;
    END IF;

    IF NEW.estado IS DISTINCT FROM OLD.estado THEN
        IF NOT v_carga THEN
            IF NOT EXISTS (SELECT 1 FROM taller.transiciones
                            WHERE origen = OLD.estado AND destino = NEW.estado) THEN
                RAISE EXCEPTION 'No se puede pasar de «%» a «%»', OLD.estado, NEW.estado USING ERRCODE = 'TL003';
            END IF;
            IF NOT EXISTS (SELECT 1 FROM taller.transiciones
                            WHERE origen = OLD.estado AND destino = NEW.estado AND perfil = v_perfil) THEN
                RAISE EXCEPTION 'El perfil % no puede pasar de «%» a «%»', v_perfil, OLD.estado, NEW.estado
                      USING ERRCODE = 'TL002';
            END IF;
            -- Un cliente solo puede responder a presupuestos de SUS coches
            IF v_perfil = 'usuario_final' AND NOT EXISTS (
                   SELECT 1 FROM taller.vehiculos v
                    WHERE v.id = NEW.vehiculo_id AND v.cliente_id = v_cliente_id) THEN
                RAISE EXCEPTION 'La orden % no pertenece a este cliente', NEW.id USING ERRCODE = 'TL002';
            END IF;
            IF NEW.estado = 'presupuestada' AND (NEW.presupuesto IS NULL OR NEW.diagnostico IS NULL) THEN
                RAISE EXCEPTION 'Para presupuestar hacen falta diagnóstico y presupuesto' USING ERRCODE = 'TL001';
            END IF;
            IF NEW.estado = 'cancelada' AND NEW.motivo_cierre IS NULL THEN
                RAISE EXCEPTION 'Para cancelar hay que indicar el motivo' USING ERRCODE = 'TL001';
            END IF;
        END IF;
        v_accion := 'cambio_estado';
        v_codigo := CASE
                      WHEN NEW.estado = 'entregada' AND OLD.estado = 'terminada' THEN 'FIN-01'
                      WHEN NEW.estado = 'entregada'                              THEN 'FIN-02'
                      WHEN NEW.estado = 'cancelada'                              THEN 'FIN-03'
                      ELSE 'OK-02'
                    END;
    ELSE
        IF NOT v_carga AND v_perfil = 'usuario_final' THEN
            RAISE EXCEPTION 'Un cliente no puede modificar los datos de la orden' USING ERRCODE = 'TL002';
        END IF;
        v_accion := 'modificacion';
        v_codigo := 'OK-03';
    END IF;

    INSERT INTO taller.historial_ordenes
           (orden_id, usuario_id, usuario, perfil, accion, estado_anterior, estado_nuevo,
            cambios, codigo, comentario, operacion_id)
    VALUES (NEW.id, v_usuario_id, v_usuario, v_perfil, v_accion, OLD.estado, NEW.estado,
            v_cambios, v_codigo, v_comentario, v_op);
    RETURN NULL;
END
$$;

DROP TRIGGER IF EXISTS ordenes_version_trg   ON taller.ordenes_reparacion;
DROP TRIGGER IF EXISTS ordenes_historial_trg ON taller.ordenes_reparacion;
CREATE TRIGGER ordenes_version_trg
    BEFORE UPDATE ON taller.ordenes_reparacion
    FOR EACH ROW EXECUTE FUNCTION taller.fn_ordenes_version();
CREATE TRIGGER ordenes_historial_trg
    AFTER INSERT OR UPDATE ON taller.ordenes_reparacion
    FOR EACH ROW EXECUTE FUNCTION taller.fn_ordenes_historial();

-- 8 · Las órdenes que ya existían entran en el historial ----------------------
INSERT INTO taller.historial_ordenes
       (orden_id, fecha, usuario, perfil, accion, estado_anterior, estado_nuevo, codigo, comentario)
SELECT o.id, o.creado_en, 'migracion_v2', 'sistema', 'importacion', NULL, o.estado, 'OK-00',
       'Orden existente importada al pasar a la versión 2'
  FROM taller.ordenes_reparacion o
 WHERE NOT EXISTS (SELECT 1 FROM taller.historial_ordenes h WHERE h.orden_id = o.id);

-- 9 · Vista de apoyo para consultas (la usan la app y el docente) --------------
CREATE OR REPLACE VIEW taller.v_ordenes AS
SELECT o.id, o.estado, e.nombre AS estado_nombre, e.final,
       v.matricula, v.marca, v.modelo, v.cliente_id, c.nombre AS cliente, c.telefono,
       o.fecha_entrada, o.fecha_entrega, o.kilometros, o.descripcion, o.diagnostico,
       o.presupuesto, o.motivo_cierre, o.version, o.creado_en, o.actualizado_en
  FROM taller.ordenes_reparacion o
  JOIN taller.estados   e ON e.estado = o.estado
  JOIN taller.vehiculos v ON v.id = o.vehiculo_id
  JOIN taller.clientes  c ON c.id = v.cliente_id;

INSERT INTO taller.version_esquema (version, descripcion)
VALUES (2, 'Perfiles, estados con reglas de cambio, códigos internos e historial')
ON CONFLICT (version) DO NOTHING;
