"""Read-only export of learned grid rows before a format migration.

The SQL restores only the backed-up region rows. Run a restore only while
Frigate is stopped; this tool never stops, restarts, or writes to Frigate.
Keep the export private because its historical values belong to the device.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile


def backup(database: Path, output: Path) -> dict:
    database = database.resolve(strict=True)
    if output.exists():
        raise FileExistsError(output)
    digest = hashlib.sha256()
    rows = 0
    temporary = None
    try:
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as connection:
            connection.execute("BEGIN")
            columns = {
                row[1] for row in connection.execute("PRAGMA table_info(regions)")
            }
            if not {"camera", "grid", "last_update"} <= columns:
                raise ValueError("Expected Frigate regions table is missing")
            cursor = connection.execute(
                "SELECT quote(camera), quote(grid), quote(last_update) FROM regions ORDER BY camera"
            )
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=output.parent,
                prefix=".region-grid-backup-",
                delete=False,
            ) as stream:
                temporary = Path(stream.name)
                os.fchmod(stream.fileno(), 0o600)

                def write(text):
                    data = text.encode("utf-8")
                    digest.update(data)
                    stream.write(data)

                write(
                    "-- Private Frigate learned region-grid backup. Restore only with Frigate stopped.\nBEGIN IMMEDIATE;\n"
                )
                for camera, grid, last_update in cursor:
                    write(
                        "INSERT INTO regions(camera,grid,last_update) VALUES ("
                        + camera
                        + ","
                        + grid
                        + ","
                        + last_update
                        + ") ON CONFLICT(camera) DO UPDATE SET grid=excluded.grid,last_update=excluded.last_update;\n"
                    )
                    rows += 1
                write("COMMIT;\n")
                stream.flush()
                os.fsync(stream.fileno())
            connection.rollback()
        # Link publishes a complete backup atomically and refuses overwrite.
        os.link(temporary, output)
        return {
            "cameras": rows,
            "bytes": output.stat().st_size,
            "sha256": digest.hexdigest(),
            "mode": "read_only_database_export",
            "restart": False,
        }
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    print(json.dumps(backup(args.database, args.output)))


if __name__ == "__main__":
    main()
