import json
import hashlib
import datetime as dt
from pathlib import Path
import configparser
import sqlite3

import pandas as pd
import streamlit as st

import re
import unicodedata
from difflib import SequenceMatcher

# -----------------------------
# Config / constants
# -----------------------------
EXTRACT_QUERIES = {
    "departamentos": "SELECT * FROM departamentos",
    "unidadesnegocio": "SELECT * FROM unidadesnegocio",
    "puestos": "SELECT * FROM puestos",
    "empleados": "SELECT * FROM empleados WHERE estado = 1",  # filtro pedido
}

DEPTOS_VALIDOS = ["001", "002", "003", "004", "005", "006", "007", "008"]

INI_TEMPLATE = r"""\
[sqlserver]
# Opción A (SQL Authentication)
server = 
database = 
user = 
password = TuPasswordAqui
trusted_connection = no

# Opción B (Windows Auth)
# user =
# password =
# trusted_connection = yes

# Driver ODBC (ajusta según tu instalación)
driver = ODBC Driver 17 for SQL Server

# Seguridad/TLS (muy común en redes internas)
encrypt = no
trust_server_certificate = yes

# Opcional: puerto (si aplica)
# port = 1433

# Timeout (segundos)
timeout = 30
"""


# -----------------------------
# Helpers
# -----------------------------


def pick_col(df: pd.DataFrame, candidates: list[str]) -> str | None:
    cols = list(df.columns)
    # match exacto
    for c in candidates:
        if c in cols:
            return c
    # match case-insensitive
    lower_map = {c.lower(): c for c in cols}
    for c in candidates:
        if c.lower() in lower_map:
            return lower_map[c.lower()]
    return None

def norm_text(s: str) -> str:
    """Normaliza texto para comparaciones: uppercase, sin acentos, sin puntuación, espacios colapsados."""
    if s is None:
        return ""
    s = str(s).strip().upper()
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = re.sub(r"[^\w\s]", " ", s)      # quita signos (.,´- etc)
    s = re.sub(r"\s+", " ", s).strip()  # colapsa espacios
    # reemplazos comunes (opcionales)
    s = s.replace(" GTE ", " GERENTE ")
    s = s.replace(" AUX ", " AUXILIAR ")
    s = s.replace(" SUB ", " SUB ")
    return s

def similarity(a: str, b: str) -> float:
    a, b = norm_text(a), norm_text(b)
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()

def depto_norm_3digits(val: str) -> str:
    """Normaliza depto a '001'.. usando la lógica que ya viste."""
    if val is None:
        return ""
    v = str(val).strip()
    if v == "":
        return ""
    # si es numérico -> 3 dígitos
    if re.fullmatch(r"\d+", v):
        return f"{int(v):03d}"
    return v

def depto_to_new_id(val: str):
    v = depto_norm_3digits(val)
    if v in ("001","002","003"): return 1
    if v in ("004","005","006"): return 2
    if v in ("007","008"): return 3
    return None

@st.cache_data(show_spinner=False)
def load_dest_catalogs(dest_ini: str):
    pyodbc = get_pyodbc()
    conf = read_sqlserver_ini(dest_ini)
    conn_str = build_pyodbc_conn_str(conf)
    with pyodbc.connect(conn_str) as cn:
        empresas = pd.read_sql_query("SELECT idempresa, nombre FROM dbo.hr_empresas ORDER BY idempresa", cn)
        deptos   = pd.read_sql_query("SELECT iddepto, nombredepto FROM dbo.hr_deptos ORDER BY iddepto", cn)
        puestos  = pd.read_sql_query("SELECT idpuesto, iddepto, nombrepuesto FROM dbo.hr_puestos ORDER BY iddepto, nombrepuesto", cn)
    # campos normalizados para match
    empresas["nombre_norm"] = empresas["nombre"].apply(norm_text)
    puestos["nombre_norm"]  = puestos["nombrepuesto"].apply(norm_text)
    return empresas, deptos, puestos

def ensure_map_tables_dest(dest_ini: str):
    pyodbc = get_pyodbc()
    conf = read_sqlserver_ini(dest_ini)
    conn_str = build_pyodbc_conn_str(conf)
    sql = """
    IF OBJECT_ID('dbo.map_empresas','U') IS NULL
    CREATE TABLE dbo.map_empresas(
      old_unegocio varchar(10) NOT NULL PRIMARY KEY,
      idempresa int NULL
    );

    IF OBJECT_ID('dbo.map_puestos','U') IS NULL
    CREATE TABLE dbo.map_puestos(
      old_puesto varchar(10) NOT NULL PRIMARY KEY,
      idpuesto int NULL
    );

    IF OBJECT_ID('dbo.map_deptos','U') IS NULL
    CREATE TABLE dbo.map_deptos(
      old_depto varchar(10) NOT NULL PRIMARY KEY,
      iddepto int NOT NULL
    );
    """
    with pyodbc.connect(conn_str) as cn:
        cn.execute(sql)
        cn.commit()

