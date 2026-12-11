-- ============================================================================
-- 001 · Esquema inicial (versión 1 de la práctica anterior)
-- Clientes, vehículos y órdenes de reparación.
-- Idempotente: si las tablas ya existen (RDS con la v1), no cambia nada.
-- Lo ejecuta inicializar.py con la credencial de ADMINISTRADOR de la base.
-- ============================================================================

CREATE SCHEMA IF NOT EXISTS taller;

CREATE TABLE IF NOT EXISTS taller.clientes (
    id          integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    nombre      varchar(100) NOT NULL,
    telefono    varchar(9)   NOT NULL,
    email       varchar(120),
    creado_en   timestamptz  NOT NULL DEFAULT now(),
    CONSTRAINT clientes_nombre_check   CHECK (char_length(btrim(nombre)) >= 2),
    CONSTRAINT clientes_telefono_check CHECK (telefono ~ '^[6789][0-9]{8}$'),
    CONSTRAINT clientes_email_check    CHECK (email IS NULL OR email ~ '^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$')
);

CREATE TABLE IF NOT EXISTS taller.vehiculos (
    id          integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    matricula   varchar(7)   NOT NULL,
    cliente_id  integer      NOT NULL REFERENCES taller.clientes(id) ON DELETE RESTRICT,
    marca       varchar(40)  NOT NULL,
    modelo      varchar(60)  NOT NULL,
    anio        smallint     NOT NULL,
    creado_en   timestamptz  NOT NULL DEFAULT now(),
    CONSTRAINT vehiculos_matricula_unica   UNIQUE (matricula),
    CONSTRAINT vehiculos_matricula_formato CHECK (matricula ~ '^[0-9]{4}[BCDFGHJKLMNPRSTVWXYZ]{3}$'),
    CONSTRAINT vehiculos_marca_check       CHECK (char_length(btrim(marca)) >= 2),
    CONSTRAINT vehiculos_modelo_check      CHECK (char_length(btrim(modelo)) >= 1),
    CONSTRAINT vehiculos_anio_check        CHECK (anio BETWEEN 1950 AND 2100)
);

CREATE TABLE IF NOT EXISTS taller.ordenes_reparacion (
    id              integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    vehiculo_id     integer       NOT NULL REFERENCES taller.vehiculos(id) ON DELETE RESTRICT,
    fecha_entrada   date          NOT NULL DEFAULT current_date,
    fecha_entrega   date,
    kilometros      integer       NOT NULL,
    descripcion     varchar(500)  NOT NULL,
    presupuesto     numeric(10,2),
    estado          varchar(15)   NOT NULL DEFAULT 'abierta',
    creado_en       timestamptz   NOT NULL DEFAULT now(),
    CONSTRAINT ordenes_kilometros_check   CHECK (kilometros BETWEEN 0 AND 2000000),
    CONSTRAINT ordenes_descripcion_check  CHECK (char_length(btrim(descripcion)) >= 5),
    CONSTRAINT ordenes_presupuesto_check  CHECK (presupuesto IS NULL OR presupuesto >= 0),
    CONSTRAINT ordenes_estado_check       CHECK (estado IN ('abierta','en_reparacion','terminada','entregada')),
    CONSTRAINT ordenes_fechas_coherentes  CHECK (fecha_entrega IS NULL OR fecha_entrega >= fecha_entrada)
);

CREATE INDEX IF NOT EXISTS vehiculos_cliente_idx ON taller.vehiculos (cliente_id);
CREATE INDEX IF NOT EXISTS ordenes_vehiculo_idx  ON taller.ordenes_reparacion (vehiculo_id, fecha_entrada DESC);

-- Registro de migraciones aplicadas
CREATE TABLE IF NOT EXISTS taller.version_esquema (
    version      integer      PRIMARY KEY,
    descripcion  varchar(200) NOT NULL,
    aplicada_en  timestamptz  NOT NULL DEFAULT now()
);
INSERT INTO taller.version_esquema (version, descripcion)
VALUES (1, 'Esquema inicial: clientes, vehículos y órdenes de reparación')
ON CONFLICT (version) DO NOTHING;
