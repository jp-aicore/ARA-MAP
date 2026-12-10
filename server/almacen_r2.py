"""Cloudflare R2 private bucket as an `Almacen`, through its S3-compatible API.

R2 is only the byte store here: no public bucket, custom domain, presigned or
public URL. The application authorizes every request before this module is
reached; the access key can read and write the whole bucket, so nothing in
this module is an authorization decision.

No SDK: requests are signed with AWS Signature Version 4 using the standard
library (hmac, hashlib) and sent with http.client, so the hosted image needs
no new dependency. Provider calls, all path-style on one bucket:

    PUT    /<bucket>/<key>                       staging replacement
    PUT    /<bucket>/<key>  If-None-Match: *     create-only final object
    GET    /<bucket>/<key>                       bounded read
    HEAD   /<bucket>/<key>                       size of one object
    DELETE /<bucket>/<key>                       exact-key deletion
    GET    /<bucket>?list-type=2&prefix=...      lazy, paginated listing

How the contract is met (the same shape as the Supabase adapter):

- Every incoming or outgoing object is first written whole to an anonymous
  temporary file (disposable scratch, never authoritative), so limits, chunk
  validation and input failures are settled before anything is published and
  a reader never sees provider bytes that were not counted against its limit.
  The upload's SHA-256 is computed while spooling and signed, so the provider
  rejects a body that changed in transit.
- `guardar_temporal` publishes with a plain PUT: R2 replaces the object as a
  whole. `copiar` snapshots the staging object and PUTs it with
  `If-None-Match: *`: R2 refuses an existing key with 412 and, for concurrent
  writers, lets at most one succeed. That is the only collision check.
- A write whose answer was lost (transport failure, 5xx) raises
  ResultadoInciertoError: the object may exist.
- `borrar` asks HEAD first, because S3 DELETE answers 204 whether or not the
  object existed. A concurrent delete between both calls can make two callers
  report True; the callers only use the answer for counts and logs.

Not established by this module's tests, which use a local fake of the S3 API:
R2's real error bodies, 20/25 MiB transfers through the host and quota
answers. scripts/probar_r2.py checks the contract against a real, empty
bucket before the switch.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import logging
import re
import ssl
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import suppress
from datetime import datetime, timezone
from typing import Any, BinaryIO
from urllib.parse import quote, urlsplit

from .almacen import (
    BLOQUE_LECTURA,
    FINAL,
    TEMPORAL,
    Almacen,
    AlmacenError,
    Bloque,
    ColisionError,
    FalloAlmacenError,
    Lectura,
    LimiteExcedidoError,
    Metadato,
    ObjetoAusenteError,
    ResultadoInciertoError,
    _bloques_validos,
    _como_bytes,
    _partes_de_prefijo,
    _validar_limite,
    _validar_tamano_bloque,
    partes_de_clave,
)

ENV_URL = "ARA_MAP_ARCHIVOS_R2_URL"
ENV_KEY_ID = "ARA_MAP_ARCHIVOS_R2_KEY_ID"
ENV_SECRET = "ARA_MAP_ARCHIVOS_R2_SECRET"
ENV_BUCKET = "ARA_MAP_ARCHIVOS_R2_BUCKET"

REGION = "auto"             # R2 accepts only "auto" (us-east-1 is an alias)
SERVICIO = "s3"
_VACIO = hashlib.sha256(b"").hexdigest()
_PAGINA = 1000
_BUCKET = re.compile(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]")
_CREDENCIAL = re.compile(r"[\x21-\x7e]{1,256}")
_LOCALES = {"localhost", "127.0.0.1", "::1"}
_CUERPO_ERROR_MAX = 8 * 1024
_LISTADO_MAX = 8 * 1024 * 1024
# Seconds for each connect or socket read/write, not for a whole transfer.
# ponytail: no total deadline per call, as in the Supabase adapter.
_ESPERA = 60.0

_registro = logging.getLogger(__name__)

FabricaAlmacen = Callable[[], Almacen]


# ------------------------------------------------------------------- signing

def _hmac(clave: bytes, texto: str) -> bytes:
    return hmac.new(clave, texto.encode("utf-8"), hashlib.sha256).digest()


def _codificar(texto: str, *, barra: bool) -> str:
    """RFC 3986 encoding as SigV4 wants it: only A-Z a-z 0-9 - _ . ~ stay as they are."""
    return quote(texto, safe="/-_.~" if barra else "-_.~")


def firmar(metodo: str, ruta: str, consulta: Mapping[str, str], cabeceras: Mapping[str, str],
           hash_cuerpo: str, *, key_id: str, secreto: str, momento: datetime) -> str:
    """The Authorization header value for one request (AWS Signature Version 4).

    `ruta` is the decoded path ("/bucket/key"), `cabeceras` every header that
    is signed (host and x-amz-date included). S3 paths are encoded once.
    """
    fecha = momento.strftime("%Y%m%d")
    instante = momento.strftime("%Y%m%dT%H%M%SZ")
    nombres = sorted(n.lower() for n in cabeceras)
    valores = {n.lower(): " ".join(str(v).split()) for n, v in cabeceras.items()}
    canonica = "\n".join([
        metodo,
        _codificar(ruta, barra=True),
        "&".join(f"{_codificar(k, barra=False)}={_codificar(v, barra=False)}"
                 for k, v in sorted(consulta.items())),
        "".join(f"{n}:{valores[n]}\n" for n in nombres),
        ";".join(nombres),
        hash_cuerpo,
    ])
    alcance = f"{fecha}/{REGION}/{SERVICIO}/aws4_request"
    texto = "\n".join(["AWS4-HMAC-SHA256", instante, alcance,
                       hashlib.sha256(canonica.encode("utf-8")).hexdigest()])
    clave = _hmac(("AWS4" + secreto).encode("utf-8"), fecha)
    for parte in (REGION, SERVICIO, "aws4_request"):
        clave = _hmac(clave, parte)
    firma = hmac.new(clave, texto.encode("utf-8"), hashlib.sha256).hexdigest()
    return (f"AWS4-HMAC-SHA256 Credential={key_id}/{alcance},"
            f" SignedHeaders={';'.join(nombres)}, Signature={firma}")


# --------------------------------------------------------------------- errors

def _entero(valor: object) -> int | None:
    try:
        return int(str(valor))
    except ValueError:
        return None


def _codigo_de_error(cuerpo: bytes) -> str:
    """The <Code> of an S3 error body, or "" (never its message, which can echo the key)."""
    with suppress(ET.ParseError, ValueError):
        raiz = ET.fromstring(cuerpo)
        for nodo in raiz.iter():
            if nodo.tag.rsplit("}", 1)[-1] == "Code" and nodo.text:
                return re.sub(r"[^0-9A-Za-z_-]", "", nodo.text)[:40]
    return ""


def _error_de_status(status: int, codigo: str, *, escritura: bool) -> AlmacenError:
    """The storage error for one provider answer. `escritura`: the call sent an object."""
    etiqueta = f"{status}/{codigo or '-'}"
    # A missing bucket is also a 404; only a missing OBJECT is an absent object.
    if status == 404 and codigo in ("NoSuchKey", ""):
        return ObjetoAusenteError()
    if status == 412:
        return ColisionError()
    if escritura and status >= 500:
        return ResultadoInciertoError(proveedor=etiqueta)       # e.g. a gateway timeout
    return FalloAlmacenError(reintentar=status in (408, 429) or status >= 500,
                             proveedor=etiqueta)


def _registrar(operacion: str, error: AlmacenError) -> None:
    """One sanitized line per provider failure: operation, class and status/code."""
    if isinstance(error, FalloAlmacenError):
        _registro.warning("almacen r2: %s falló (%s, proveedor=%s, reintentar=%s)",
                          operacion, error.codigo, error.proveedor, error.reintentar)


# ------------------------------------------------------------------- reading

def _escribir_todo(archivo: Any, datos: bytes) -> None:
    vista = memoryview(datos)
    while vista:
        vista = vista[archivo.write(vista):]


class _LecturaTemporal(Lectura):
    """A fully downloaded, already bounded object served from scratch space."""

    def __init__(self, archivo: Any, tamano: int, bloque: int) -> None:
        self._archivo: Any = archivo
        self.tamano = tamano
        self._bloque = bloque

    def __next__(self) -> bytes:
        if self._archivo is None:
            raise StopIteration
        datos: bytes = self._archivo.read(self._bloque)
        if not datos:
            self.close()
            raise StopIteration
        return datos

    def close(self) -> None:
        archivo, self._archivo = self._archivo, None
        if archivo is not None:
            archivo.close()

    @property
    def cerrada(self) -> bool:
        return self._archivo is None

    def __del__(self) -> None:
        self.close()


# --------------------------------------------------------------------- store

def _contexto_tls() -> ssl.SSLContext:
    """Verified TLS. Uses certifi's CA bundle when installed (a python.org macOS
    Python may have no usable system store), else the system's."""
    try:
        import certifi
    except ImportError:
        return ssl.create_default_context()
    return ssl.create_default_context(cafile=certifi.where())


