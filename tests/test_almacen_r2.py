"""Cloudflare R2 adapter: the shared store contract plus provider faults.

No network and no account. The provider is a local HTTP server that speaks
the S3 subset the adapter uses and REJECTS every request whose AWS Signature
Version 4 or body hash does not verify. The signature code itself is checked
against the example AWS publishes for GET Object, so the fake and the adapter
cannot agree on a wrong signature.

Not proven here: what R2 itself answers. scripts/probar_r2.py checks the
contract against a real, empty bucket.
"""

from __future__ import annotations

import hashlib
import importlib.util
import logging
import re
import subprocess
import sys
import threading
import unittest
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qsl, unquote, urlsplit
from xml.sax.saxutils import escape

from server import almacen, almacen_r2, almacen_remoto, almacen_supabase
from server.almacen import (
    ColisionError,
    FalloAlmacenError,
    LimiteExcedidoError,
    ObjetoAusenteError,
    ResultadoInciertoError,
)
from server.almacen_r2 import (
    ENV_BUCKET,
    ENV_KEY_ID,
    ENV_SECRET,
    ENV_URL,
    AlmacenR2,
    fabrica_desde_entorno,
    firmar,
)
from tests import test_almacen

_spec = importlib.util.spec_from_file_location(
    "probar_r2", Path(__file__).parents[1] / "scripts" / "probar_r2.py")
assert _spec is not None and _spec.loader is not None
probar_r2 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probar_r2)

KEY_ID = "id-ficticio-de-prueba"
SECRETO = "secreto-ficticio-de-prueba"
BUCKET = "adjuntos-ficticios"
_AUTORIZACION = re.compile(
    r"AWS4-HMAC-SHA256 Credential=(?P<id>[^/]+)/(?P<fecha>\d{8})/auto/s3/aws4_request,"
    r" SignedHeaders=(?P<nombres>[a-z0-9;-]+), Signature=[0-9a-f]{64}")


class Firma(unittest.TestCase):
    def test_matches_the_published_aws_example_for_get_object(self):
        # AWS Signature V4 documentation, "Example: GET Object" (region us-east-1).
        momento = datetime(2013, 5, 24, tzinfo=timezone.utc)
        cabeceras = {"host": "examplebucket.s3.amazonaws.com", "range": "bytes=0-9",
                     "x-amz-content-sha256": almacen_r2._VACIO,
                     "x-amz-date": "20130524T000000Z"}
        with patch.object(almacen_r2, "REGION", "us-east-1"):
            valor = firmar("GET", "/test.txt", {}, cabeceras, almacen_r2._VACIO,
                           key_id="AKIAIOSFODNN7EXAMPLE",
                           secreto="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", momento=momento)
        self.assertEqual(valor, (
            "AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/20130524/us-east-1/s3/aws4_request,"
            " SignedHeaders=host;range;x-amz-content-sha256;x-amz-date,"
            " Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"))

    def test_query_parameters_are_sorted_and_encoded(self):
        momento = datetime(2026, 1, 2, tzinfo=timezone.utc)
        cabeceras = {"host": "h", "x-amz-date": "20260102T000000Z"}
        a = firmar("GET", "/b", {"prefix": "final/", "list-type": "2"}, cabeceras, "x",
                   key_id="k", secreto="s", momento=momento)
        b = firmar("GET", "/b", {"list-type": "2", "prefix": "final/"}, cabeceras, "x",
                   key_id="k", secreto="s", momento=momento)
        c = firmar("GET", "/b", {"list-type": "2", "prefix": "final"}, cabeceras, "x",
                   key_id="k", secreto="s", momento=momento)
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)


# ------------------------------------------------------------- the fake S3

class S3Falso:
    """In-memory bucket plus fault injection, served by `servidor`."""

    def __init__(self) -> None:
        self.objetos: dict[str, tuple[bytes, float]] = {}
        self.cerrojo = threading.Lock()
        self.fallas: list[tuple[str, Any]] = []     # (method, status or "corte")
        self.pagina = 1000
        self.peticiones: list[tuple[str, str]] = []
        self.antes_de_publicar: Any = None

    def falla(self, metodo: str, efecto: Any) -> None:
        self.fallas.append((metodo, efecto))

    def tomar_falla(self, metodo: str) -> Any:
        with self.cerrojo:
            for i, (m, efecto) in enumerate(self.fallas):
                if m == metodo:
                    del self.fallas[i]
                    return efecto
        return None


