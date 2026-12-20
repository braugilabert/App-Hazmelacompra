# Hazmelacompra (MVP)

Lista de la compra de varios supermercados/tiendas y una sola entrega a domicilio.

## Vista previa

![Vista previa de Hazmelacompra](docs/hazmelacompra-cliente.png)

> **Estado: prototipo, no apto todavía para cobrar pedidos reales.** Los reembolsos no están automatizados y los cambios de Stripe solo se han probado con una pasarela simulada. Las sesiones creadas por versiones anteriores requieren revisión manual. Los catálogos y precios son de ejemplo. Usa únicamente el modo demo o claves de prueba hasta completar las pruebas y los reembolsos.

## Arrancar

```bash
pip install -r requirements.txt
uvicorn main:app --reload
```

Abre http://127.0.0.1:8000 (web) o http://127.0.0.1:8000/docs (API interactiva).

## Cuentas

- **Clientes**: se registran en la web (email + contraseña de 8+ caracteres) y solo ven sus propios pedidos.
- **Repartidores**: entran en http://127.0.0.1:8000/repartidor. Hay una cuenta inicial
  (`repartidor@hazmelacompra.local` / `cambiame123`). Cámbiala **antes de publicar** arrancando con:

```bash
export HAZMELACOMPRA_REPARTIDOR_EMAIL=tu@email.com
export HAZMELACOMPRA_REPARTIDOR_PASSWORD=una_contraseña_larga
```

  La cuenta se crea la primera vez que arranca con una base de datos sin repartidores. Si ya existe `hazmelacompra.db`, borra la base de datos (o la cuenta) para que use las nuevas variables.
- Las contraseñas se guardan con PBKDF2 y las sesiones duran 30 días (token `Bearer`).

Desde el panel el repartidor ve los pedidos, marca artículos recogidos por parada, abre cada tienda en el mapa y marca la entrega.

## Administración

Entra en http://127.0.0.1:8000/admin con la cuenta de administrador (por defecto `admin@hazmelacompra.local` / `cambiame123`).
Cámbiala **antes de publicar**:

```bash
export HAZMELACOMPRA_ADMIN_EMAIL=tu@email.com
export HAZMELACOMPRA_ADMIN_PASSWORD=una_contraseña_larga
```

Como con el repartidor, la cuenta solo se crea si la base de datos aún no tiene ningún administrador. Al arrancar con las contraseñas por defecto, el servidor lo avisa en consola.

Desde el panel puedes:
- **Resumen**: cobrado, clientes, repartidores activos y pedidos por estado.
- **Pedidos**: ver todos (también los sin pagar), con paradas, artículos y notas.
- **Repartidores**: crear cuentas, desactivarlas (cierra sus sesiones al instante) y cambiarles la contraseña.
- **Tiendas y productos**: crear y editar tiendas (con latitud/longitud para la ruta) y productos. "Desactivar" es una baja lógica: desaparece del catálogo pero los pedidos antiguos la conservan. Un cambio de precio solo afecta a pedidos nuevos.

### Importar productos desde CSV

En **Tiendas y productos**, selecciona una tienda y un archivo CSV guardado en UTF-8. Pulsa **Ver vista previa** y, si todo es correcto, **Aplicar importación**. El formato usa punto y coma y admite coma decimal, por ejemplo:

```csv
nombre;precio;unidad
Leche entera 1L;0,89;ud
Tomates;2,20;kg
```

La importación crea productos nuevos o actualiza los que tienen el mismo nombre en esa tienda, sin distinguir mayúsculas. Mantiene el estado activo o inactivo de los productos existentes y no elimina los que falten en el archivo. Si hay nombres duplicados, campos incorrectos o un nombre que ya corresponde a varios productos, muestra los errores y no aplica ninguna fila. El máximo es 5.000 productos y 1 MB por archivo. La información debe proceder de fuentes autorizadas; el archivo de ejemplo no representa precios reales.

## Seguridad de acceso

