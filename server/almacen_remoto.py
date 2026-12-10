"""Which remote byte store the environment names: Cloudflare R2 or Supabase.

One choice shared by the hosted server, scripts/verificar_archivos.py (through
server.recuperacion) and scripts/restaurar_archivos.py, so all three always
talk to the same store for the same environment.

- Only R2 settings present: the R2 store.
- Only Supabase settings present: the Supabase store (until the migration ends).
- Both present: no store, and a warning. A switch between providers is an
  explicit operator step (remove the old variables), never a silent preference,
  so a restore or a deployment cannot write to the store it did not mean.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping

from . import almacen_r2, almacen_supabase
from .almacen_r2 import FabricaAlmacen

_registro = logging.getLogger(__name__)

_SUPABASE = (almacen_supabase.ENV_URL, almacen_supabase.ENV_KEY, almacen_supabase.ENV_BUCKET)


def proveedor(environ: Mapping[str, str]) -> str | None:
    """"r2", "supabase", "ambos" or None, by which settings are present."""
    r2 = almacen_r2.configurado(environ)
    supabase = any((environ.get(n) or "").strip() for n in _SUPABASE)
    if r2 and supabase:
        return "ambos"
    return "r2" if r2 else "supabase" if supabase else None


def fabrica_desde_entorno(environ: Mapping[str, str]) -> FabricaAlmacen | None:
    """A factory for the store the environment names, or None (see the module docstring)."""
    elegido = proveedor(environ)
    if elegido == "ambos":
        _registro.warning("almacen: hay variables de R2 y de Supabase a la vez; quita las del"
                          " proveedor que ya no se usa (ARA_MAP_ARCHIVOS_SUPABASE_* o"
                          " ARA_MAP_ARCHIVOS_R2_*)")
        return None
    if elegido == "r2":
        return almacen_r2.fabrica_desde_entorno(environ)
    return almacen_supabase.fabrica_desde_entorno(environ)


__all__ = ["fabrica_desde_entorno", "proveedor"]