def _error_xml(codigo: str) -> bytes:
    return (f'<?xml version="1.0" encoding="UTF-8"?><Error><Code>{codigo}</Code>'
            f"<Message>texto que podría repetir la clave</Message></Error>").encode()


def _manejador(s3: S3Falso, bucket: str) -> type[BaseHTTPRequestHandler]:
    class Manejador(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_: object) -> None:
            pass

        def responder(self, status: int, cuerpo: bytes = b"",
                      cabeceras: dict[str, str] | None = None) -> None:
            self.send_response(status)
            for nombre, valor in (cabeceras or {}).items():
                self.send_header(nombre, valor)
            if "Content-Length" not in (cabeceras or {}):
                self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(cuerpo)

        def verificar(self, cuerpo: bytes) -> bool:
            partes = urlsplit(self.path)
            ruta = unquote(partes.path)
            consulta = dict(parse_qsl(partes.query, keep_blank_values=True))
            encontrado = _AUTORIZACION.fullmatch(self.headers.get("Authorization", ""))
            if not encontrado or encontrado["id"] != KEY_ID:
                return False
            nombres = encontrado["nombres"].split(";")
            if not {"host", "x-amz-date", "x-amz-content-sha256"} <= set(nombres):
                return False
            if self.headers["x-amz-content-sha256"] != hashlib.sha256(cuerpo).hexdigest():
                return False
            momento = datetime.strptime(self.headers["x-amz-date"],
                                        "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            esperado = firmar(self.command, ruta, consulta,
                              {n: self.headers[n] for n in nombres},
                              self.headers["x-amz-content-sha256"],
                              key_id=KEY_ID, secreto=SECRETO, momento=momento)
            return esperado == self.headers["Authorization"]

        def atender(self) -> None:
            longitud = int(self.headers.get("Content-Length") or 0)
            if self.headers.get("Transfer-Encoding"):
                self.responder(411, _error_xml("MissingContentLength"))
                return
            cuerpo = self.rfile.read(longitud) if longitud else b""
            s3.peticiones.append((self.command, self.path))
            if not self.verificar(cuerpo):
                self.responder(403, _error_xml("SignatureDoesNotMatch"))
                return
            efecto = s3.tomar_falla(self.command)
            if efecto == "corte":
                self.close_connection = True
                self.connection.close()
                return
            if isinstance(efecto, int):
                self.responder(efecto, _error_xml("Falla"))
                return
            partes = urlsplit(self.path)
            ruta = unquote(partes.path).lstrip("/").split("/", 1)
            if ruta[0] != bucket:
                self.responder(404, _error_xml("NoSuchBucket"))
                return
            if len(ruta) == 1:
                self.listar(dict(parse_qsl(partes.query)))
                return
            clave = ruta[1]
            if self.command == "PUT":
                self.poner(clave, cuerpo)
            elif self.command in ("GET", "HEAD"):
                with s3.cerrojo:
                    objeto = s3.objetos.get(clave)
                if objeto is None:
                    self.responder(404, _error_xml("NoSuchKey"))
                else:
                    self.responder(200, objeto[0], {"Content-Length": str(len(objeto[0]))})
            elif self.command == "DELETE":
                with s3.cerrojo:
                    s3.objetos.pop(clave, None)
                self.responder(204)

        def poner(self, clave: str, cuerpo: bytes) -> None:
            if s3.antes_de_publicar is not None:
                s3.antes_de_publicar()
            with s3.cerrojo:
                if self.headers.get("If-None-Match") == "*" and clave in s3.objetos:
                    existe = True
                else:
                    existe = False
                    s3.objetos[clave] = (cuerpo, 1_700_000_000.0 + len(s3.objetos))
            if existe:
                self.responder(412, _error_xml("PreconditionFailed"))
            else:
                self.responder(200, b"", {"ETag": '"x"'})

        def listar(self, consulta: dict[str, str]) -> None:
            prefijo = consulta.get("prefix", "")
            with s3.cerrojo:
                claves = sorted(c for c in s3.objetos if c.startswith(prefijo))
                datos = {c: s3.objetos[c] for c in claves}
            desde = consulta.get("continuation-token")
            if desde:
                claves = [c for c in claves if c > desde]
            pagina, resto = claves[:s3.pagina], claves[s3.pagina:]
            filas = "".join(
                f"<Contents><Key>{escape(c)}</Key><Size>{len(datos[c][0])}</Size>"
                f"<LastModified>{datetime.fromtimestamp(datos[c][1], timezone.utc).isoformat()}"
                f"</LastModified></Contents>" for c in pagina)
            siguiente = (f"<NextContinuationToken>{escape(pagina[-1])}</NextContinuationToken>"
                         if resto else "")
            xml = ('<?xml version="1.0" encoding="UTF-8"?><ListBucketResult'
                   ' xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
                   f"<IsTruncated>{'true' if resto else 'false'}</IsTruncated>"
                   f"{filas}{siguiente}</ListBucketResult>")
            self.responder(200, xml.encode())

        do_GET = do_PUT = do_HEAD = do_DELETE = atender  # noqa: N815 - http.server names

    return Manejador