**Límite de intentos de login** (ventana de 15 minutos): 5 fallos por pareja email+IP, 20 por email y 30 por IP. Al superarlo responde `429`
con `Retry-After`, incluso con la clave correcta, hasta que pasa el tiempo. Un login correcto o cambiar la contraseña levanta el bloqueo.
Los intentos con emails que no existen cuentan igual, y el tiempo de respuesta es el mismo exista o no la cuenta.

> Detrás de un proxy inverso (nginx, Caddy...) todas las peticiones llegan con la IP del proxy. Si es de confianza,
> arranca con `HAZMELACOMPRA_TRUST_PROXY=1` para usar la IP real (la que el proxy añade al final de `X-Forwarded-For`).
> No lo actives si el servidor está expuesto directamente a internet: cualquiera podría falsear esa cabecera.

**Recuperar contraseña** en `/restablecer` (enlace "¿Has olvidado tu contraseña?" en los tres logins), para clientes, repartidores y admin:
el enlace caduca a los 60 minutos, es de un solo uso, y solo vale el último que se haya pedido. En base de datos solo se guarda su hash.
La respuesta es idéntica exista o no el email, y al cambiar la contraseña se cierran todas las sesiones de esa cuenta.
Límites: 3 solicitudes por hora y email (las demás se ignoran sin avisar) y 10 por hora y IP.

Correo (SMTP). Sin configurar, el enlace se **imprime en la consola del servidor** (solo desarrollo):

```bash
export SMTP_HOST=smtp.tuproveedor.com
export SMTP_PORT=587                 # 465 con SMTP_SSL=1
export SMTP_USER=avisos@tudominio.com
export SMTP_PASSWORD=...
export SMTP_FROM=avisos@tudominio.com
export HAZMELACOMPRA_PUBLIC_URL=https://tudominio.com   # el enlace del correo se construye con esto
```

## Verificación del email

Al registrarse, el cliente recibe un correo con un enlace (`/verificar?token=...`). Hasta que lo confirma puede entrar y ver el catálogo,
pero **no puede hacer pedidos** (la tienda muestra un aviso con "Reenviar correo"; el servidor lo exige igualmente).

- El enlace caduca a las 24 horas, es de un solo uso, solo vale el último que se haya enviado y queda atado al email para el que se emitió.
  En base de datos solo se guarda su hash.
- Abrir el enlace no consume nada: la confirmación la hace un `POST` desde la página, así los escáneres de correo no lo gastan.
- Reenvíos: 3 por hora y cuenta. Altas: 10 por hora y IP (para que nadie use la app para enviar correo masivo).
- Cambiar la contraseña con el enlace de recuperación también deja la cuenta verificada (demuestra que controla el correo).
- Las cuentas de repartidor y administrador, y todas las que existían antes de esta función, se dan por verificadas.
- Usa la misma configuración SMTP de arriba; sin ella, el enlace se imprime en la consola del servidor (solo desarrollo).

## Pagos

Al crear el pedido, el cliente paga antes de que el repartidor lo vea. Estados: `pendiente_pago` → `pendiente` (pagado) → `recogiendo` → `en_camino` → `entregado`.
El importe se calcula siempre en el servidor a partir de la base de datos.

- **Modo demo** (por defecto, sin Stripe): el pago se confirma con un botón y no se cobra nada. Solo para desarrollo local.
- **Stripe real** (Checkout alojado por Stripe; no pasan datos de tarjeta por tu servidor):

```bash
export STRIPE_SECRET_KEY=sk_test_...          # o sk_live_... en producción
export STRIPE_WEBHOOK_SECRET=whsec_...        # lo da Stripe al crear el webhook
export HAZMELACOMPRA_PUBLIC_URL=https://tudominio.com
```

  1. En el panel de Stripe crea un webhook hacia `https://tudominio.com/api/stripe/webhook` con los eventos
     `checkout.session.completed` y `checkout.session.async_payment_succeeded`.
  2. En local puedes probarlo con la CLI de Stripe: `stripe listen --forward-to localhost:8000/api/stripe/webhook`
     (te da el `whsec_...` a usar).

  El pedido solo pasa a pagado cuando llega el webhook firmado y coinciden sesión e importe; la página de "éxito" no basta.
  Con Stripe activo el botón de pago demo deja de existir.