def upsert_map_empresas(dest_ini: str, df_map: pd.DataFrame):
    """df_map: columns old_unegocio, idempresa"""
    pyodbc = get_pyodbc()
    conf = read_sqlserver_ini(dest_ini)
    conn_str = build_pyodbc_conn_str(conf)

    sql = """
    MERGE dbo.map_empresas AS t
    USING (SELECT ? AS old_unegocio, ? AS idempresa) AS s
      ON t.old_unegocio = s.old_unegocio
    WHEN MATCHED THEN UPDATE SET idempresa = s.idempresa
    WHEN NOT MATCHED THEN INSERT (old_unegocio, idempresa) VALUES (s.old_unegocio, s.idempresa);
    """

    rows = [
        (
            str(r["old_unegocio"]).strip(),
            None if pd.isna(r["idempresa"]) else int(r["idempresa"]),
        )
        for _, r in df_map.iterrows()
    ]
    with pyodbc.connect(conn_str) as cn:
        cur = cn.cursor()
        cur.fast_executemany = True
        cur.executemany(sql, rows)
        cn.commit()

def upsert_map_puestos(dest_ini: str, df_map: pd.DataFrame):
    """df_map: columns old_puesto, idpuesto"""
    pyodbc = get_pyodbc()
    conf = read_sqlserver_ini(dest_ini)
    conn_str = build_pyodbc_conn_str(conf)

    sql = """
    MERGE dbo.map_puestos AS t
    USING (SELECT ? AS old_puesto, ? AS idpuesto) AS s
      ON t.old_puesto = s.old_puesto
    WHEN MATCHED THEN UPDATE SET idpuesto = s.idpuesto
    WHEN NOT MATCHED THEN INSERT (old_puesto, idpuesto) VALUES (s.old_puesto, s.idpuesto);
    """

    rows = [
        (
            str(r["old_puesto"]).strip(),
            None if pd.isna(r["idpuesto"]) else int(r["idpuesto"]),
        )
        for _, r in df_map.iterrows()
    ]
    with pyodbc.connect(conn_str) as cn:
        cur = cn.cursor()
        cur.fast_executemany = True
        cur.executemany(sql, rows)
        cn.commit()

def create_empresa_dest(dest_ini: str, nombre: str) -> int:
    pyodbc = get_pyodbc()
    conf = read_sqlserver_ini(dest_ini)
    conn_str = build_pyodbc_conn_str(conf)
    sql = "INSERT INTO dbo.hr_empresas (nombre) OUTPUT INSERTED.idempresa VALUES (?);"
    with pyodbc.connect(conn_str) as cn:
        cur = cn.cursor()
        cur.execute(sql, (nombre,))
        new_id = cur.fetchone()[0]
        cn.commit()
    return int(new_id)

def create_puesto_dest(dest_ini: str, iddepto: int, nombre: str) -> int:
    pyodbc = get_pyodbc()
    conf = read_sqlserver_ini(dest_ini)
    conn_str = build_pyodbc_conn_str(conf)
    sql = """
    INSERT INTO dbo.hr_puestos (iddepto, nombrepuesto, sueldo, sueldo_max, riesgo, desc_riesgo)
    OUTPUT INSERTED.idpuesto
    VALUES (?, ?, 0, 0, 6, 'No aplica');
    """
    with pyodbc.connect(conn_str) as cn:
        cur = cn.cursor()
        cur.execute(sql, (iddepto, nombre))
        new_id = cur.fetchone()[0]
        cn.commit()
    return int(new_id)

def upsert_map_deptos(dest_ini: str):
    """Genera map_deptos por regla 001-008."""
    pyodbc = get_pyodbc()
    conf = read_sqlserver_ini(dest_ini)
    conn_str = build_pyodbc_conn_str(conf)

    # Por tu regla fija:
    pairs = [
        ("001",1),("002",1),("003",1),
        ("004",2),("005",2),("006",2),
        ("007",3),("008",3),
    ]
    sql = """
    MERGE dbo.map_deptos AS t
    USING (SELECT ? AS old_depto, ? AS iddepto) AS s
      ON t.old_depto = s.old_depto
    WHEN MATCHED THEN UPDATE SET iddepto = s.iddepto
    WHEN NOT MATCHED THEN INSERT (old_depto, iddepto) VALUES (s.old_depto, s.iddepto);
    """
    with pyodbc.connect(conn_str) as cn:
        cur = cn.cursor()
        cur.fast_executemany = True
        cur.executemany(sql, pairs)
        cn.commit()

