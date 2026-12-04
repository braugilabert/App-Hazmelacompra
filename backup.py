"""
Copias de seguridad de la base de datos de Hazmelacompra.

Usa la API de copia de SQLite, que es segura aunque la app esté escribiendo en ese momento
(copiar el fichero a mano con la app en marcha puede dar una copia corrupta).

  python backup.py /backups                         # una copia y salir
  python backup.py /backups --cada-horas 24         # en bucle (lo usa docker-compose)
  python backup.py /backups --conservar 14          # guarda las 14 más recientes (por defecto 14)

Cada copia se comprueba con PRAGMA integrity_check antes de darla por buena.
Para restaurar, mira la sección "Copias de seguridad" del README.
"""
import argparse
import gzip
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

PREFIJO = "hazmelacompra-"


def hacer_copia(origen: Path, destino: Path, conservar: int) -> Path:
    if not origen.exists():
        raise SystemExit(f"No existe la base de datos: {origen}")
    destino.mkdir(parents=True, exist_ok=True)
    nombre = f"{PREFIJO}{datetime.now().strftime('%Y%m%d-%H%M%S')}.db.gz"
    final = destino / nombre

    with tempfile.TemporaryDirectory(dir=destino) as tmp:
        copia = Path(tmp) / "copia.db"
        src = sqlite3.connect(f"file:{origen}?mode=ro", uri=True, timeout=30)
        dst = sqlite3.connect(copia)
        try:
            src.backup(dst)
        finally:
            dst.close(); src.close()
        comprobacion = sqlite3.connect(copia)
        try:
            resultado = comprobacion.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            comprobacion.close()
        if resultado != "ok":
            raise SystemExit(f"La copia no pasa la comprobación de integridad: {resultado}")
        parcial = Path(tmp) / "copia.db.gz"
        with open(copia, "rb") as f_in, gzip.open(parcial, "wb", compresslevel=6) as f_out:
            shutil.copyfileobj(f_in, f_out)
        os.replace(parcial, final) if parcial.stat().st_dev == destino.stat().st_dev else shutil.move(parcial, final)

    # Retención: se borran las más antiguas, nunca la que acabamos de crear
    antiguas = sorted(destino.glob(f"{PREFIJO}*.db.gz"))[:-conservar] if conservar > 0 else []
    for vieja in antiguas:
        if vieja != final:
            vieja.unlink()
    return final


def main():
    ap = argparse.ArgumentParser(description="Copia de seguridad de la base de datos de Hazmelacompra")
    ap.add_argument("destino", type=Path, help="carpeta donde guardar las copias")
    ap.add_argument("--db", type=Path, default=Path(os.environ.get("HAZMELACOMPRA_DB", "hazmelacompra.db")))
    ap.add_argument("--conservar", type=int, default=14, help="cuántas copias mantener (por defecto 14)")
    ap.add_argument("--cada-horas", type=float, default=0, help="repetir cada N horas (0 = una sola vez)")
    a = ap.parse_args()

    while True:
        try:
            f = hacer_copia(a.db, a.destino, a.conservar)
            print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] copia creada: {f.name} ({f.stat().st_size / 1024:.0f} KB)", flush=True)
        except (SystemExit, Exception) as e:
            print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] ERROR en la copia: {e}", file=sys.stderr, flush=True)
            if not a.cada_horas:
                raise
        if not a.cada_horas:
            return
        time.sleep(a.cada_horas * 3600)


if __name__ == "__main__":
    main()
