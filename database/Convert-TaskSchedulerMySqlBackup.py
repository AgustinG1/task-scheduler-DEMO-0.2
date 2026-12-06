"""Copy a restored MySQL snapshot into an empty, isolated local PostgreSQL container.

The source is read through its local socket. The schema, data, sequence updates
and row comparisons run inside one PostgreSQL transaction. Only counts are printed.
"""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys


TABLES = {
    "app_user": "id identity_key issuer subject email display_name active created_at version",
    "areas": "id descripcion nombre owner_id",
    "empleados": "id active apellido nombre area_id owner_id",
    "tareas": "id descripcion nombre tipo owner_id",
    "catalogos_tareas": "id descripcion nombre owner_id",
    "equipos": "id descripcion nombre owner_id",
    "planillas": "id fecha_fin generada_en fecha_inicio estado equipo_id owner_id",
    "asignaciones": "id estado semana empleado_id planilla_id tarea_id",
    "tarea_area": "area_id tarea_id",
    "catalogo_tarea_detalle": "id catalogo_id tarea_id",
    "empleado_equipo": "id empleado_id equipo_id",
    "equipo_area": "id equipo_id area_id",
    "equipo_catalogo": "id equipo_id catalogo_id",
    "tarea_equipo": "id tarea_id equipo_id",
}
SCHEMA = Path(__file__).with_name("migrations") / "001_task_scheduler.postgresql.sql"


def docker(args, *, input_text=None):
    process = subprocess.run(
        ["docker", *args], input=input_text, text=True, encoding="utf-8",
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
    )
    if process.returncode:
        raise RuntimeError(f"Falló Docker o su cliente de base de datos (código {process.returncode}).")
    return process.stdout


def assert_local_container(name, purpose):
    info = json.loads(docker(["inspect", "--type", "container", name]))[0]
    config = info["HostConfig"]
    if (info["Config"]["Labels"].get("com.taskapp.purpose") != purpose
            or config["NetworkMode"] != "none"
            or config.get("PortBindings")
            or not info["State"]["Running"]):
        raise ValueError("Los contenedores deben estar activos, identificados como ensayos y sin red.")


def mysql(source, database, statement):
    output = docker([
        "exec", source, "mysql", "--user=root", "--batch", "--raw",
        "--skip-column-names", "--default-character-set=utf8mb4",
        database, "--execute", statement,
    ])
    return output.removesuffix("\n").split("\n") if output else []


def sql_string(value):
    return f"convert_from(decode('{value.encode('utf-8').hex()}', 'hex'), 'UTF8')"


def sql_value(value, column):
    if value is None:
        return "NULL"
    if column == "active":
        if type(value) is not int or value not in (0, 1):
            raise ValueError("Se encontró un valor inesperado para active.")
        return "TRUE" if value else "FALSE"
    if type(value) is int:
        return str(value)
    cast = {
        "created_at": "::timestamp AT TIME ZONE 'UTC'",
        "generada_en": "::timestamp",
        "fecha_inicio": "::date",
        "fecha_fin": "::date",
    }.get(column, "")
    return sql_string(value) + cast


def canonical_column(column):
    if column == "active":
        return "active::integer"
    if column == "created_at":
        return """to_char(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS.US')"""
    if column == "generada_en":
        return "to_char(generada_en, 'YYYY-MM-DD HH24:MI:SS.US')"
    return column


def copy_snapshot(source, source_db, target, target_db):
    assert_local_container(source, "auth-migration-rehearsal")
    assert_local_container(target, "postgres-migration-rehearsal")
    inventory = mysql(source, source_db, """
        SELECT table_name, GROUP_CONCAT(column_name ORDER BY column_name SEPARATOR ' ')
        FROM information_schema.columns WHERE table_schema = DATABASE()
        GROUP BY table_name
    """)
    columns = {name: set(names.split()) for name, names in (row.split("\t") for row in inventory)}
    if columns != {name: set(names.split()) for name, names in TABLES.items()}:
        raise ValueError("El esquema de origen no coincide con las 14 tablas y columnas revisadas.")

    counters = dict(row.split("\t") for row in mysql(source, source_db, """
        SET SESSION information_schema_stats_expiry = 0;
        SELECT table_name, COALESCE(auto_increment, 1) FROM information_schema.tables
        WHERE table_schema = DATABASE()
    """))
    statements = [
        "SET LOCAL search_path TO public, pg_catalog;",
        "SET LOCAL TIME ZONE 'UTC';",
        SCHEMA.read_text(encoding="utf-8-sig"),
    ]
    counts = {}
    for table, names in TABLES.items():
        fields = names.split()
        order = "area_id, tarea_id" if table == "tarea_area" else "id"
        mysql_fields = [
            "CAST(active AS UNSIGNED)" if field == "active" else
            f"DATE_FORMAT({field}, '%Y-%m-%d %H:%i:%s.%f')"
            if field in ("created_at", "generada_en") else field
            for field in fields
        ]
        rows = [json.loads(row) for row in mysql(
            source, source_db, f"SELECT JSON_ARRAY({', '.join(mysql_fields)}) FROM {table} ORDER BY {order}",
        )]
        if rows:
            records = ",\n".join("(" + ", ".join(
                sql_value(value, field) for field, value in zip(fields, row, strict=True)
            ) + ")" for row in rows)
            statements.append(f"INSERT INTO {table} ({', '.join(fields)}) VALUES\n{records};")
        if order == "id":
            next_id = max(int(counters[table]), max((row[0] for row in rows), default=0) + 1)
            # RESTART is transactional and preserves the source's next ID even after deletions.
            statements.append(f"ALTER TABLE {table} ALTER COLUMN id RESTART WITH {next_id};")

        pg_values = ", ".join(map(canonical_column, fields))
        expected_rows = sql_string(json.dumps(rows, ensure_ascii=False))
        statements.append(f"""
            DO $verify$
            BEGIN
                IF (SELECT coalesce(jsonb_agg(jsonb_build_array({pg_values}) ORDER BY {order}), '[]')
                    FROM {table}) IS DISTINCT FROM {expected_rows}::jsonb THEN
                    RAISE EXCEPTION 'La tabla {table} no coincide con el origen';
                END IF;
            END
            $verify$;
        """)
        counts[table] = len(rows)

    statements.append("""
        DO $verify$
        BEGIN
            IF EXISTS (
                SELECT owner_id FROM planillas WHERE estado = 'ACTIVE'
                GROUP BY owner_id HAVING count(*) > 1
            ) THEN RAISE EXCEPTION 'Hay más de una planilla activa para una cuenta'; END IF;
        END
        $verify$;
    """)
    docker([
        "exec", "-i", target, "psql", "-X", "--quiet", "--single-transaction",
        "--set=ON_ERROR_STOP=1", "--username=postgres", "--dbname=" + target_db, "--file=-",
    ], input_text="\n".join(statements))
    print(json.dumps({"verified": True, "rows": counts}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source_container")
    parser.add_argument("target_container")
    parser.add_argument("--source-db", default="defaultdb")
    parser.add_argument("--target-db", default="task_scheduler")
    args = parser.parse_args()
    if not all(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", value) for value in vars(args).values()):
        parser.error("Usa nombres simples de contenedor y base de datos.")
    try:
        copy_snapshot(args.source_container, args.source_db, args.target_container, args.target_db)
    except (ValueError, RuntimeError) as error:
        sys.exit(str(error))