@st.cache_data(show_spinner=False)
def load_existing_maps(dest_ini: str):
    pyodbc = get_pyodbc()
    conf = read_sqlserver_ini(dest_ini)
    conn_str = build_pyodbc_conn_str(conf)
    with pyodbc.connect(conn_str) as cn:
        me = pd.read_sql_query("SELECT old_unegocio, idempresa FROM dbo.map_empresas", cn)
        mp = pd.read_sql_query("SELECT old_puesto, idpuesto FROM dbo.map_puestos", cn)
        md = pd.read_sql_query("SELECT old_depto, iddepto FROM dbo.map_deptos", cn)
    return me, mp, md

def ensure_dir(p: Path):
    p.mkdir(parents=True, exist_ok=True)


def now_stamp():
    return dt.datetime.now().strftime("%Y%m%d_%H%M%S")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def write_ini_template(path: str):
    p = Path(path)
    if p.exists():
        return False, f"INI ya existe: {p.resolve()}"
    p.write_text(INI_TEMPLATE, encoding="utf-8")
    return True, f"INI plantilla creada: {p.resolve()}"


def read_sqlserver_ini(path: str) -> dict:
    cfg = configparser.ConfigParser()
    cfg.read(path, encoding="utf-8")
    if "sqlserver" not in cfg:
        raise ValueError("Falta sección [sqlserver] en el ini.")
    s = cfg["sqlserver"]
    d = {
        "server": s.get("server", "").strip(),
        "database": s.get("database", "").strip(),
        "user": s.get("user", "").strip(),
        "password": s.get("password", "").strip(),
        "trusted_connection": s.get("trusted_connection", "no").strip().lower()
        in ("1", "true", "yes", "y", "si"),
        "driver": s.get("driver", "ODBC Driver 17 for SQL Server").strip(),
        "encrypt": s.get("encrypt", "no").strip().lower() in ("1", "true", "yes", "y", "si"),
        "trust_server_certificate": s.get("trust_server_certificate", "yes").strip().lower()
        in ("1", "true", "yes", "y", "si"),
        "port": s.get("port", "").strip(),
        "timeout": int((s.get("timeout", "30").strip() or "30")),
    }
    if not d["server"] or not d["database"]:
        raise ValueError("server y database son requeridos en el ini.")
    return d


def build_pyodbc_conn_str(conf: dict) -> str:
    server = conf["server"]
    if conf.get("port"):
        server = f"{server},{conf['port']}"
    parts = [
        f"DRIVER={{{conf['driver']}}}",
        f"SERVER={server}",
        f"DATABASE={conf['database']}",
        f"Encrypt={'yes' if conf['encrypt'] else 'no'}",
        f"TrustServerCertificate={'yes' if conf['trust_server_certificate'] else 'no'}",
        f"Connection Timeout={conf['timeout']}",
    ]
    if conf["trusted_connection"]:
        parts.append("Trusted_Connection=yes")
    else:
        if not conf["user"] or not conf["password"]:
            raise ValueError("Para SQL Auth necesitas user y password (o activa trusted_connection=yes).")
        parts += [f"UID={conf['user']}", f"PWD={conf['password']}"]
    return ";".join(parts) + ";"


@st.cache_resource(show_spinner=False)
def get_pyodbc():
    import pyodbc  # noqa
    return pyodbc


def test_connection(ini_path: str) -> str:
    pyodbc = get_pyodbc()
    conf = read_sqlserver_ini(ini_path)
    conn_str = build_pyodbc_conn_str(conf)
    with pyodbc.connect(conn_str) as cn:
        cur = cn.cursor()
        cur.execute("SELECT 1")
        cur.fetchone()
    return f"OK conexión: {conf['server']} / {conf['database']}"


def export_tables_to_csv(ini_path: str, out_dir: str, chunksize: int = 50000) -> Path:
    pyodbc = get_pyodbc()
    conf = read_sqlserver_ini(ini_path)
    conn_str = build_pyodbc_conn_str(conf)

    out_dir = Path(out_dir)
    ensure_dir(out_dir)

    manifest = {
        "source": {
            "server": conf["server"],
            "database": conf["database"],
            "extracted_at": dt.datetime.now().isoformat(timespec="seconds"),
            "filter_empleados": "estado = 1",
        },
        "tables": {},
    }

    with pyodbc.connect(conn_str) as cn:
        for table, sql in EXTRACT_QUERIES.items():
            csv_path = out_dir / f"{table}.csv"
            if csv_path.exists():
                csv_path.unlink()

            total_rows = 0
            first = True
            for chunk in pd.read_sql_query(sql, cn, chunksize=chunksize):
                chunk.to_csv(
                    csv_path,
                    mode="w" if first else "a",
                    index=False,
                    header=first,
                    encoding="utf-8",
                    sep=",",
                    quotechar='"',
                    lineterminator="\n",
                )
                total_rows += len(chunk)
                first = False

            manifest["tables"][table] = {
                "query": sql,
                "rows": total_rows,
                "file": str(csv_path.name),
                "sha256": sha256_file(csv_path),
            }

    manifest_path = out_dir / f"manifest_{now_stamp()}.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return manifest_path


