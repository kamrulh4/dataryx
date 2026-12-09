"""Check that the bundled ADBC drivers load (run from src/ in the Windows build).

Each driver is asked to connect to a closed local port: a connection error
means the driver library (and, for Db2, IBM's CLI library) loaded fine; a
"driver is not available" error means it didn't, and the build should stop.
"""

import sys

sys.path.insert(0, ".")
sys.path.append("core")

from pydantic import SecretStr  # noqa: E402

from core.dataryx.sources.external_sources.sql_source import adbc_support  # noqa: E402
from core.dataryx.sources.external_sources.sql_source.utils import construct_sql_uri  # noqa: E402

DRIVERS = (("oracle", "oracle"), ("postgres", "postgresql"), ("db2", "db2"), ("mssql", "mssql"))

problems = []
for db_type, name in DRIVERS:
    path = adbc_support._bundled_driver_path(name)
    if path is None:
        problems.append(f"{name}: not found in adbc_drivers/{name}")
        continue
    uri = construct_sql_uri(
        database_type=db_type,
        host="127.0.0.1",
        port=1,
        database="check",
        username="check",
        password=SecretStr("check"),
    )
    try:
        adbc_support.connect(uri)
        problems.append(f"{name}: connected to a closed port, unexpected")
    except Exception as ex:
        if "is not available" in str(ex):
            problems.append(f"{name}: driver did not load: {ex.__cause__}")
        else:
            print(f"OK {name}: loaded {path} (expected connection error: {str(ex)[:100]})")

if problems:
    print("\n".join(problems))
    sys.exit(1)
print("All ADBC drivers load.")
