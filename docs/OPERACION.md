# Operación del sitio

Para quien administra Render, Neon y Cloudflare. Lo publicado es
https://ara-map-piloto.onrender.com/: **Render** ejecuta
`python -m server.hosted`, **Neon Postgres** guarda cuentas, accesos, filas,
revisiones y metadatos, y un **bucket privado de Cloudflare R2** guarda los bytes
de los archivos adjuntos. Hasta terminar la
[migración](#migración-de-supabase-a-cloudflare-r2), los bytes siguen en
**Supabase Storage privado**. `render.yaml` declara el servicio y los **nombres** de sus
variables de entorno; los valores viven sólo en los paneles de los proveedores.

Nunca pegues una contraseña, clave o cadena de conexión en un chat, commit, PR o
reporte. Los secretos se escriben en los paneles de los proveedores o en
indicaciones ocultas. Para dar acceso a otra persona, invítala al proyecto en el
proveedor; no copies credenciales.

## Límites del plan gratuito

Datos de la preparación del 12 de octubre de 2026; confirma con cada proveedor
si van a decidir algo con ellos.

- **Sin método de pago en ninguna cuenta.** Sólo planes gratuitos: ninguna
  prueba que se convierta en pago, créditos, complementos, disco de pago ni
  dominio. Si un proveedor pide tarjeta, detente e informa qué pantalla la pidió,
  salvo en el caso de Cloudflare R2 que sigue.
- **Excepción autorizada por el propietario: Cloudflare R2.** R2 pide un método
  de pago para activarse aunque no se rebase lo gratuito; lo paga Casas ARA.
  Incluye 10 GB al mes y después cobra unos USD 0.015 por GB al mes; descargar
  no cuesta. No actives Workers, dominios ni otros productos de pago.
- **En Supabase, el almacenamiento de archivos es de 1 GB en total.** Mientras
  los archivos sigan ahí, el presupuesto de trabajo es
  **700 MB para todos los archivos vigentes y su historial.** El número de
  terrenos no dice nada: 100 terrenos con un KMZ de 20 MiB y un archivo de
  25 MiB cada uno necesitarían unos 4.7 GB. Antes de una carga grande, suma lo
  que pesan los archivos.
- **El servicio se duerme** tras unos 15 minutos sin uso y tarda cerca de un
  minuto en despertar. El proyecto de almacenamiento se pausa tras una semana
  sin uso. Un servicio gratuito puede suspenderse si agota su transferencia.
- **Nada vive en el disco de Render.** Cada reinicio parte del código.

## Publicar

La publicación es manual: auto-deploy está apagado y fusionar a `main` no
publica nada. El propietario publica en Render un SHA de `main` revisado y con
CI verde. Un cambio de esquema es un paso de release: llega con su migración y
una nota para quien despliega. Ver [DESARROLLO.md](DESARROLLO.md) y
[AGENTS.md](../AGENTS.md).

## Respaldo

La copia de seguridad de base de datos de un proveedor nunca contiene los bytes
de los archivos. Un respaldo son dos cosas guardadas **juntas, fuera del host y
fuera del bucket activo**: un dump de la base y la carpeta exportada para ese
dump.

1. **Primero la base.** Una sola instantánea consistente:
   ```sh
   pg_dump --format=custom --no-owner --no-privileges --file ara-<fecha>.dump "$ARA_DB"
   ```
   Un dump es la vista de una sola transacción; no hace falta congelar
   escrituras.
2. **Después los archivos, exactamente los de ese dump.** Los archivos finales se
   escriben antes de que la base los mencione y nunca cambian, así que todo lo
   que el dump menciona sigue existiendo en este paso. Restaura el dump en una
   base local de trabajo, para que la lista de archivos sea la del propio dump,
   y deja que el verificador los compruebe y exporte:
   ```sh
   createdb ara_respaldo_tmp
   pg_restore --no-owner --no-privileges --exit-on-error --dbname ara_respaldo_tmp ara-<fecha>.dump
   export RESPALDO_DB=postgresql://<usuario>@127.0.0.1:5432/ara_respaldo_tmp
   # Las variables de almacenamiento del sitio, sólo en esta terminal:
   # ARA_MAP_ARCHIVOS_R2_URL / _KEY_ID / _SECRET / _BUCKET
   # (o ARA_MAP_ARCHIVOS_SUPABASE_URL / _KEY / _BUCKET antes de la migración; nunca ambas)
   python scripts/verificar_archivos.py --url-env RESPALDO_DB --almacen-entorno --exportar <carpeta-de-respaldo>
   dropdb ara_respaldo_tmp
   ```
   Usa la misma `<carpeta-de-respaldo>` cada día: los archivos ya exportados y
   correctos se reutilizan, no se descargan de nuevo. Contiene `manifiesto.json`
   y cada archivo en `final/<id>/<nonce>`.
3. Un respaldo cuenta sólo si la herramienta termina con **0** («Resultado:
   CORRECTO»). El código 1 significa que falta un archivo mencionado o es
   distinto: detente e informa. Anota la fecha, el tamaño del dump y los
   «Bytes referenciados» y «retenidos en total» frente al presupuesto de 700 MB.
4. Si prefieres un momento sin actividad, pon `ARA_MAP_READ_ONLY=1` en el
   servicio mientras dura: quien ya inició sesión sigue leyendo; iniciar sesión
   y cualquier escritura responden 403.

## Restauración

Nunca restaures encima del sitio en funcionamiento. Necesitas un dump y su
carpeta exportada.

1. Una base nueva y vacía. Exporta su URL directa como `RESTAURADA_DB` y:
   ```sh
   pg_restore --no-owner --no-privileges --exit-on-error --dbname "$RESTAURADA_DB" ara-<fecha>.dump
   ```
2. **Antes de que alguien pueda entrar**, vacía las tablas operativas. Un dump
   completo las incluye:
   ```sql
   BEGIN;
   DELETE FROM team_session;        -- todos vuelven a iniciar sesión
   DELETE FROM team_login_failure;  -- sin bloqueos viejos
   DELETE FROM archivo_trabajo;     -- ningún procesamiento sobrevive a una restauración
   COMMIT;
   ```
   Confirma a qué base apunta la variable antes de ejecutarlo.
3. **Sube los archivos a un bucket privado nuevo**, con las variables de
   almacenamiento del bucket **restaurado** (nunca el activo) en esta terminal:
   ```sh
   python scripts/restaurar_archivos.py <carpeta-de-respaldo> --almacen-entorno
   ```
   Primero compara cada archivo local con el tamaño y SHA-256 del manifiesto y no
   envía nada si uno falta o es distinto. Crea cada objeto en su clave original y
   nunca sobrescribe. No subas archivos a mano desde el panel del proveedor: la
   base se refiere a las claves, no a los nombres de archivo.
4. **Verificación final, obligatoria cada vez:**
   ```sh
   python scripts/verificar_archivos.py --manifiesto <carpeta-de-respaldo>/manifiesto.json --almacen-entorno --restauracion
   ```
   Se requiere salida 0: vuelve a leer cada objeto del bucket restaurado y
   compara tamaño **y SHA-256** con el manifiesto. El reporte del paso 3 no
   basta: «ya estaban» sólo significa que en la clave había un objeto del tamaño
   correcto, no que sus bytes lo sean.
5. Las subidas que estaban pendientes al respaldar vuelven pendientes, con sus
   plazos originales y sin sus bytes. La herramienta las lista; la persona las
   cancela y empieza de nuevo, o expiran.
6. Apunta un servicio **separado** a la base y el bucket restaurados y comprueba
   inicio de sesión, la tabla y una descarga antes de usarlo.

La secuencia se ensayó de punta a punta en local, con almacenamiento local y con
un proveedor simulado. Contra los proveedores reales todavía no se ha hecho.

## Migración de Supabase a Cloudflare R2

Se hace una vez. Usa las mismas herramientas que el respaldo y la restauración:
el respaldo sale de Supabase y se restaura en R2, en las mismas claves. La base
no cambia, porque guarda claves y no direcciones de proveedor. El código elige el
almacén según las variables: sólo las de R2, R2; sólo las de Supabase, Supabase;
**las dos a la vez, ninguno** (las rutas de archivos responden 503 y el resto del
sitio sigue). Así nadie escribe por error en el almacén equivocado.

Calcula una hora. Durante los pasos 4 a 8 nadie puede subir archivos.

1. **Publica primero esta versión del código** (el SHA que incluye
   `server/almacen_r2.py`), todavía con las variables de Supabase. Con ellas se
   comporta igual que antes. Comprueba una descarga.
2. **Prepara R2 en el panel de Cloudflare** (propietario):
   - Activa R2. Pide el método de pago de Casas ARA.
   - Crea un bucket, por ejemplo `ara-map-archivos`, de clase *Standard* y
     ubicación automática. **No** actives acceso público, `r2.dev` ni dominio
     propio: el bucket es privado y sólo el servidor lo lee.
   - En *R2 → Manage API tokens*, crea un token con permiso **Object Read &
     Write** limitado a ese bucket. Cloudflare muestra una vez el *Access Key ID*,
     el *Secret Access Key* y el endpoint S3
     (`https://<account-id>.r2.cloudflarestorage.com`). Guárdalos en tu gestor de
     contraseñas, nunca en un chat ni en un archivo del repositorio.
3. **Prueba el bucket vacío** desde tu computadora, en una terminal que sólo
   tenga las variables de R2 (`read -rs` no deja el secreto en el historial):
   ```sh
   export ARA_MAP_ARCHIVOS_R2_URL=https://<account-id>.r2.cloudflarestorage.com
   export ARA_MAP_ARCHIVOS_R2_BUCKET=ara-map-archivos
   read -rs ARA_MAP_ARCHIVOS_R2_KEY_ID && export ARA_MAP_ARCHIVOS_R2_KEY_ID
   read -rs ARA_MAP_ARCHIVOS_R2_SECRET && export ARA_MAP_ARCHIVOS_R2_SECRET
   python3 scripts/probar_r2.py --grande
   ```
   Debe terminar con 0 y todas las líneas en `OK`. Si sólo dice `transporte`,
   revisa la conexión y que tu Python valide certificados (con el de python.org
   en macOS, ejecuta una vez su «Install Certificates.command»). Si «un final nunca se
   sobrescribe» falla, **detente**: sin esa garantía la aplicación podría
   reemplazar un archivo guardado. La prueba borra todo lo que escribió y se
   niega a correr en un bucket que ya tenga archivos.
4. **Congela las escrituras.** Inicia sesión en el sitio y deja esa pestaña
   abierta. Después pon `ARA_MAP_READ_ONLY=1` en Render: quien ya entró sigue
   leyendo, pero nadie puede iniciar sesión ni escribir. Así ningún archivo
   nuevo queda en Supabase después del respaldo.
5. **Respalda desde Supabase** con los pasos 1 a 3 de [Respaldo](#respaldo), en
   una terminal con **sólo** las variables de Supabase. Se requiere salida 0.
   Ese dump y esa carpeta son también tu punto de regreso.
6. **Sube los archivos a R2** en una terminal con **sólo** las variables de R2:
   ```sh
   python3 scripts/restaurar_archivos.py <carpeta-de-respaldo> --almacen-entorno
   python3 scripts/verificar_archivos.py --manifiesto <carpeta-de-respaldo>/manifiesto.json --almacen-entorno --restauracion
   ```
   Las dos deben terminar con 0. La verificación vuelve a leer cada objeto de R2
   y compara su tamaño y su SHA-256 con el manifiesto.
7. **Cambia las variables en Render:** borra las tres `ARA_MAP_ARCHIVOS_SUPABASE_*`
   y agrega las cuatro `ARA_MAP_ARCHIVOS_R2_*` con los valores del token. Deja
   `ARA_MAP_READ_ONLY=1`. Guarda y vuelve a desplegar el mismo SHA del paso 1,
   para que el servicio arranque con las variables nuevas.
8. **Comprueba en el sitio**, con la pestaña que dejaste abierta, que abren un
   PDF y un KMZ de terrenos distintos. En el log de Render no debe aparecer
   `almacen r2: ... falló` ni `configuración incompleta`. Después borra
   `ARA_MAP_READ_ONLY`, inicia sesión de nuevo y sube un archivo de prueba a un
   terreno de prueba. Una subida que quedó a medias al congelar no se puede
   completar: su parte temporal se quedó en Supabase. Se cancela y se sube de
   nuevo, o expira sola.
9. **Supabase queda intacto siete días** como respaldo. Para regresar dentro de
   ese plazo: vuelve a poner las variables de Supabase y quita las de R2. Lo que
   se haya subido mientras tanto sólo está en R2; cópialo antes con el mismo
   respaldo y restauración, en sentido contrario. Pasado el plazo, sin
   incidentes, pausa o borra el proyecto de Supabase y quita sus variables de
   `render.yaml` en un PR.

Desde entonces, el respaldo diario se hace con las variables de R2.

## Qué registrar

SHA publicado · id del servicio y del deploy de Render · versión de Python en el
log de build · nombres del proyecto, base y rol de Neon · nombre del bucket de R2
y del token (nunca su valor) · nombres del proyecto y bucket de Supabase mientras
existan · uso del día · quién hizo cada paso y cuándo. Nunca los secretos.
