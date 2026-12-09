"""ADBC driver support (replaces ConnectorX as the "fast" driver).

Connections are stored with a SQLAlchemy URI; this module turns that URI into
what each ADBC driver expects and finds the driver library.

Drivers come from the ADBC Driver Foundry (installed with `dbc install`). The
Windows build copies them into <app>/adbc_drivers/<name>/; during development
the driver manager finds the ones installed by dbc on the machine.
"""

import os
import sys
from pathlib import Path
from urllib.parse import quote

from sqlalchemy.engine import make_url

from core.configs import logger

# SQLAlchemy backend name -> ADBC driver name
_ADBC_DRIVERS = {
    "oracle": "oracle",
    "postgresql": "postgresql",
    "db2": "db2",
    "ibm_db_sa": "db2",
    "mssql": "mssql",
}

_SHARED_LIB_SUFFIXES = (".dll", ".so", ".dylib")

# src/ (or the packaged app folder), where the build puts adbc_drivers/
_APP_ROOT = Path(__file__).resolve().parents[5]


def normalize_driver(driver: str | None) -> str:
    """Saved connections may still say "connectorx"; ADBC replaced it."""
    if driver == "connectorx":
        return "adbc"
    return driver or "sqlalchemy"


def adbc_driver_name(sqlalchemy_uri: str) -> str | None:
    """The ADBC driver for this connection, or None if ADBC doesn't cover it."""
    try:
        backend = make_url(sqlalchemy_uri).get_backend_name()
    except Exception:
        return None
    return _ADBC_DRIVERS.get(backend)


def unsupported_reason(sqlalchemy_uri: str) -> str | None:
    """Why this connection can't use ADBC (the caller then uses SQLAlchemy)."""
    name = adbc_driver_name(sqlalchemy_uri)
    if name is None:
        return "ADBC is not available for this database type"
    if name == "oracle" and "sid" in make_url(sqlalchemy_uri).query:
        return "the ADBC Oracle driver needs a Service Name, not a SID"
    return None


def build_adbc_uri(sqlalchemy_uri: str) -> str:
    """Connection string in the form the ADBC driver expects."""
    url = make_url(sqlalchemy_uri)
    name = adbc_driver_name(sqlalchemy_uri)
    user = url.username or ""
    password = url.password or ""
    host = url.host or ""
    port = f":{url.port}" if url.port else ""

    if name == "db2":
        # Db2 CLI connection string
        parts = {
            "DATABASE": url.database or "",
            "HOSTNAME": host,
            "PORT": str(url.port or 50000),
            "PROTOCOL": "TCPIP",
            "UID": user,
            "PWD": password,
        }
        return ";".join(f"{k}={v}" for k, v in parts.items()) + ";"

    credentials = ""
    if user:
        credentials = quote(user, safe="")
        if password:
            credentials += ":" + quote(password, safe="")
        credentials += "@"

    if name == "oracle":
        service = url.query.get("service_name") or url.database or ""
        return f"oracle://{credentials}{host}{port}/{service}"
    if name == "postgresql":
        return f"postgresql://{credentials}{host}{port}/{url.database or ''}"
    if name == "mssql":
        return f"sqlserver://{credentials}{host}{port}?database={quote(url.database or '', safe='')}"
    raise ValueError(f"ADBC is not available for {url.get_backend_name()}")


_NUMERIC_TYPE_NAMES = ("numeric", "decimal", "number")


def _numeric_scale(metadata: dict | None) -> int | None:
    """Scale from a Postgres typmod (numeric(p,s) -> ((p << 16) | s) + 4)."""
    try:
        typmod = int((metadata or {}).get(b"POSTGRESQL:typmod", b"-1"))
    except ValueError:
        return None
    if typmod < 4:
        return None
    return (typmod - 4) & 0xFFFF