class _Servidor(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64         # the contract's races open 8+ connections at once

    def handle_error(self, request: Any, client_address: Any) -> None:
        # A bounded read closes its connection with the body unread, on purpose.
        if not isinstance(sys.exc_info()[1], (ConnectionResetError, BrokenPipeError)):
            super().handle_error(request, client_address)


class _ConS3:
    """Starts a fake S3 per test; `self.s3` is its state, `self.tienda` the store."""

    def iniciar(self, bucket: str = BUCKET) -> AlmacenR2:
        self.s3 = S3Falso()
        servidor = _Servidor(("127.0.0.1", 0), _manejador(self.s3, BUCKET))
        hilo = threading.Thread(target=servidor.serve_forever, args=(0.02,), daemon=True)
        hilo.start()
        self.addCleanup(servidor.server_close)          # type: ignore[attr-defined]
        self.addCleanup(servidor.shutdown)              # type: ignore[attr-defined]
        url = f"http://127.0.0.1:{servidor.server_address[1]}"
        self.url = url
        fabrica = fabrica_desde_entorno({ENV_URL: url, ENV_KEY_ID: KEY_ID, ENV_SECRET: SECRETO,
                                         ENV_BUCKET: bucket})
        assert fabrica is not None
        tienda = fabrica()
        assert isinstance(tienda, AlmacenR2)
        return tienda


class ContratoR2(_ConS3, test_almacen.Contrato, unittest.TestCase):
    def crear(self) -> almacen.Almacen:
        return self.iniciar()

    def abierta(self, lectura: almacen.Lectura) -> bool:
        return not lectura.cerrada                      # type: ignore[attr-defined]


# ------------------------------------------------------------ provider behaviour

class Proveedor(_ConS3, unittest.TestCase):
    def setUp(self) -> None:
        self.a = self.iniciar()
        registro = patch.object(almacen_r2, "_registro", logging.getLogger("prueba.r2"))
        registro.start()
        self.addCleanup(registro.stop)
        logging.getLogger("prueba.r2").disabled = True

    def test_final_copy_is_create_only_on_the_provider(self):
        self.a.guardar_temporal("temporal/v1", [b"uno"], 10)
        self.a.copiar("temporal/v1", "final/v1/n1", 10)
        puts = [p for m, p in self.s3.peticiones if m == "PUT"]
        self.assertEqual(len(puts), 2)
        self.a.guardar_temporal("temporal/v1", [b"dos"], 10)
        with self.assertRaises(ColisionError):
            self.a.copiar("temporal/v1", "final/v1/n1", 10)
        self.assertEqual(self.s3.objetos["final/v1/n1"][0], b"uno")

    def test_a_wrong_secret_is_refused_and_not_retryable(self):
        malo = AlmacenR2(self.url, KEY_ID, "otro-secreto", BUCKET)
        with self.assertRaises(FalloAlmacenError) as ctx:
            malo.guardar_temporal("temporal/v1", [b"x"], 10)
        self.assertNotIsInstance(ctx.exception, ResultadoInciertoError)
        self.assertFalse(ctx.exception.reintentar)
        self.assertEqual(ctx.exception.proveedor, "403/SignatureDoesNotMatch")
        with self.assertRaises(FalloAlmacenError):
            malo.leer("temporal/v1", 10)

    def test_a_missing_bucket_is_not_an_absent_object(self):
        otro = AlmacenR2(self.url, KEY_ID, SECRETO, "otro-bucket")
        with self.assertRaises(FalloAlmacenError) as ctx:
            otro.leer("final/a/b", 10)
        self.assertFalse(ctx.exception.reintentar)
        with self.assertRaises(FalloAlmacenError):
            list(otro.listar("final/"))
        for operacion in (otro.tamano_de, otro.borrar):     # HEAD alone cannot tell
            with self.subTest(operacion=operacion.__name__), \
                    self.assertRaises(FalloAlmacenError):
                operacion("final/a/b")

    def test_lost_answers_on_writes_are_uncertain(self):
        for efecto in ("corte", 500, 503):
            with self.subTest(efecto=efecto):
                self.s3.falla("PUT", efecto)
                with self.assertRaises(ResultadoInciertoError):
                    self.a.guardar_temporal("temporal/v1", [b"x"], 10)
        self.a.guardar_temporal("temporal/v1", [b"x"], 10)
        self.s3.falla("PUT", "corte")
        with self.assertRaises(ResultadoInciertoError):
            self.a.copiar("temporal/v1", "final/v1/n1", 10)

    def test_read_failures_are_plain_failures(self):
        self.a.guardar_temporal("temporal/v1", [b"x"], 10)
        for efecto, reintentar in (("corte", True), (500, True), (429, True), (403, False)):
            with self.subTest(efecto=efecto):
                self.s3.falla("GET", efecto)
                with self.assertRaises(FalloAlmacenError) as ctx:
                    self.a.leer("temporal/v1", 10)
                self.assertNotIsInstance(ctx.exception, ResultadoInciertoError)
                self.assertEqual(ctx.exception.reintentar, reintentar)
        self.s3.falla("HEAD", 503)
        with self.assertRaises(FalloAlmacenError):
            self.a.tamano_de("temporal/v1")

    def test_a_failed_copy_download_publishes_nothing(self):
        self.a.guardar_temporal("temporal/v1", [b"x" * 20], 100)
        self.s3.falla("GET", "corte")
        with self.assertRaises(FalloAlmacenError):
            self.a.copiar("temporal/v1", "final/v1/n1", 100)
        with self.assertRaises(LimiteExcedidoError):
            self.a.copiar("temporal/v1", "final/v1/n1", 10)
        self.assertNotIn("final/v1/n1", self.s3.objetos)

    def test_listing_follows_continuation_tokens(self):
        self.s3.pagina = 2
        for i in range(5):
            self.a.guardar_temporal(f"temporal/v{i}", [b"x" * i], 10)
            self.a.copiar(f"temporal/v{i}", f"final/v{i}/n", 10)
        self.assertEqual(sorted(m.clave for m in self.a.listar("temporal/")),
                         [f"temporal/v{i}" for i in range(5)])
        self.assertEqual({m.clave: m.tamano for m in self.a.listar("final/")},
                         {f"final/v{i}/n": i for i in range(5)})
        listados = [p for m, p in self.s3.peticiones if m == "GET" and "list-type" in p]
        self.assertGreaterEqual(len(listados), 6)

    def test_foreign_keys_in_the_bucket_are_not_listed(self):
        self.a.guardar_temporal("temporal/v1", [b"x"], 10)
        with self.s3.cerrojo:
            for ajena in ("temporal/V2", "temporal/a/b", "final/x", "final/x/y/z", "temporal/"):
                self.s3.objetos[ajena] = (b"?", 0.0)
        self.assertEqual([m.clave for m in self.a.listar("temporal/")], ["temporal/v1"])
        self.assertEqual(list(self.a.listar("final/")), [])

    def test_errors_and_logs_never_carry_keys_or_credentials(self):
        self.s3.falla("PUT", 500)
        logging.getLogger("prueba.r2").disabled = False
        with self.assertLogs("prueba.r2", "WARNING") as registro, \
                self.assertRaises(ResultadoInciertoError) as ctx:
            self.a.guardar_temporal("temporal/secreto-de-clave", [b"x"], 10)
        texto = " ".join(registro.output) + str(ctx.exception)
        for prohibido in ("secreto-de-clave", SECRETO, KEY_ID, "127.0.0.1", "podría"):
            self.assertNotIn(prohibido, texto)

    def test_absent_objects_and_idempotent_delete(self):
        with self.assertRaises(ObjetoAusenteError):
            self.a.leer("final/a/b", 10)
        self.assertIsNone(self.a.tamano_de("final/a/b"))
        self.assertFalse(self.a.borrar("final/a/b"))
        self.assertNotIn("DELETE", [m for m, _ in self.s3.peticiones])

    def test_uploads_are_sized_not_chunked(self):
        datos = b"y" * 300_000
        self.assertEqual(self.a.guardar_temporal("temporal/v1",
                                                 test_almacen.trozos(datos, 70_000), 10**6),
                         len(datos))
        self.assertEqual(self.s3.objetos["temporal/v1"][0], datos)


class PruebaDeBucket(_ConS3, unittest.TestCase):
    """scripts/probar_r2.py against the fake: passes, cleans up, refuses a used bucket."""

    def setUp(self) -> None:
        self.a = self.iniciar()
        self.entorno = {ENV_URL: self.url, ENV_KEY_ID: KEY_ID, ENV_SECRET: SECRETO,
                        ENV_BUCKET: BUCKET}

    def ejecutar(self, *argumentos: str) -> tuple[int, str, str]:
        import contextlib
        import io
        import os

        salida, errores = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, self.entorno), contextlib.redirect_stdout(salida), \
                contextlib.redirect_stderr(errores):
            codigo = probar_r2.main(list(argumentos))
        return codigo, salida.getvalue(), errores.getvalue()

    def test_every_check_passes_and_nothing_is_left(self):
        codigo, salida, errores = self.ejecutar()
        self.assertEqual((codigo, errores), (0, ""), errores)
        self.assertNotIn("FALLA", salida)
        self.assertEqual(self.s3.objetos, {})
        for prohibido in (SECRETO, KEY_ID, "127.0.0.1", "prueba-"):
            self.assertNotIn(prohibido, salida)

    def test_a_store_that_overwrites_fails_the_check(self):
        class Sobrescribe:
            def __init__(self, real: AlmacenR2) -> None:
                self.real = real

            def __getattr__(self, nombre: str) -> Any:
                return getattr(self.real, nombre)

            def copiar(self, origen: str, destino: str, limite: int) -> int:
                self.real.borrar(destino)
                return self.real.copiar(origen, destino, limite)

        vistos: list[tuple[str, bool]] = []
        self.assertFalse(probar_r2.comprobar(Sobrescribe(self.a),
                                             informar=lambda n, ok: vistos.append((n, ok))))
        self.assertIn(("un final nunca se sobrescribe", False), vistos)
        self.assertEqual(self.s3.objetos, {})

    def test_cleanup_passes_when_an_early_check_wrote_nothing(self):
        self.s3.falla("PUT", 403)
        vistos: list[tuple[str, bool]] = []
        self.assertFalse(probar_r2.comprobar(self.a, informar=lambda n, ok: vistos.append((n, ok))))
        self.assertEqual(vistos[-1], ("borrar lo escrito", True))

    def test_a_bucket_with_attachments_is_refused(self):
        self.a.guardar_temporal("temporal/v1", [b"x"], 10)
        self.a.copiar("temporal/v1", "final/real/n", 10)
        codigo, salida, errores = self.ejecutar()
        self.assertEqual((codigo, salida), (2, ""))
        self.assertIn("ya tiene archivos", errores)
        self.assertEqual(set(self.s3.objetos), {"temporal/v1", "final/real/n"})

    def test_missing_settings_are_a_usage_error(self):
        self.entorno = {}
        self.assertEqual(self.ejecutar()[0], 2)