- Un pedido sin pagar puede cancelarse desde «Mis pedidos». Si se inició Stripe, se cierra la sesión y solo se cancela cuando Stripe confirma que está caducada y sin pagar. Si no puede confirmarse o la sesión ya está completada, la cancelación se bloquea. Los repartidores no ven pedidos sin pagar.
- Se guarda un único intento de Stripe por pedido y se reutiliza su clave de idempotencia tras un error de comunicación. Si una respuesta no se ha podido recuperar en 23 horas, se bloquean los reintentos para revisión manual; no se crea otra sesión automáticamente. Si la sesión ha caducado, el cliente puede cancelar el pedido y crear uno nuevo.
- Se limita el nuevo Checkout a tarjetas. El webhook comprueba sesión, moneda e importe y procesa eventos repetidos sin volver a avanzar el estado del pedido. Si el webhook llega antes de que se guarde la respuesta de creación, se registra la sesión recibida.

## Estructura

- `main.py`: API FastAPI + SQLite (tiendas, productos, pedidos, ruta de recogida).
- `static/index.html`: web del cliente (lista, total, pedido y seguimiento).
- `static/repartidor.html`: panel del repartidor (solo cuentas con rol repartidor).
- `static/admin.html`: panel de administración (solo rol admin).
- `static/restablecer.html`: pedir el enlace y elegir contraseña nueva.
- `static/verificar.html`: confirmar el email desde el enlace del correo.
- `backup.py`: copias de seguridad de la base de datos.
- `Dockerfile`, `docker-compose.yml`, `Caddyfile`, `.env.example`: despliegue en producción (ver abajo).

## Endpoints principales

| Método | Ruta | Para qué |
|---|---|---|
| GET | `/api/health` | Comprobación de estado (healthcheck) |
| GET | `/api/catalogo` | Productos agrupados por tienda |
| POST | `/api/pedidos` | Crear pedido multi-tienda (requiere login) |
| POST | `/api/pedidos/{id}/pagar` | Iniciar pago (URL de Stripe Checkout o modo demo) |
| POST | `/api/pedidos/{id}/cancelar` | Cancelar un pedido sin pagar |
| POST | `/api/recuperar`, `/api/restablecer` | Recuperación de contraseña |
| POST | `/api/verificar`, `/api/verificacion/reenviar` | Verificación del email |
| POST | `/api/stripe/webhook` | Confirmación de pago de Stripe (firmada) |
| GET/POST/PUT/PATCH | `/api/admin/...` | Resumen, pedidos, repartidores, tiendas y productos (solo admin) |
| POST | `/api/registro`, `/api/login`, `/api/logout` | Cuentas y sesión |
| GET | `/api/mis-pedidos` | Pedidos del cliente |
| GET | `/api/pedidos/{id}` | Seguimiento (dueño o repartidor) |
| GET | `/api/pedidos?estado=pendiente` | Panel del repartidor |
| POST | `/api/pedidos/{id}/items/{item}/recogido` | Marcar artículo recogido |
| PATCH | `/api/pedidos/{id}/estado` | Cambiar estado (entregado, cancelado...) |

## Despliegue en producción