def arrow_to_polars(table):
    """Arrow table from an ADBC driver -> Polars DataFrame.

    Some drivers send types Arrow has no native match for as "opaque" columns
    holding text (Postgres numeric arrives as "1.50"). Unwrap them, and turn
    numeric ones into Decimal so they match what the SQLAlchemy driver gives.
    """
    import polars as pl
    import pyarrow as pa

    columns, fields, decimals = [], [], {}
    for index, field in enumerate(table.schema):
        column = table.column(index)
        if isinstance(field.type, pa.BaseExtensionType):
            storage_type = field.type.storage_type
            column = pa.chunked_array([chunk.storage for chunk in column.chunks], type=storage_type)
            type_name = (getattr(field.type, "type_name", "") or "").lower()
            if type_name in _NUMERIC_TYPE_NAMES and pa.types.is_string(storage_type):
                decimals[field.name] = _numeric_scale(field.metadata)
            field = pa.field(field.name, storage_type, field.nullable, field.metadata)
        columns.append(column)
        fields.append(field)
    df = pl.from_arrow(pa.Table.from_arrays(columns, schema=pa.schema(fields)))

    for name, scale in decimals.items():
        if scale is None:
            # Unconstrained numeric: use the most decimals in the data.
            scale = (
                df[name].str.split(".").list.get(1, null_on_oob=True).str.len_chars().max() or 0
            )
        # strict=False: values Decimal can't hold (e.g. 'NaN') become null
        # instead of failing the whole read.
        df = df.with_columns(pl.col(name).cast(pl.Decimal(38, min(int(scale), 37)), strict=False))

    # The SQLAlchemy driver gives Int64/Float64; use the same widths so a flow
    # (e.g. a Join key) behaves the same whichever driver the connection uses.
    widen = {
        name: pl.Int64 if dtype.is_integer() else pl.Float64
        for name, dtype in df.schema.items()
        if (dtype.is_integer() and dtype != pl.Int64 and dtype != pl.UInt64) or dtype == pl.Float32
    }
    if widen:
        df = df.cast(widen)
    return df


def _bundled_driver_path(name: str) -> str | None:
    folder = _APP_ROOT / "adbc_drivers" / name
    if not folder.is_dir():
        return None
    for path in sorted(folder.iterdir()):
        if path.suffix.lower() in _SHARED_LIB_SUFFIXES:
            return str(path)
    return None


def _prepare_db2_cli() -> None:
    """The Db2 ADBC driver needs IBM's CLI library; use the one ibm_db ships."""
    if sys.platform != "win32":
        return
    try:
        # Find ibm_db's folder without importing it: on Windows the import
        # itself fails until clidriver\bin is on the DLL path (as in main.py).
        import importlib.util

        spec = importlib.util.find_spec("ibm_db")
        if spec is None or not spec.origin:
            return
        bin_dir = Path(spec.origin).resolve().parent / "clidriver" / "bin"
        if bin_dir.is_dir() and str(bin_dir) not in os.environ.get("PATH", ""):
            os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")
            if hasattr(os, "add_dll_directory"):
                os.add_dll_directory(str(bin_dir))
    except Exception as ex:
        logger.warning(f"Could not set up the Db2 CLI driver for ADBC: {ex}")


def connect(sqlalchemy_uri: str):
    """Open an ADBC DB-API connection for a stored SQLAlchemy URI."""
    from adbc_driver_manager import dbapi

    name = adbc_driver_name(sqlalchemy_uri)
    if name is None:
        raise ValueError("ADBC is not available for this database type")
    if name == "db2":
        _prepare_db2_cli()
    driver = _bundled_driver_path(name) or name
    try:
        return dbapi.connect(driver=driver, db_kwargs={"uri": build_adbc_uri(sqlalchemy_uri)})
    except Exception as ex:
        message = str(ex).lower()
        if "could not load" in message or ("not found" in message and "driver" in message):
            raise RuntimeError(
                f"The ADBC {name} driver is not available. Use the SQLAlchemy driver for this connection."
            ) from ex
        raise