# ------------------------------------------------------------------ settings

class Configuracion(unittest.TestCase):
    COMPLETO = {ENV_URL: "https://cuenta-ficticia.r2.cloudflarestorage.com",
                ENV_KEY_ID: KEY_ID, ENV_SECRET: SECRETO, ENV_BUCKET: BUCKET}

    def test_absent_settings_are_not_configured(self):
        self.assertIsNone(fabrica_desde_entorno({}))
        self.assertIsNone(fabrica_desde_entorno({n: " " for n in self.COMPLETO}))

    def test_incomplete_or_malformed_settings_warn_by_name_only(self):
        casos = [
            {ENV_URL: self.COMPLETO[ENV_URL]},
            {**self.COMPLETO, ENV_URL: "http://cuenta-ficticia.r2.cloudflarestorage.com"},
            {**self.COMPLETO, ENV_URL: "https://usuario:clave@host.example.test"},
            {**self.COMPLETO, ENV_URL: "https://host.example.test/adjuntos"},
            {**self.COMPLETO, ENV_URL: "https://host.example.test?x=1"},
            {**self.COMPLETO, ENV_SECRET: "con espacio"},
            {**self.COMPLETO, ENV_BUCKET: "Mayusculas"},
            {**self.COMPLETO, ENV_BUCKET: "con_guion_bajo"},
        ]
        for entorno in casos:
            with self.subTest(entorno=sorted(entorno)), \
                    self.assertLogs("server.almacen_r2", "WARNING") as registro:
                self.assertIsNone(fabrica_desde_entorno(entorno))
            texto = " ".join(registro.output)
            self.assertNotIn(SECRETO, texto)
            self.assertNotIn("cuenta-ficticia", texto)

    def test_complete_settings_build_without_any_provider_call(self):
        for url in (self.COMPLETO[ENV_URL], self.COMPLETO[ENV_URL] + "/",
                    "http://localhost:9000", "http://127.0.0.1:9000"):
            with self.subTest(url=url):
                fabrica = fabrica_desde_entorno({**self.COMPLETO, ENV_URL: url})
                self.assertIsNotNone(fabrica)

    def test_the_hosted_server_imports_no_new_dependency(self):
        codigo = ("import sys\n"
                  "from server import almacen_r2\n"
                  f"f = almacen_r2.fabrica_desde_entorno({self.COMPLETO!r})\n"
                  "f()\n"
                  "print(sorted(m for m in ('boto3', 'botocore', 'httpx', 'storage3')"
                  " if m in sys.modules))\n")
        salida = subprocess.run([sys.executable, "-c", codigo], capture_output=True, text=True,
                                check=True, cwd=str(Path(__file__).parents[1]))
        self.assertEqual(salida.stdout.strip(), "[]")