class AlmacenR2:
    """One private R2 bucket. Thread-safe: every call opens its own connection.

    ponytail: one TLS handshake per call; pool connections if file traffic grows.
    """

    def __init__(self, url: str, key_id: str, secreto: str, bucket: str,
                 contexto: ssl.SSLContext | None = None) -> None:
        partes = urlsplit(url)
        self._https = partes.scheme == "https"
        self._servidor = partes.hostname or ""
        self._puerto = partes.port
        self._host = partes.netloc         # the Host header, exactly as signed
        self._key_id = key_id
        self._secreto = secreto
        self._bucket = bucket
        self._contexto = (contexto or _contexto_tls()) if self._https else None

    def close(self) -> None:
        """Nothing is held between calls."""

    # -- one signed request

    def _conexion(self) -> http.client.HTTPConnection:
        if self._https:
            return http.client.HTTPSConnection(
                self._servidor, self._puerto, timeout=_ESPERA, blocksize=BLOQUE_LECTURA,
                context=self._contexto)
        return http.client.HTTPConnection(self._servidor, self._puerto, timeout=_ESPERA,
                                          blocksize=BLOQUE_LECTURA)

    def _enviar(self, metodo: str, clave: str | None, *,
                consulta: Mapping[str, str] | None = None,
                cuerpo: BinaryIO | None = None, tamano: int = 0, hash_cuerpo: str = _VACIO,
                extra: Mapping[str, str] | None = None,
                ) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        """Send one request; the caller reads the response and closes the connection.

        Transport failures propagate as OSError or http.client.HTTPException.
        """
        consulta = dict(consulta or {})
        ruta = f"/{self._bucket}" + (f"/{clave}" if clave is not None else "")
        momento = datetime.now(timezone.utc)
        firmadas = {"host": self._host, "x-amz-content-sha256": hash_cuerpo,
                    "x-amz-date": momento.strftime("%Y%m%dT%H%M%SZ"), **(extra or {})}
        cabeceras = {**firmadas, "Authorization": firmar(
            metodo, ruta, consulta, firmadas, hash_cuerpo,
            key_id=self._key_id, secreto=self._secreto, momento=momento)}
        if metodo == "PUT":
            cabeceras["Content-Length"] = str(tamano)    # never chunked: S3 refuses it
        destino = _codificar(ruta, barra=True)
        if consulta:
            destino += "?" + "&".join(f"{_codificar(k, barra=False)}={_codificar(v, barra=False)}"
                                      for k, v in sorted(consulta.items()))
        conexion = self._conexion()
        try:
            conexion.request(metodo, destino, body=cuerpo, headers=cabeceras)
            return conexion, conexion.getresponse()
        except BaseException:
            conexion.close()
            raise

    @staticmethod
    def _error(respuesta: http.client.HTTPResponse, *, escritura: bool) -> AlmacenError:
        cuerpo = b""
        with suppress(Exception):
            cuerpo = respuesta.read(_CUERPO_ERROR_MAX)
        return _error_de_status(respuesta.status, _codigo_de_error(cuerpo), escritura=escritura)

    # -- transfers through scratch space

    def _descargar(self, clave: str, limite: int) -> tuple[Any, int]:
        """The whole object in an anonymous temporary file, or an error.

        Nothing is returned unless the complete body fit in `limite`, whatever
        the provider's metadata claims.
        """
        archivo = tempfile.TemporaryFile(buffering=0)   # noqa: SIM115 - handed to the caller
        conexion = None
        try:
            conexion, respuesta = self._enviar("GET", clave, extra={"cache-control": "no-cache"})
            if respuesta.status != 200:
                raise self._error(respuesta, escritura=False)
            declarado = _entero(respuesta.getheader("content-length"))
            if declarado is not None and declarado > limite:
                raise LimiteExcedidoError(limite)
            total = 0
            while True:
                datos = respuesta.read(BLOQUE_LECTURA)
                if not datos:
                    break
                total += len(datos)
                if total > limite:
                    raise LimiteExcedidoError(limite)
                _escribir_todo(archivo, datos)
            if declarado is not None and total != declarado:
                raise FalloAlmacenError("El archivo llegó incompleto.")
            archivo.seek(0)
            return archivo, total
        except AlmacenError as exc:
            archivo.close()
            _registrar("leer", exc)
            raise
        except Exception as exc:
            archivo.close()
            error = FalloAlmacenError(proveedor="transporte")
            _registrar("leer", error)
            raise error from exc
        except BaseException:
            archivo.close()
            raise
        finally:
            if conexion is not None:
                conexion.close()

    def _subir(self, clave: str, archivo: Any, tamano: int, hash_cuerpo: str, *,
               reemplazar: bool) -> None:
        archivo.seek(0)
        extra = {"content-type": "application/octet-stream"}
        if not reemplazar:
            extra["if-none-match"] = "*"
        conexion = None
        try:
            conexion, respuesta = self._enviar("PUT", clave, cuerpo=archivo, tamano=tamano,
                                               hash_cuerpo=hash_cuerpo, extra=extra)
            if respuesta.status != 200:
                error = self._error(respuesta, escritura=True)
                if reemplazar and isinstance(error, ColisionError):    # no precondition sent
                    error = FalloAlmacenError(reintentar=False, proveedor="412/inesperado")
                raise error
            respuesta.read(_CUERPO_ERROR_MAX)
        except AlmacenError as exc:
            _registrar("subir", exc)
            raise
        except Exception as exc:        # sent, answer lost: it may have been stored
            error = ResultadoInciertoError(proveedor="transporte")
            _registrar("subir", error)
            raise error from exc
        finally:
            if conexion is not None:
                conexion.close()

    def _quitar(self, clave: str) -> None:
        """DELETE one key. S3 answers 204 whether or not it existed."""
        conexion = None
        try:
            conexion, respuesta = self._enviar("DELETE", clave)
            if respuesta.status not in (200, 204):
                error = self._error(respuesta, escritura=False)
                if not isinstance(error, ObjetoAusenteError):
                    raise error
            respuesta.read(_CUERPO_ERROR_MAX)
        except AlmacenError as exc:
            _registrar("borrar", exc)
            raise
        except Exception as exc:
            error = FalloAlmacenError(proveedor="transporte")
            _registrar("borrar", error)
            raise error from exc
        finally:
            if conexion is not None:
                conexion.close()

    # -- operations

    def guardar_temporal(self, clave: str, bloques: Iterable[Bloque], limite: int) -> int:
        partes_de_clave(clave, TEMPORAL)
        _validar_limite(limite)
        bloques = _bloques_validos(bloques)
        with tempfile.TemporaryFile(buffering=0) as archivo:
            total = 0
            resumen = hashlib.sha256()
            for bloque in bloques:
                datos = _como_bytes(bloque)
                total += len(datos)
                if total > limite:
                    raise LimiteExcedidoError(limite)
                resumen.update(datos)
                _escribir_todo(archivo, datos)
            self._subir(clave, archivo, total, resumen.hexdigest(), reemplazar=True)
        return total

    def copiar(self, origen: str, destino: str, limite: int) -> int:
        partes_de_clave(origen, TEMPORAL)
        partes_de_clave(destino, FINAL)
        _validar_limite(limite)
        archivo, total = self._descargar(origen, limite)
        with archivo:
            resumen = hashlib.sha256()
            while True:
                datos = archivo.read(BLOQUE_LECTURA)
                if not datos:
                    break
                resumen.update(datos)
            self._subir(destino, archivo, total, resumen.hexdigest(), reemplazar=False)
        return total

    def leer(self, clave: str, limite: int, bloque: int = BLOQUE_LECTURA) -> Lectura:
        partes_de_clave(clave)
        _validar_limite(limite)
        _validar_tamano_bloque(bloque)
        archivo, total = self._descargar(clave, limite)
        return _LecturaTemporal(archivo, total, bloque)

    def tamano_de(self, clave: str) -> int | None:
        partes_de_clave(clave)
        return self._tamano(clave, "tamano_de")

    def _tamano(self, clave: str, operacion: str) -> int | None:
        conexion = None
        try:
            conexion, respuesta = self._enviar("HEAD", clave)
            respuesta.read()
            status = respuesta.status
            if status not in (200, 404):
                raise _error_de_status(status, "", escritura=False)
            tamano = _entero(respuesta.getheader("content-length"))
        except AlmacenError as exc:
            _registrar(operacion, exc)
            raise
        except Exception as exc:
            error = FalloAlmacenError(proveedor="transporte")
            _registrar(operacion, error)
            raise error from exc
        finally:
            if conexion is not None:
                conexion.close()
        if status == 404:
            # HEAD has no body, so a missing bucket also answers 404. A one-key
            # listing tells them apart: it fails with NoSuchBucket.
            self._pagina({"list-type": "2", "prefix": clave, "max-keys": "1"})
            return None
        if tamano is None or tamano < 0:
            raise FalloAlmacenError(reintentar=False, proveedor="head/sin-tamano")
        return tamano

    def borrar(self, clave: str) -> bool:
        partes_de_clave(clave)
        if self._tamano(clave, "borrar") is None:
            return False
        self._quitar(clave)
        return True

    def listar(self, prefijo: str) -> Iterator[Metadato]:
        partes = _partes_de_prefijo(prefijo)
        return self._listar(partes)

    def _listar(self, partes: tuple[str, ...]) -> Iterator[Metadato]:
        prefijo = "/".join(partes) + "/"
        for clave, tamano, modificado in self._paginas(prefijo):
            try:
                completas = partes_de_clave(clave)
            except AlmacenError:
                continue                    # nothing this module wrote
            if completas[:len(partes)] == partes:
                yield Metadato(clave, tamano, modificado)

    def _paginas(self, prefijo: str) -> Iterator[tuple[str, int, float]]:
        # ListObjectsV2 is ordered by key and resumes from an opaque token, so a
        # change during the listing cannot repeat an entry (unlike offsets).
        token: str | None = None
        while True:
            consulta = {"list-type": "2", "prefix": prefijo, "max-keys": str(_PAGINA)}
            if token:
                consulta["continuation-token"] = token
            entradas, token = self._pagina(consulta)
            yield from entradas
            if not token:
                return

    def _pagina(self, consulta: Mapping[str, str],
                ) -> tuple[list[tuple[str, int, float]], str | None]:
        conexion = None
        try:
            conexion, respuesta = self._enviar("GET", None, consulta=consulta)
            if respuesta.status != 200:
                error = self._error(respuesta, escritura=False)
                if isinstance(error, ObjetoAusenteError):       # no bucket to list
                    error = FalloAlmacenError(reintentar=False, proveedor="404/-")
                raise error
            cuerpo = respuesta.read(_LISTADO_MAX + 1)
            if len(cuerpo) > _LISTADO_MAX:
                raise FalloAlmacenError(reintentar=False, proveedor="listado/demasiado-grande")
            return _leer_listado(cuerpo)
        except AlmacenError as exc:
            _registrar("listar", exc)
            raise
        except Exception as exc:
            error = FalloAlmacenError(proveedor="transporte")
            _registrar("listar", error)
            raise error from exc
        finally:
            if conexion is not None:
                conexion.close()