def export_tables_to_sqlite(ini_path: str, sqlite_path: str, chunksize: int = 50000):
    pyodbc = get_pyodbc()
    conf = read_sqlserver_ini(ini_path)
    conn_str = build_pyodbc_conn_str(conf)

    sqlite_path = Path(sqlite_path)
    if sqlite_path.exists():
        sqlite_path.unlink()

    manifest = {
        "source": {
            "server": conf["server"],
            "database": conf["database"],
            "extracted_at": dt.datetime.now().isoformat(timespec="seconds"),
            "filter_empleados": "estado = 1",
        },
        "sqlite": {"file": str(sqlite_path)},
        "tables": {},
    }

    with pyodbc.connect(conn_str) as cn:
        with sqlite3.connect(sqlite_path) as sq:
            sq.execute("PRAGMA journal_mode=WAL;")
            sq.execute("PRAGMA synchronous=NORMAL;")

            for table, sql in EXTRACT_QUERIES.items():
                dst_table = f"old_{table}"
                total_rows = 0
                first = True

                for chunk in pd.read_sql_query(sql, cn, chunksize=chunksize):
                    chunk.to_sql(dst_table, sq, if_exists="replace" if first else "append", index=False)
                    total_rows += len(chunk)
                    first = False

                # índices básicos para empleados (si existen)
                if table == "empleados":
                    cols = pd.read_sql_query(f"PRAGMA table_info({dst_table})", sq)["name"].tolist()
                    for col in ["idempleado", "clave", "departamento", "puesto", "unegocio"]:
                        if col in cols:
                            sq.execute(
                                f"CREATE INDEX IF NOT EXISTS idx_{dst_table}_{col} ON {dst_table}({col})"
                            )

                manifest["tables"][table] = {"query": sql, "rows": total_rows, "sqlite_table": dst_table}

            # guardar manifest dentro sqlite también
            sq.execute("CREATE TABLE IF NOT EXISTS _manifest (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
            sq.execute(
                "INSERT OR REPLACE INTO _manifest(k,v) VALUES (?,?)",
                ("manifest_json", json.dumps(manifest, ensure_ascii=False)),
            )
            sq.commit()

    manifest_path = sqlite_path.with_name(f"{sqlite_path.stem}_manifest_{now_stamp()}.json")
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")

    return sqlite_path, manifest_path


def sqlite_table_list(sqlite_path: str):
    p = Path(sqlite_path)
    if not p.exists():
        return []
    with sqlite3.connect(p) as cn:
        df = pd.read_sql_query(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name", cn
        )
    return df["name"].tolist()


def sqlite_read(sqlite_path: str, sql: str) -> pd.DataFrame:
    with sqlite3.connect(sqlite_path) as cn:
        return pd.read_sql_query(sql, cn)


# -----------------------------
# Integrity checks (SQLite)
# -----------------------------
def summary_counts_sqlite(sqlite_path="stage_old.db"):
    return sqlite_read(
        sqlite_path,
        """
        SELECT 'departamentos' tabla, COUNT(*) total FROM old_departamentos
        UNION ALL SELECT 'unidadesnegocio', COUNT(*) FROM old_unidadesnegocio
        UNION ALL SELECT 'puestos', COUNT(*) FROM old_puestos
        UNION ALL SELECT 'empleados (estado=1)', COUNT(*) FROM old_empleados
        """,
    )


def empleados_sin_depto(sqlite_path="stage_old.db"):
    return sqlite_read(
        sqlite_path,
        """
        SELECT COUNT(*) sin_depto
        FROM old_empleados
        WHERE departamento IS NULL OR TRIM(departamento) = ''
        """,
    )


def deptos_fuera_de_rango(sqlite_path="stage_old.db"):
    return sqlite_read(
        sqlite_path,
        """
        SELECT departamento, COUNT(*) total
        FROM old_empleados
        WHERE departamento NOT IN ('001','002','003','004','005','006','007','008')
        GROUP BY departamento
        ORDER BY departamento
        """,
    )


def empleados_por_depto(sqlite_path="stage_old.db"):
    return sqlite_read(
        sqlite_path,
        """
        SELECT departamento, COUNT(*) total
        FROM old_empleados
        GROUP BY departamento
        ORDER BY departamento
        """,
    )


def empleados_por_depto_normalizado(sqlite_path="stage_old.db"):
    import sqlite3, pandas as pd

    sql = """
    WITH e AS (
      SELECT
        CASE
          -- si es numerito (ej '1', '01', '001'), lo convertimos a 3 dígitos
          WHEN TRIM(departamento) GLOB '[0-9]*' AND TRIM(departamento) <> ''
            THEN printf('%03d', CAST(TRIM(departamento) AS INT))
          ELSE TRIM(departamento)
        END AS depto_norm
      FROM old_empleados
    )
    SELECT
      CASE
        WHEN depto_norm IN ('001','002','003') THEN 1
        WHEN depto_norm IN ('004','005','006') THEN 2
        WHEN depto_norm IN ('007','008') THEN 3
        ELSE -1
      END AS iddepto_new,
      COUNT(*) total
    FROM e
    GROUP BY iddepto_new
    ORDER BY iddepto_new;
    """

    with sqlite3.connect(sqlite_path) as cn:
        return pd.read_sql_query(sql, cn)



def empleados_duplicados_por_clave(sqlite_path="stage_old.db"):
    return sqlite_read(
        sqlite_path,
        """
        SELECT clave, COUNT(*) total
        FROM old_empleados
        GROUP BY clave
        HAVING COUNT(*) > 1
        ORDER BY total DESC
        """,
    )


def nulls_criticos(sqlite_path="stage_old.db"):
    return sqlite_read(
        sqlite_path,
        """
        SELECT
          SUM(CASE WHEN nombre IS NULL OR TRIM(nombre)='' THEN 1 ELSE 0 END) nombre_nulo,
          SUM(CASE WHEN apellidopaterno IS NULL OR TRIM(apellidopaterno)='' THEN 1 ELSE 0 END) ap_pat_nulo,
          SUM(CASE WHEN departamento IS NULL OR TRIM(departamento)='' THEN 1 ELSE 0 END) depto_nulo,
          SUM(CASE WHEN puesto IS NULL OR TRIM(puesto)='' THEN 1 ELSE 0 END) puesto_nulo
        FROM old_empleados
        """,
    )


# -----------------------------
# UI
# -----------------------------
import streamlit as st
import pandas as pd
from pathlib import Path

# --- tu config principal ---
st.set_page_config(page_title="RHControl Migrator UI", layout="wide")

st.title("RHControl — Export & Data Integrity UI (Origen → CSV/SQLite)")

# ---------------------------
# SIDEBAR (Origen + Acciones)
# ---------------------------
with st.sidebar:
    st.header("Rutas / Config")
    ini_origen = st.text_input("INI Origen", value="config_origen.ini")
    csv_dir = st.text_input("Directorio CSV", value="exports_csv")
    sqlite_path = st.text_input("SQLite staging", value="stage_old.db")
    chunksize = st.number_input("Chunk size", min_value=1000, max_value=200000, value=50000, step=1000)

    st.divider()
    st.subheader("Acciones")
    if st.button("Crear plantilla INI (origen)"):
        ok, msg = write_ini_template(ini_origen)
        st.success(msg) if ok else st.info(msg)

    if st.button("Probar conexión Origen"):
        try:
            msg = test_connection(ini_origen)
            st.success(msg)
        except Exception as e:
            st.error(str(e))

    if st.button("Exportar a CSV"):
        try:
            with st.spinner("Exportando a CSV..."):
                manifest_path = export_tables_to_csv(ini_origen, csv_dir, chunksize=int(chunksize))
            st.success(f"Listo. Manifest: {manifest_path}")
        except Exception as e:
            st.error(str(e))

    if st.button("Exportar a SQLite staging"):
        try:
            with st.spinner("Exportando a SQLite..."):
                dbp, mpath = export_tables_to_sqlite(ini_origen, sqlite_path, chunksize=int(chunksize))
            st.success(f"Listo. SQLite: {dbp} | Manifest: {mpath}")
        except Exception as e:
            st.error(str(e))

st.divider()

# ---------------------------
# EXPLORAR CSV / SQLITE
# ---------------------------
colA, colB = st.columns([1, 1])

with colA:
    st.subheader("Explorar CSV")
    p = Path(csv_dir)
    if p.exists():
        csv_files = sorted([x.name for x in p.glob("*.csv")])
        if csv_files:
            selected_csv = st.selectbox("Archivo CSV", csv_files)
            n = st.slider("Filas a mostrar", 5, 200, 20)
            try:
                df = pd.read_csv(p / selected_csv, dtype=str).head(n)
                st.dataframe(df, use_container_width=True)
            except Exception as e:
                st.error(str(e))
        else:
            st.info("No hay CSVs aún. Usa 'Exportar a CSV'.")
    else:
        st.info("Directorio CSV no existe todavía.")

with colB:
    st.subheader("Explorar SQLite staging")
    sp = Path(sqlite_path)
    if sp.exists():
        tables = sqlite_table_list(sqlite_path)
        if tables:
            selected_table = st.selectbox("Tabla SQLite", tables)
            n = st.slider("Filas a mostrar (SQLite)", 5, 200, 20)
            try:
                df = sqlite_read(sqlite_path, f"SELECT * FROM {selected_table} LIMIT {int(n)}")
                st.dataframe(df, use_container_width=True)
            except Exception as e:
                st.error(str(e))
        else:
            st.info("SQLite existe pero no tiene tablas.")
    else:
        st.info("SQLite no existe aún. Usa 'Exportar a SQLite staging'.")

st.divider()

# ---------------------------
# INTEGRIDAD DE DATOS
# ---------------------------
st.subheader("Integridad de datos (desde SQLite staging)")

if not Path(sqlite_path).exists():
    st.warning("Primero crea el SQLite staging para poder correr checks.")
else:
    c1, c2, c3, c4 = st.columns(4)

    with c1:
        try:
            df_counts = summary_counts_sqlite(sqlite_path)
            st.metric("Tablas", len(df_counts))
            st.dataframe(df_counts, use_container_width=True, hide_index=True)
        except Exception as e:
            st.error(str(e))

    with c2:
        try:
            df_sin = empleados_sin_depto(sqlite_path)
            st.metric("Empleados sin depto", int(df_sin.iloc[0]["sin_depto"]))
            st.dataframe(df_sin, use_container_width=True, hide_index=True)
        except Exception as e:
            st.error(str(e))

    with c3:
        try:
            df_nulls = nulls_criticos(sqlite_path)
            st.dataframe(df_nulls, use_container_width=True, hide_index=True)
        except Exception as e:
            st.error(str(e))

    with c4:
        try:
            df_dup = empleados_duplicados_por_clave(sqlite_path)
            st.metric("Claves duplicadas", int(len(df_dup)))
            st.dataframe(df_dup.head(20), use_container_width=True)
        except Exception as e:
            st.error(str(e))

    st.markdown("### Deptos fuera de rango (deberían ser 001–008)")
    try:
        df_out = deptos_fuera_de_rango(sqlite_path)
        if len(df_out) == 0:
            st.success("OK: no hay deptos fuera de rango.")
        else:
            st.warning("Hay deptos fuera de rango. Revisa antes de migrar.")
            st.dataframe(df_out, use_container_width=True)
    except Exception as e:
        st.error(str(e))

    st.markdown("### Distribución empleados por depto (old)")
    try:
        df_dist = empleados_por_depto(sqlite_path)
        st.dataframe(df_dist, use_container_width=True, hide_index=True)
    except Exception as e:
        st.error(str(e))

    st.markdown("### Distribución empleados por depto normalizado (regla 001–003→1, 004–006→2, 007–008→3)")
    try:
        df_norm = empleados_por_depto_normalizado(sqlite_path)
        st.dataframe(df_norm, use_container_width=True, hide_index=True)
    except Exception as e:
        st.error(str(e))

st.caption("Nota: Esta UI solo extrae y valida (no inserta en dbhrcontrol todavía).")

# ============================================================
#  INTEGRACIÓN: MAPEO DESTINO (Destino ya tiene datos)
# ============================================================
st.divider()
st.header("Mapeo (Destino ya tiene datos)")

# --- Sidebar: destino (NO rompe tu sidebar anterior, solo agrega abajo) ---
with st.sidebar:
    st.subheader("Destino")
    ini_destino = st.text_input("INI Destino", value="config_destino.ini")

tab1, tab2 = st.tabs(["📌 Preparar destino", "🧭 Mapeo empresas y puestos"])

with tab1:
    st.write("Crea tablas map_* en destino y carga catálogos destino para el mapeo.")
    cA, cB, cC = st.columns(3)

    with cA:
        if st.button("Probar conexión Destino"):
            try:
                msg = test_connection(ini_destino)
                st.success(msg)
            except Exception as e:
                st.error(str(e))

    with cB:
        if st.button("Crear tablas map_* en destino"):
            try:
                ensure_map_tables_dest(ini_destino)
                st.success("OK: tablas map_empresas/map_puestos/map_deptos listas.")
            except Exception as e:
                st.error(str(e))

    with cC:
        if st.button("Guardar map_deptos (regla 001-008)"):
            try:
                ensure_map_tables_dest(ini_destino)
                upsert_map_deptos(ini_destino)
                st.success("OK: map_deptos guardado.")
            except Exception as e:
                st.error(str(e))

    if Path(sqlite_path).exists():
        st.info("SQLite staging detectado. Puedes pasar al tab de Mapeo.")
    else:
        st.warning("No existe SQLite staging. Primero exporta a SQLite.")

with tab2:
    if not Path(sqlite_path).exists():
        st.warning("Primero crea SQLite staging (Exportar a SQLite).")
        st.stop()

    # Carga catálogos destino
    try:
        empresas_dst, deptos_dst, puestos_dst = load_dest_catalogs(ini_destino)
    except Exception as e:
        st.error(f"No pude cargar catálogos destino: {e}")
        st.stop()

    # Datos origen desde SQLite
    old_un = sqlite_read(sqlite_path, "SELECT clave, descripcion FROM old_unidadesnegocio ORDER BY clave")
    old_pu = sqlite_read(sqlite_path, "SELECT * FROM old_puestos ORDER BY clave")

    # Normaliza nombres de columnas (quita espacios)
    old_pu.columns = [c.strip() for c in old_pu.columns]

    # Detecta columna depto (puede ser Departamento / departamento / depto / iddepto etc.)
    col_depto = pick_col(old_pu, ["departamento", "Departamento", "depto", "Depto", "iddepto", "IdDepto"])
    if not col_depto:
        st.error(f"No encontré columna de departamento en old_puestos. Columnas disponibles: {list(old_pu.columns)}")
        st.stop()

    old_pu["depto_norm"] = old_pu[col_depto].apply(depto_norm_3digits)
    old_pu["iddepto_new"] = old_pu["depto_norm"].apply(depto_to_new_id)

    # Detecta también clave/descripcion por si vienen con nombres distintos
    col_clave = pick_col(old_pu, ["clave", "Clave"])
    col_desc  = pick_col(old_pu, ["descripcion", "Descripción", "Descripcion", "nombre", "Nombre"])

    if not col_clave or not col_desc:
        st.error(f"No encontré clave/descripcion en old_puestos. Columnas disponibles: {list(old_pu.columns)}")
        st.stop()

    # Nos quedamos con las 3 que necesitamos
    old_pu = old_pu[[col_clave, col_desc, col_depto, "depto_norm", "iddepto_new"]].copy()
    old_pu = old_pu.rename(columns={col_clave:"clave", col_desc:"descripcion", col_depto:"departamento"})

    # Normalizaciones
    old_un["desc_norm"] = old_un["descripcion"].apply(norm_text)
    old_pu["desc_norm"] = old_pu["descripcion"].apply(norm_text)

    mode = st.radio(
        "Modo de mapeo",
        ["Modo 1: Manual 100%", "Modo 2: Semi-auto (sugerir + confirmar)"],
        horizontal=True
    )

    st.subheader("Empresas (old unidadesnegocio → hr_empresas)")
    st.caption("Puedes mapear varias unidades viejas a la misma empresa nueva si aplica.")

    # Construye sugerencias para empresas (semi-auto)
    empresa_options = empresas_dst[["idempresa", "nombre"]].to_records(index=False).tolist()
    empresa_label = {int(i): n for i, n in empresa_options}

    # Cargar maps existentes si ya guardaste antes
    try:
        map_emp_exist, map_pue_exist, map_dep_exist = load_existing_maps(ini_destino)
        exist_emp = {
            str(r.old_unegocio).strip(): (0 if pd.isna(r.idempresa) else int(r.idempresa))
            for r in map_emp_exist.itertuples(index=False)
        }
        exist_pue = {
            str(r.old_puesto).strip(): (0 if pd.isna(r.idpuesto) else int(r.idpuesto))
            for r in map_pue_exist.itertuples(index=False)
        }
    except Exception:
        exist_emp, exist_pue = {}, {}

    empresa_selections = []
    for r in old_un.itertuples(index=False):
        old_clave = str(r.clave).strip()
        old_desc  = str(getattr(r, "descripcion", "") or "").strip()

        suggested = None
        if mode.startswith("Modo 2"):
            best_id, best_score = None, 0.0
            for rr in empresas_dst.itertuples(index=False):
                sc = similarity(old_desc, rr.nombre)
                if sc > best_score:
                    best_score, best_id = sc, int(rr.idempresa)
            if best_score >= 0.60:
                suggested = best_id

        pre = exist_emp.get(old_clave, suggested)

        col1, col2, col3 = st.columns([1, 3, 3])
        with col1:
            st.write(old_clave)
        with col2:
            st.write(old_desc)
        with col3:
            idx_list = [0, -1] + [int(i) for i, _n in empresa_options]
            default_ix = idx_list.index(pre) if pre in idx_list else 0
            chosen = st.selectbox(
                f"Empresa destino para {old_clave}",
                options=idx_list,
                index=default_ix,
                format_func=lambda x: (
                    "— NULL / No migrar —" if int(x) == 0 else
                    "➕ Crear nueva empresa (migrar directo)" if int(x) == -1 else
                    f"{x} - {empresa_label[int(x)]}"
                ),
                key=f"emp_{old_clave}",
            )
            created_id = None
            if int(chosen) == -1:
                if st.button(f"Crear empresa '{old_desc}'", key=f"create_emp_{old_clave}"):
                    try:
                        new_id = create_empresa_dest(
                            ini_destino,
                            old_desc if old_desc else f"UN_{old_clave}",
                        )
                        load_dest_catalogs.clear()
                        created_id = int(new_id)
                        st.success(
                            f"Empresa creada con idempresa={new_id}. Refresca la página o cambia de tab para ver el nuevo catálogo."
                        )
                    except Exception as e:
                        st.error(str(e))

            empresa_selections.append({
                "old_unegocio": old_clave,
                "idempresa": (
                    None if int(chosen) == 0 else
                    (created_id if created_id is not None else (int(chosen) if int(chosen) > 0 else None))
                ),
            })

    st.divider()

    st.subheader("Puestos (old puestos → hr_puestos)")
    st.caption("Por defecto, se filtra por iddepto_new (1/2/3) para evitar matches incorrectos. Puedes habilitar 'Mostrar todos' si necesitas un puesto fuera del depto sugerido.")

    # ✅ Control global
    show_all_puestos = st.toggle("Mostrar todos los puestos (ignorar filtro por depto)", value=False)

    puesto_options_all = puestos_dst[["idpuesto", "iddepto", "nombrepuesto", "nombre_norm"]].copy()

    puesto_selections = []
    for r in old_pu.itertuples(index=False):
        old_clave = str(r.clave).strip()
        old_desc  = str(r.descripcion or "").strip()
        iddepto_new = int(r.iddepto_new) if r.iddepto_new is not None else None

        # Filtrar candidatos por depto (si NO está show_all)
        cand = puesto_options_all
        if (not show_all_puestos) and (iddepto_new in (1, 2, 3)):
            cand = cand[cand["iddepto"] == iddepto_new]

        # Sugerencia
        suggested = None
        best_score = 0.0
        if mode.startswith("Modo 2") and len(cand) > 0:
            for rr in cand.itertuples(index=False):
                sc = similarity(old_desc, rr.nombrepuesto)
                if sc > best_score:
                    best_score, suggested = sc, int(rr.idpuesto)
            if best_score < 0.60:
                suggested = None

        pre = exist_pue.get(old_clave, suggested)

        # Opciones del dropdown (si quedó vacío por alguna razón, cae a todos)
        opts = cand[["idpuesto", "nombrepuesto"]].to_records(index=False).tolist()
        if len(opts) == 0:
            cand = puesto_options_all
            opts = cand[["idpuesto", "nombrepuesto"]].to_records(index=False).tolist()

        opt_ids = [int(x[0]) for x in opts]
        opt_label = {int(x[0]): x[1] for x in opts}

        col1, col2, col3, col4 = st.columns([1, 3, 1, 3])
        with col1:
            st.write(old_clave)
        with col2:
            st.write(old_desc)
        with col3:
            st.write(f"depto→{iddepto_new}")
        with col4:
            default_ix = opt_ids.index(pre) if pre in opt_ids else 0
            chosen = st.selectbox(
                f"Puesto destino para {old_clave}",
                options=opt_ids,
                index=default_ix,
                format_func=lambda x: f"{x} - {opt_label[x]}",
                key=f"pue_{old_clave}",
            )
            puesto_selections.append({"old_puesto": old_clave, "idpuesto": int(chosen)})

    st.divider()

    cS1, cS2, cS3 = st.columns([1, 1, 2])
    with cS1:
        if st.button("Guardar MAP Empresas"):
            try:
                ensure_map_tables_dest(ini_destino)
                df_map = pd.DataFrame(empresa_selections)
                upsert_map_empresas(ini_destino, df_map)
                load_existing_maps.clear()  # limpiar cache
                st.success("OK: map_empresas guardado/actualizado.")
            except Exception as e:
                st.error(str(e))

    with cS2:
        if st.button("Guardar MAP Puestos"):
            try:
                ensure_map_tables_dest(ini_destino)
                df_map = pd.DataFrame(puesto_selections)
                upsert_map_puestos(ini_destino, df_map)
                load_existing_maps.clear()
                st.success("OK: map_puestos guardado/actualizado.")
            except Exception as e:
                st.error(str(e))

    with cS3:
        if st.button("Ver MAPs actuales"):
            try:
                me, mp, md = load_existing_maps(ini_destino)
                st.write("map_empresas:")
                st.dataframe(me, use_container_width=True)
                st.write("map_puestos:")
                st.dataframe(mp, use_container_width=True)
                st.write("map_deptos:")
                st.dataframe(md, use_container_width=True)
            except Exception as e:
                st.error(str(e))