Pensado para un servidor Linux pequeño (un VPS de 1 GB basta) con Docker y un dominio. Levanta tres contenedores: la app, **Caddy**
(HTTPS automático con Let's Encrypt) y un servicio de **copias de seguridad diarias**.

**Antes de empezar**
1. Un dominio cuyo DNS (registro A) apunte a la IP del servidor, con los puertos 80 y 443 abiertos.
2. Un proveedor de correo SMTP (obligatorio: verificación de email y recuperación de contraseña).
3. Una cuenta de Stripe (obligatoria: sin ella el pago "demo" dejaría pedir gratis).

**Puesta en marcha**
```bash
git clone <tu repositorio> hazmelacompra && cd hazmelacompra   # o copia la carpeta al servidor
cp .env.example .env && nano .env                               # rellena dominio, cuentas, SMTP y Stripe
docker compose up -d --build
docker compose logs -f app                                      # si algo falta, la app te lo dice y no arranca
```
Con `HAZMELACOMPRA_ENV=production` (ya puesto en el compose) la app **se niega a arrancar** si ve contraseñas por defecto o de menos de 12
caracteres, un email de admin falso, una URL sin `https://`, SMTP sin configurar o Stripe sin configurar. En ese modo también se
desactiva la documentación interactiva (`/docs`). Todas las respuestas llevan cabeceras de seguridad (CSP, anti-clickjacking, HSTS bajo HTTPS).

**Stripe**: crea el webhook en el panel de Stripe hacia `https://TU_DOMINIO/api/stripe/webhook` con los eventos
`checkout.session.completed` y `checkout.session.async_payment_succeeded`, y pon su `whsec_...` en `.env`. Haz primero una compra de prueba
con claves `sk_test_...` antes de pasar a `sk_live_...`.

**Comprobar que va bien**: `https://TU_DOMINIO/api/health` debe devolver `{"ok":true}`; el panel de administración está en `/admin`.

**Actualizar**: `git pull && docker compose up -d --build`. La base de datos vive en un volumen (`datos`) y se conserva; el esquema se actualiza solo al arrancar.

### Copias de seguridad

El servicio `backup` guarda una copia comprimida y comprobada cada 24 h y conserva las últimas 14, en el volumen `backups`.
Es seguro hacerlo con la app en marcha. **Importante: ese volumen está en el mismo disco que la base de datos**; si pierdes el servidor,
pierdes ambas. Saca copias fuera con regularidad (a tu ordenador, a un almacenamiento en la nube, o activa las instantáneas de tu proveedor):

```bash
docker compose cp backup:/backups ./copias          # copia todas las copias a la carpeta ./copias del servidor
scp -r usuario@servidor:~/hazmelacompra/copias .    # y de ahí a tu ordenador
```

**Restaurar** (sustituye la base de datos actual; se hace con el servicio `backup`, que tiene montados los dos volúmenes):
```bash
docker compose cp backup:/backups ./copias            # (opcional) guarda una copia de lo que hay antes de tocar nada
docker compose stop app backup
docker compose run --rm --no-deps --entrypoint sh backup -c 'ls -1 /backups'    # lista las copias disponibles
docker compose run --rm --no-deps --entrypoint sh backup -c \
  'rm -f /data/hazmelacompra.db-wal /data/hazmelacompra.db-shm && gunzip -c /backups/NOMBRE_DE_LA_COPIA.db.gz > /data/hazmelacompra.db'
docker compose up -d
```
Si la copia la tienes fuera del servidor, súbela primero al volumen: `docker compose cp ./NOMBRE.db.gz backup:/backups/`.

### Límites a tener en cuenta
- Usa **SQLite con un solo proceso**: sobra para empezar (cientos de pedidos al día). Si crece, el siguiente paso es PostgreSQL.
- Los logs (`docker compose logs`) ocultan los tokens de las URLs de verificación/recuperación y no incluyen contraseñas; los errores de envío de correo sí mencionan el email del destinatario.
- Estos ficheros de Docker se han validado (`docker compose config`) pero la imagen no se ha construido ni ejecutado en el entorno donde se desarrolló: haz el primer despliegue con calma y revisa los logs.

## Siguientes pasos

- Probar en Stripe de pruebas el flujo completo, incluidos concurrencia, sesión caducada y recuperación de incidencias; diseñar un procedimiento de conciliación para sesiones antiguas y pagos anómalos.
- Implementar reembolsos completos y parciales con reintentos seguros y avisos al cliente.
- Obtener catálogos reales mediante acuerdos o feeds autorizados.
- Evaluar rutas reales, PostgreSQL y notificaciones.