def _leer_listado(cuerpo: bytes) -> tuple[list[tuple[str, int, float]], str | None]:
    """Entries and the next continuation token of a ListObjectsV2 answer."""
    try:
        raiz = ET.fromstring(cuerpo)
    except ET.ParseError as exc:
        raise FalloAlmacenError(reintentar=True, proveedor="listado/xml") from exc

    def hijo(nodo: ET.Element, nombre: str) -> str | None:
        for h in nodo:
            if h.tag.rsplit("}", 1)[-1] == nombre:
                return h.text or ""
        return None

    entradas = []
    for nodo in raiz:
        if nodo.tag.rsplit("}", 1)[-1] != "Contents":
            continue
        clave, tamano = hijo(nodo, "Key"), _entero(hijo(nodo, "Size"))
        if clave is None or tamano is None or tamano < 0:
            continue
        entradas.append((clave, tamano, _epoca(hijo(nodo, "LastModified"))))
    truncado = (hijo(raiz, "IsTruncated") or "").lower() == "true"
    token = hijo(raiz, "NextContinuationToken") if truncado else None
    if truncado and not token:
        raise FalloAlmacenError(reintentar=True, proveedor="listado/sin-token")
    return entradas, token


def _epoca(valor: str | None) -> float:
    if valor:
        with suppress(ValueError):
            return datetime.fromisoformat(valor.replace("Z", "+00:00")).timestamp()
    return 0.0


