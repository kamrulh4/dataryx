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
        import ibm_db  # noqa: F401  (only to find its folder)

        bin_dir = Path(ibm_db.__file__).resolve().parent / "clidriver" / "bin"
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
