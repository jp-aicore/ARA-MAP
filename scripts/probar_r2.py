"""Check the storage contract against a real, EMPTY Cloudflare R2 bucket.

Run once by the operator after creating the bucket and its API token, and
before copying any attachment into it:

    export ARA_MAP_ARCHIVOS_R2_URL=...        # https://<cuenta>.r2.cloudflarestorage.com
    export ARA_MAP_ARCHIVOS_R2_KEY_ID=...
    export ARA_MAP_ARCHIVOS_R2_SECRET=...
    export ARA_MAP_ARCHIVOS_R2_BUCKET=...
    python3 scripts/probar_r2.py [--grande]

It writes a few objects under fresh random keys (temporal/prueba-... and
final/prueba-.../...), checks what the application relies on (whole
replacement of staging objects, create-only final objects, one winner for two
racing copies, bounded reads, listing, exact deletion) and deletes every
object it wrote. --grande also round-trips a 25 MiB object, the largest
attachment the site accepts.

It refuses a bucket that already holds final objects, so it never runs next to
real attachments. Nothing is printed but check names and results: no key,
secret or URL.

Exit codes: 0 every check passed; 1 a check failed; 2 usage or configuration error.
"""

from __future__ import annotations

import argparse
import os
import secrets
import sys
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

MIB = 1024 * 1024


def _contenido(almacen: Any, clave: str, limite: int) -> bytes:
    with almacen.leer(clave, limite) as lectura:
        return b"".join(lectura)


def _trozos(datos: bytes) -> list[bytes]:
    return [datos[i:i + MIB] for i in range(0, len(datos), MIB)] or [b""]


def comprobar(almacen: Any, grande: bool = False,
              informar: Callable[[str, bool], None] | None = None) -> bool:
    """Run every check; returns True when all passed. Always cleans up what it wrote."""
    from server.almacen import ColisionError, LimiteExcedidoError

    etiqueta = "prueba-" + secrets.token_hex(6)
    temporal, temporal_b = f"temporal/{etiqueta}", f"temporal/{etiqueta}-b"
    final, final_carrera = f"final/{etiqueta}/n1", f"final/{etiqueta}/n2"
    escritas = [temporal, temporal_b, final, final_carrera]
    resultados: list[bool] = []

    def revisar(nombre: str, prueba: Callable[[], bool]) -> None:
        try:
            ok = bool(prueba())
        except Exception as exc:          # a failed check, never a crash halfway
            ok = False
            nombre += f" ({type(exc).__name__})"
        resultados.append(ok)
        if informar is not None:
            informar(nombre, ok)

    primero, segundo = secrets.token_bytes(4096), secrets.token_bytes(5000)

    def staging() -> bool:
        return (almacen.guardar_temporal(temporal, _trozos(primero), MIB) == len(primero)
                and almacen.tamano_de(temporal) == len(primero)
                and _contenido(almacen, temporal, MIB) == primero)

    def reemplazo() -> bool:
        almacen.guardar_temporal(temporal, _trozos(segundo), MIB)
        return _contenido(almacen, temporal, MIB) == segundo

    def copia() -> bool:
        return (almacen.copiar(temporal, final, MIB) == len(segundo)
                and _contenido(almacen, final, MIB) == segundo)

    def sin_sobrescribir() -> bool:
        almacen.guardar_temporal(temporal, [b"otro contenido"], MIB)
        try:
            almacen.copiar(temporal, final, MIB)
        except ColisionError:
            return _contenido(almacen, final, MIB) == segundo
        return False

    def carrera() -> bool:
        almacen.guardar_temporal(temporal_b, [b"carrera"], MIB)
        ganadores: list[str] = []
        errores: list[BaseException] = []

        def intentar() -> None:
            try:
                almacen.copiar(temporal_b, final_carrera, MIB)
                ganadores.append("si")
            except ColisionError:
                pass
            except BaseException as exc:
                errores.append(exc)

        hilos = [threading.Thread(target=intentar) for _ in range(2)]
        for hilo in hilos:
            hilo.start()
        for hilo in hilos:
            hilo.join()
        return len(ganadores) == 1 and not errores

    def limite() -> bool:
        try:
            almacen.leer(final, 10)
        except LimiteExcedidoError:
            return True
        return False

    def listado() -> bool:
        temporales = {m.clave for m in almacen.listar("temporal/")}
        finales = {m.clave: m.tamano for m in almacen.listar(f"final/{etiqueta}/")}
        return ({temporal, temporal_b} <= temporales
                and finales == {final: len(segundo), final_carrera: len(b"carrera")})

    def archivo_grande() -> bool:
        datos = secrets.token_bytes(25 * MIB)
        almacen.guardar_temporal(temporal, _trozos(datos), 25 * MIB)
        return _contenido(almacen, temporal, 25 * MIB) == datos

    try:
        revisar("guardar y leer un temporal", staging)
        revisar("reemplazar un temporal completo", reemplazo)
        revisar("copiar a un final", copia)
        revisar("un final nunca se sobrescribe", sin_sobrescribir)
        revisar("dos copias simultáneas: un solo ganador", carrera)
        revisar("lectura limitada", limite)
        revisar("listar", listado)
        if grande:
            revisar("archivo de 25 MiB", archivo_grande)
    finally:
        def limpiar() -> bool:
            borrados = [almacen.borrar(clave) for clave in escritas]
            return all(almacen.tamano_de(clave) is None for clave in escritas) and any(borrados)
        revisar("borrar lo escrito", limpiar)
    return all(resultados)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Prueba un bucket R2 vacío antes de usarlo.")
    parser.add_argument("--grande", action="store_true", help="también un archivo de 25 MiB")
    args = parser.parse_args(argv)

    from server import almacen_r2
    from server.almacen import AlmacenError

    fabrica = almacen_r2.fabrica_desde_entorno(os.environ)
    if fabrica is None:
        print("Error: faltan o son inválidas las variables ARA_MAP_ARCHIVOS_R2_*.",
              file=sys.stderr)
        return 2
    almacen = fabrica()
    try:
        if next(iter(almacen.listar("final/")), None) is not None:
            print("Error: el bucket ya tiene archivos; esta prueba es sólo para uno vacío.",
                  file=sys.stderr)
            return 2
    except AlmacenError as exc:
        detalle = getattr(exc, "proveedor", None) or exc.codigo
        print(f"Error: no se pudo leer el bucket ({detalle}).", file=sys.stderr)
        return 2

    def informar(nombre: str, ok: bool) -> None:
        print(f"{'OK   ' if ok else 'FALLA'} {nombre}")

    return 0 if comprobar(almacen, args.grande, informar) else 1


if __name__ == "__main__":
    raise SystemExit(main())