# ------------------------------------------------------------------- factory

def _url_valida(url: str) -> str | None:
    """The endpoint (scheme://host[:port]) when acceptable, else None."""
    try:
        partes = urlsplit(url)
        puerto = partes.port
    except ValueError:
        return None
    if partes.username or partes.password or partes.query or partes.fragment:
        return None
    if not partes.hostname or puerto == 0 or partes.path.rstrip("/"):
        return None
    if partes.scheme != "https" and not (partes.scheme == "http"
                                         and partes.hostname in _LOCALES):
        return None             # the signature and bytes never travel in clear text
    return f"{partes.scheme}://{partes.netloc}"


def fabrica_desde_entorno(environ: Mapping[str, str]) -> FabricaAlmacen | None:
    """A factory for the configured R2 store, or None when not configured.

    Pure: reads the four settings and validates their shape. No connection or
    provider call happens here. Incomplete or malformed settings also give None
    (the application then answers its safe "store not configured" 503) and a
    warning naming the variables, never their values.
    """
    url = (environ.get(ENV_URL) or "").strip()
    key_id = (environ.get(ENV_KEY_ID) or "").strip()
    secreto = (environ.get(ENV_SECRET) or "").strip()
    bucket = (environ.get(ENV_BUCKET) or "").strip()
    if not (url or key_id or secreto or bucket):
        return None
    endpoint = _url_valida(url) if url else None
    malas = [nombre for nombre, ok in (
        (ENV_URL, endpoint is not None),
        (ENV_KEY_ID, bool(_CREDENCIAL.fullmatch(key_id))),
        (ENV_SECRET, bool(_CREDENCIAL.fullmatch(secreto))),
        (ENV_BUCKET, bool(_BUCKET.fullmatch(bucket))),
    ) if not ok]
    if malas or endpoint is None:
        _registro.warning("almacen r2: configuración incompleta o inválida en %s",
                          ", ".join(malas))
        return None
    base = endpoint
    return lambda: AlmacenR2(base, key_id, secreto, bucket)


def configurado(environ: Mapping[str, str]) -> bool:
    """True when any R2 setting is present (complete or not)."""
    return any((environ.get(n) or "").strip()
               for n in (ENV_URL, ENV_KEY_ID, ENV_SECRET, ENV_BUCKET))


__all__ = ["ENV_BUCKET", "ENV_KEY_ID", "ENV_SECRET", "ENV_URL", "REGION", "AlmacenR2",
           "configurado", "fabrica_desde_entorno", "firmar"]