class Seleccion(unittest.TestCase):
    R2 = Configuracion.COMPLETO
    SUPABASE = {almacen_supabase.ENV_URL: "https://ficticio.example.test",
                almacen_supabase.ENV_KEY: "clave-ficticia",
                almacen_supabase.ENV_BUCKET: "piloto-ficticio"}

    def test_each_provider_alone_is_chosen(self):
        self.assertEqual(almacen_remoto.proveedor(self.R2), "r2")
        self.assertEqual(almacen_remoto.proveedor(self.SUPABASE), "supabase")
        self.assertIsNone(almacen_remoto.proveedor({}))
        self.assertIsNone(almacen_remoto.fabrica_desde_entorno({}))
        r2 = almacen_remoto.fabrica_desde_entorno(self.R2)
        assert r2 is not None
        self.assertIsInstance(r2(), AlmacenR2)
        with patch("server.almacen_supabase._construir", return_value="supabase") as construir:
            supabase = almacen_remoto.fabrica_desde_entorno(self.SUPABASE)
            assert supabase is not None
            self.assertEqual(supabase(), "supabase")
        construir.assert_called_once()

    def test_both_providers_at_once_is_refused(self):
        with self.assertLogs("server.almacen_remoto", "WARNING") as registro:
            self.assertIsNone(almacen_remoto.fabrica_desde_entorno({**self.R2, **self.SUPABASE}))
        self.assertIn("R2 y de Supabase", " ".join(registro.output))
        self.assertNotIn(SECRETO, " ".join(registro.output))

    def test_an_incomplete_r2_setting_does_not_fall_back_to_supabase(self):
        entorno = {almacen_r2.ENV_URL: self.R2[ENV_URL]}
        with self.assertLogs("server.almacen_r2", "WARNING"):
            self.assertIsNone(almacen_remoto.fabrica_desde_entorno(entorno))


if __name__ == "__main__":
    unittest.main()
