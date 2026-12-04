"""
Hazmelacompra - MVP
Lista de la compra de varios supermercados/tiendas y UNA sola entrega a domicilio.

Flujo:
  1. El usuario elige productos del catálogo de cada tienda y arma su lista.
  2. Crea un pedido: el sistema agrupa los artículos por tienda.
  3. Un repartidor (shopper) recoge en cada tienda (ruta de recogida) y hace
     una única entrega en casa del cliente.

Arranque:  uvicorn main:app --reload
"""
import hashlib
import csv
import io
import hmac
import json
import logging
import os
import re
import secrets
import smtplib
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from email.message import EmailMessage
from enum import Enum
from pathlib import Path
from typing import Optional

import httpx
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).parent
DB_PATH = Path(os.environ.get("HAZMELACOMPRA_DB", BASE_DIR / "hazmelacompra.db"))
ENTORNO = os.environ.get("HAZMELACOMPRA_ENV", "")  # "production" activa comprobaciones estrictas al arrancar

# Tarifas del servicio (ajústalas a tu modelo de negocio)
FEE_BASE = 3.50          # tarifa fija de entrega
FEE_POR_TIENDA = 1.50    # extra por cada tienda adicional (a partir de la 2ª)
ENVIO_GRATIS_DESDE = 60.0

# Cuenta de repartidor inicial (cámbiala con variables de entorno)
REPARTIDOR_EMAIL = os.environ.get("HAZMELACOMPRA_REPARTIDOR_EMAIL", "repartidor@hazmelacompra.local")
REPARTIDOR_PASSWORD = os.environ.get("HAZMELACOMPRA_REPARTIDOR_PASSWORD", "cambiame123")
ADMIN_EMAIL = os.environ.get("HAZMELACOMPRA_ADMIN_EMAIL", "admin@hazmelacompra.local")
ADMIN_PASSWORD = os.environ.get("HAZMELACOMPRA_ADMIN_PASSWORD", "cambiame123")
SESION_DIAS = 30

# Pagos con Stripe Checkout. Sin STRIPE_SECRET_KEY la app funciona en MODO DEMO
# (el pago se confirma con un botón, solo para desarrollo local).
STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY", "")
STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
PUBLIC_URL = os.environ.get("HAZMELACOMPRA_PUBLIC_URL", "http://127.0.0.1:8000").rstrip("/")

# Correo (recuperación de contraseña). Sin SMTP_HOST el enlace se imprime en la consola (solo desarrollo).
SMTP_HOST = os.environ.get("SMTP_HOST", "")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
SMTP_FROM = os.environ.get("SMTP_FROM", "") or SMTP_USER
SMTP_SSL = os.environ.get("SMTP_SSL", "") == "1"      # 1 = SSL directo (puerto 465); si no, STARTTLS
# Solo si hay un proxy inverso de confianza delante (nginx, Caddy...): usa la IP que él añade en X-Forwarded-For
CONFIAR_EN_PROXY = os.environ.get("HAZMELACOMPRA_TRUST_PROXY", "") == "1"

# Límites de intentos de login (ventana de 15 min): por pareja email+IP, por email y por IP
LIMITE_LOGIN_PAR, LIMITE_LOGIN_EMAIL, LIMITE_LOGIN_IP, VENTANA_LOGIN = 5, 20, 30, 15 * 60
RESET_TOKEN_MINUTOS = 60
VERIF_TOKEN_HORAS = 24


# ------------------------------------------------------------------ Autenticación
def hash_password(password: str, salt: Optional[bytes] = None) -> str:
    salt = salt or secrets.token_bytes(16)
    h = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000)
    return salt.hex() + "$" + h.hex()


def check_password(password: str, guardado: str) -> bool:
    salt_hex, h_hex = guardado.split("$")
    h = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), 200_000)
    return secrets.compare_digest(h.hex(), h_hex)


def usuario_actual(authorization: str = Header(default="")) -> sqlite3.Row:
    token = authorization.removeprefix("Bearer ").strip()
    if not token:
        raise HTTPException(401, "Inicia sesión")
    with db() as conn:
        u = conn.execute(
            """SELECT u.id, u.email, u.nombre, u.rol, u.verificado FROM sesiones s
               JOIN usuarios u ON u.id = s.usuario_id
               WHERE s.token=? AND s.expira > ? AND u.activo=1""",
            (token, datetime.now().isoformat(timespec="seconds")),
        ).fetchone()
    if not u:
        raise HTTPException(401, "Sesión no válida o caducada")
    return u


def solo_repartidor(u=Depends(usuario_actual)):
    if u["rol"] != "repartidor":
        raise HTTPException(403, "Solo para repartidores")
    return u


def solo_admin(u=Depends(usuario_actual)):
    if u["rol"] != "admin":
        raise HTTPException(403, "Solo para administradores")
    return u


def crear_sesion(conn, usuario_id: int) -> str:
    token = secrets.token_urlsafe(32)
    expira = (datetime.now() + timedelta(days=SESION_DIAS)).isoformat(timespec="seconds")
    conn.execute("INSERT INTO sesiones(token, usuario_id, expira) VALUES (?,?,?)",
                 (token, usuario_id, expira))
    return token


# ---------------------------------------------------------------- Base de datos
@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


SCHEMA = """
CREATE TABLE IF NOT EXISTS tiendas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nombre TEXT NOT NULL UNIQUE,
    direccion TEXT NOT NULL,
    lat REAL, lon REAL,
    activo INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS productos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tienda_id INTEGER NOT NULL REFERENCES tiendas(id),
    nombre TEXT NOT NULL,
    precio REAL NOT NULL,
    unidad TEXT NOT NULL DEFAULT 'ud',
    activo INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS usuarios (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT NOT NULL UNIQUE,
    nombre TEXT NOT NULL,
    password TEXT NOT NULL,
    rol TEXT NOT NULL DEFAULT 'cliente',
    activo INTEGER NOT NULL DEFAULT 1,
    verificado INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sesiones (
    token TEXT PRIMARY KEY,
    usuario_id INTEGER NOT NULL REFERENCES usuarios(id),
    expira TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS intentos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tipo TEXT NOT NULL,
    email TEXT NOT NULL,
    ip TEXT NOT NULL,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_intentos ON intentos(tipo, ts);
CREATE TABLE IF NOT EXISTS verif_tokens (
    token_hash TEXT PRIMARY KEY,
    usuario_id INTEGER NOT NULL REFERENCES usuarios(id),
    email TEXT NOT NULL,
    expira REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS reset_tokens (
    token_hash TEXT PRIMARY KEY,
    usuario_id INTEGER NOT NULL REFERENCES usuarios(id),
    expira REAL NOT NULL,
    usado INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS pedidos (
    id TEXT PRIMARY KEY,
    user_id INTEGER REFERENCES usuarios(id),
    cliente TEXT NOT NULL,
    telefono TEXT NOT NULL,
    direccion_entrega TEXT NOT NULL,
    franja TEXT NOT NULL,
    estado TEXT NOT NULL,
    subtotal REAL NOT NULL,
    tarifa REAL NOT NULL,
    total REAL NOT NULL,
    creado TEXT NOT NULL,
    notas TEXT,
    pago_estado TEXT NOT NULL DEFAULT 'pendiente',
    stripe_session_id TEXT
);
CREATE TABLE IF NOT EXISTS pedido_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pedido_id TEXT NOT NULL REFERENCES pedidos(id),
    tienda_id INTEGER NOT NULL REFERENCES tiendas(id),
    producto_id INTEGER NOT NULL REFERENCES productos(id),
    nombre TEXT NOT NULL,
    precio REAL NOT NULL,
    cantidad INTEGER NOT NULL,
    recogido INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS intentos_pago (
    pedido_id TEXT PRIMARY KEY REFERENCES pedidos(id),
    clave TEXT NOT NULL UNIQUE,
    creado REAL NOT NULL,
    session_id TEXT,
    payment_intent_id TEXT,
    url TEXT
);
"""

SEED_TIENDAS = [
    ("Mercadona", "Av. de Alfonso X el Sabio 10, Alicante", 38.3452, -0.4810),
    ("Carrefour", "C. Pintor Gisbert 3, Alicante", 38.3470, -0.4915),
    ("Lidl", "Av. de Denia 45, Alicante", 38.3600, -0.4790),
    ("Frutería El Huerto", "Mercado Central, Alicante", 38.3445, -0.4845),
    ("Farmacia Central", "C. Mayor 12, Alicante", 38.3460, -0.4830),
]
SEED_PRODUCTOS = {
    "Mercadona": [("Leche entera 1L", 0.89, "ud"), ("Pan de molde", 1.35, "ud"),
                  ("Huevos docena", 2.55, "ud"), ("Aceite de oliva 1L", 8.95, "ud")],
    "Carrefour": [("Arroz 1kg", 1.65, "ud"), ("Pasta 500g", 1.05, "ud"),
                  ("Café molido 250g", 3.40, "ud"), ("Detergente", 6.99, "ud")],
    "Lidl": [("Yogur natural x4", 1.19, "ud"), ("Queso rallado", 1.79, "ud"),
             ("Chocolate negro", 1.29, "ud"), ("Agua 6x1.5L", 2.10, "ud")],
    "Frutería El Huerto": [("Tomates", 2.20, "kg"), ("Naranjas", 1.60, "kg"),
                           ("Lechuga", 1.10, "ud"), ("Plátanos", 1.99, "kg")],
    "Farmacia Central": [("Paracetamol 1g", 2.45, "ud"), ("Gel hidroalcohólico", 2.99, "ud"),
                         ("Tiritas", 3.10, "ud")],
}


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with db() as conn:
        conn.execute("PRAGMA journal_mode=WAL")  # lecturas y escrituras a la vez; es permanente en el fichero
        conn.executescript(SCHEMA)
        if 'payment_intent_id' not in [r['name'] for r in conn.execute('PRAGMA table_info(intentos_pago)')]:
            conn.execute('ALTER TABLE intentos_pago ADD COLUMN payment_intent_id TEXT')
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(pedidos)")]
        if "user_id" not in cols:  # bases de datos creadas antes del login
            conn.execute("ALTER TABLE pedidos ADD COLUMN user_id INTEGER REFERENCES usuarios(id)")
        if "pago_estado" not in cols:  # bases de datos anteriores a los pagos
            conn.execute("ALTER TABLE pedidos ADD COLUMN pago_estado TEXT NOT NULL DEFAULT 'pendiente'")
            conn.execute("ALTER TABLE pedidos ADD COLUMN stripe_session_id TEXT")
            conn.execute("UPDATE pedidos SET pago_estado='pagado'")
        if "verificado" not in [r["name"] for r in conn.execute("PRAGMA table_info(usuarios)")]:
            conn.execute("ALTER TABLE usuarios ADD COLUMN verificado INTEGER NOT NULL DEFAULT 0")
            conn.execute("UPDATE usuarios SET verificado=1")  # cuentas anteriores a esta función
        for tabla in ("usuarios", "tiendas", "productos"):  # bases de datos anteriores al panel de admin
            if "activo" not in [r["name"] for r in conn.execute(f"PRAGMA table_info({tabla})")]:
                conn.execute(f"ALTER TABLE {tabla} ADD COLUMN activo INTEGER NOT NULL DEFAULT 1")
        if not conn.execute("SELECT 1 FROM usuarios WHERE rol='admin' LIMIT 1").fetchone():
            conn.execute(
                "INSERT OR IGNORE INTO usuarios(email, nombre, password, rol, verificado) VALUES (?,?,?,'admin',1)",
                (ADMIN_EMAIL, "Administrador", hash_password(ADMIN_PASSWORD)),
            )
        if not conn.execute("SELECT 1 FROM usuarios WHERE rol='repartidor' LIMIT 1").fetchone():
            conn.execute(
                "INSERT INTO usuarios(email, nombre, password, rol, verificado) VALUES (?,?,?,'repartidor',1)",
                (REPARTIDOR_EMAIL, "Repartidor", hash_password(REPARTIDOR_PASSWORD)),
            )
        if conn.execute("SELECT COUNT(*) FROM tiendas").fetchone()[0] == 0:
            for nombre, dir_, lat, lon in SEED_TIENDAS:
                conn.execute(
                    "INSERT INTO tiendas(nombre, direccion, lat, lon) VALUES (?,?,?,?)",
                    (nombre, dir_, lat, lon),
                )
            for tienda, prods in SEED_PRODUCTOS.items():
                tid = conn.execute("SELECT id FROM tiendas WHERE nombre=?", (tienda,)).fetchone()[0]
                for n, p, u in prods:
                    conn.execute(
                        "INSERT INTO productos(tienda_id, nombre, precio, unidad) VALUES (?,?,?,?)",
                        (tid, n, p, u),
                    )


# ------------------------------------------------------------- Seguridad de acceso
def ip_cliente(request: Request) -> str:
    if CONFIAR_EN_PROXY:
        xff = request.headers.get("x-forwarded-for", "")
        if xff:
            return xff.split(",")[-1].strip()  # la que añadió NUESTRO proxy; las anteriores las puede falsear el cliente
    return request.client.host if request.client else "desconocida"


def _contar(conn, tipo: str, desde: float, **filtros) -> tuple[int, float]:
    cond = "".join(f" AND {k}=?" for k in filtros)
    n, antiguo = conn.execute(
        f"SELECT COUNT(*), MIN(ts) FROM intentos WHERE tipo=? AND ts>?{cond}", (tipo, desde, *filtros.values())
    ).fetchone()
    return n, antiguo or time.time()


def exigir_limite(conn, tipo: str, email: str, ip: str, limites: tuple, ventana: int):
    """Lanza 429 si se supera algún límite: (email+ip, email, ip)."""
    ahora = time.time(); desde = ahora - ventana
    for (n, antiguo), tope in zip(
        (_contar(conn, tipo, desde, email=email, ip=ip), _contar(conn, tipo, desde, email=email), _contar(conn, tipo, desde, ip=ip)),
        limites,
    ):
        if n >= tope:
            espera = max(1, int(antiguo + ventana - ahora))
            raise HTTPException(429, f"Demasiados intentos. Vuelve a intentarlo en {max(1, espera // 60)} min.",
                                headers={"Retry-After": str(espera)})


def registrar_intento(conn, tipo: str, email: str, ip: str):
    conn.execute("INSERT INTO intentos(tipo, email, ip, ts) VALUES (?,?,?,?)", (tipo, email, ip, time.time()))
    conn.execute("DELETE FROM intentos WHERE ts < ?", (time.time() - 86400,))
    conn.commit()  # se confirma ya: si luego se lanza una excepción no debe perderse el intento


def enviar_email(destino: str, asunto: str, cuerpo: str):
    """Envía por SMTP; sin SMTP configurado lo imprime en consola (desarrollo)."""
    if not SMTP_HOST:
        print(f"\n[DEV] Correo para {destino}\nAsunto: {asunto}\n{cuerpo}\n")
        return
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = SMTP_FROM, destino, asunto
    msg.set_content(cuerpo)
    try:
        clase = smtplib.SMTP_SSL if SMTP_SSL else smtplib.SMTP
        with clase(SMTP_HOST, SMTP_PORT, timeout=20) as smtp:
            if not SMTP_SSL:
                smtp.starttls()
            if SMTP_USER:
                smtp.login(SMTP_USER, SMTP_PASSWORD)
            smtp.send_message(msg)
    except Exception as e:  # corre en segundo plano: que un fallo de correo no tumbe nada
        print(f"[ERROR] No se pudo enviar el correo a {destino}: {e!r}")


_HASH_FALSO = hash_password("relleno-para-igualar-tiempos")


# ---------------------------------------------------------------------- Modelos
class Estado(str, Enum):
    PENDIENTE_PAGO = "pendiente_pago"  # creado, esperando el pago
    PENDIENTE = "pendiente"        # pagado, esperando repartidor
    RECOGIENDO = "recogiendo"      # el repartidor está pasando por las tiendas
    EN_CAMINO = "en_camino"        # todo recogido, yendo a casa del cliente
    ENTREGADO = "entregado"
    CANCELADO = "cancelado"


class ItemIn(BaseModel):
    producto_id: int
    cantidad: int = Field(ge=1, le=50)


class PedidoIn(BaseModel):
    cliente: str = Field(min_length=2)
    telefono: str = Field(min_length=6)
    direccion_entrega: str = Field(min_length=5)
    franja: str = Field(description="Ej: 'Hoy 18:00-20:00'")
    notas: Optional[str] = None
    items: list[ItemIn] = Field(min_length=1)


class RegistroIn(BaseModel):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    nombre: str = Field(min_length=2)
    password: str = Field(min_length=8, max_length=128)


class LoginIn(BaseModel):
    email: str
    password: str


class EstadoIn(BaseModel):
    estado: Estado


# ------------------------------------------------------------------------- Lógica
def calcular_tarifa(subtotal: float, n_tiendas: int) -> float:
    if subtotal >= ENVIO_GRATIS_DESDE:
        return 0.0
    return round(FEE_BASE + FEE_POR_TIENDA * max(0, n_tiendas - 1), 2)


def orden_ruta(tiendas: list[sqlite3.Row], origen=(38.3452, -0.4810)) -> list[sqlite3.Row]:
    """Ruta de recogida con heurística del vecino más cercano (suficiente para MVP).
    Para producción: usar Google Routes / OSRM / OR-Tools."""
    pendientes = list(tiendas)
    ruta, actual = [], origen
    while pendientes:
        sig = min(
            pendientes,
            key=lambda t: (t["lat"] - actual[0]) ** 2 + (t["lon"] - actual[1]) ** 2,
        )
        ruta.append(sig)
        pendientes.remove(sig)
        actual = (sig["lat"], sig["lon"])
    return ruta


def cargar_pedido(conn, pedido_id: str) -> dict:
    p = conn.execute("SELECT * FROM pedidos WHERE id=?", (pedido_id,)).fetchone()
    if not p:
        raise HTTPException(404, "Pedido no encontrado")
    items = conn.execute(
        """SELECT i.*, t.nombre AS tienda, t.direccion AS tienda_dir, t.lat, t.lon
           FROM pedido_items i JOIN tiendas t ON t.id = i.tienda_id
           WHERE i.pedido_id=?""",
        (pedido_id,),
    ).fetchall()

    por_tienda: dict[int, dict] = {}
    for it in items:
        g = por_tienda.setdefault(
            it["tienda_id"],
            {"tienda_id": it["tienda_id"], "tienda": it["tienda"], "direccion": it["tienda_dir"],
             "lat": it["lat"], "lon": it["lon"], "items": [], "subtotal": 0.0},
        )
        g["items"].append({"id": it["id"], "nombre": it["nombre"], "precio": it["precio"],
                           "cantidad": it["cantidad"], "recogido": bool(it["recogido"])})
        g["subtotal"] = round(g["subtotal"] + it["precio"] * it["cantidad"], 2)

    # Ordenar paradas según la ruta de recogida
    filas = [{"id": k, "lat": v["lat"], "lon": v["lon"]} for k, v in por_tienda.items()]
    orden = [r["id"] for r in orden_ruta(filas)]
    paradas = [por_tienda[i] for i in orden]
    for n, par in enumerate(paradas, 1):
        par["parada"] = n

    pedido = {**dict(p), "paradas": paradas}
    pedido.pop("stripe_session_id", None)
    return pedido


# --------------------------------------------------------------------------- App
def comprobar_produccion():
    """En producción la app se niega a arrancar con una configuración que sería peligrosa."""
    fallos = []
    if min(len(ADMIN_PASSWORD), len(REPARTIDOR_PASSWORD)) < 12 or "cambiame123" in (ADMIN_PASSWORD, REPARTIDOR_PASSWORD):
        fallos.append("HAZMELACOMPRA_ADMIN_PASSWORD y HAZMELACOMPRA_REPARTIDOR_PASSWORD deben ser propias y de 12+ caracteres")
    if ADMIN_EMAIL.endswith(".local"):
        fallos.append("HAZMELACOMPRA_ADMIN_EMAIL debe ser un email real (sin él no podrías recuperar la contraseña)")
    if not PUBLIC_URL.startswith("https://"):
        fallos.append("HAZMELACOMPRA_PUBLIC_URL debe empezar por https://")
    if not SMTP_HOST:
        fallos.append("falta SMTP_HOST: sin correo nadie puede verificar su email ni recuperar la contraseña")
    if not (STRIPE_SECRET_KEY and STRIPE_WEBHOOK_SECRET) and os.environ.get("HAZMELACOMPRA_ALLOW_DEMO_PAYMENTS") != "1":
        fallos.append("faltan STRIPE_SECRET_KEY y STRIPE_WEBHOOK_SECRET: sin ellos el pago demo dejaría pedir gratis "
                      "(si es a propósito, define HAZMELACOMPRA_ALLOW_DEMO_PAYMENTS=1)")
    if fallos:
        raise RuntimeError("Configuración de producción no válida:\n  - " + "\n  - ".join(fallos))


class _OcultarTokens(logging.Filter):
    """Los enlaces de verificación y recuperación llevan un token en la URL: que no quede en los logs de acceso."""
    def filter(self, record):
        if isinstance(record.args, tuple) and len(record.args) >= 3 and isinstance(record.args[2], str):
            a = list(record.args)
            a[2] = re.sub(r"(token=)[^&\s]+", r"\1***", a[2])
            record.args = tuple(a)
        return True


logging.getLogger("uvicorn.access").addFilter(_OcultarTokens())
_EN_PRODUCCION = ENTORNO == "production"
# En producción no se publica la documentación interactiva de la API
app = FastAPI(title="Hazmelacompra", version="0.1.0",
              docs_url=None if _EN_PRODUCCION else "/docs",
              redoc_url=None if _EN_PRODUCCION else "/redoc",
              openapi_url=None if _EN_PRODUCCION else "/openapi.json")

_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'")


@app.middleware("http")
async def cabeceras_seguridad(request: Request, call_next):
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    if request.url.path not in ("/docs", "/redoc", "/openapi.json"):  # Swagger carga scripts externos
        resp.headers.setdefault("Content-Security-Policy", _CSP)
    if PUBLIC_URL.startswith("https://"):
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    if request.url.path.startswith("/api/"):
        resp.headers.setdefault("Cache-Control", "no-store")
    return resp


@app.get("/api/health")
def health():
    """Para el healthcheck de Docker / monitorización: comprueba que la base de datos responde."""
    with db() as conn:
        conn.execute("SELECT 1").fetchone()
    return {"ok": True}


@app.on_event("startup")
def _startup():
    if _EN_PRODUCCION:
        comprobar_produccion()
    init_db()
    if "cambiame123" in (ADMIN_PASSWORD, REPARTIDOR_PASSWORD):
        print("AVISO: usas las contraseñas por defecto de admin/repartidor. "
              "Define HAZMELACOMPRA_ADMIN_PASSWORD y HAZMELACOMPRA_REPARTIDOR_PASSWORD antes de publicar.")


def emitir_verificacion(conn, usuario_id: int, email: str, nombre: str, tareas: BackgroundTasks):
    """Crea un enlace de verificación (solo vale el último) y lo envía en segundo plano."""
    token = secrets.token_urlsafe(32)
    conn.execute("DELETE FROM verif_tokens WHERE usuario_id=?", (usuario_id,))
    conn.execute("INSERT INTO verif_tokens(token_hash, usuario_id, email, expira) VALUES (?,?,?,?)",
                 (hashlib.sha256(token.encode()).hexdigest(), usuario_id, email, time.time() + VERIF_TOKEN_HORAS * 3600))
    tareas.add_task(
        enviar_email, email, "Confirma tu email en Hazmelacompra",
        f"Hola {nombre},\n\nGracias por registrarte. Para poder hacer pedidos, confirma tu email en este enlace "
        f"(caduca en {VERIF_TOKEN_HORAS} horas):\n\n{PUBLIC_URL}/verificar?token={token}\n\n"
        "Si no has creado tú esta cuenta, ignora este mensaje.\n\nHazmelacompra",
    )


@app.post("/api/registro", status_code=201)
def registro(data: RegistroIn, request: Request, tareas: BackgroundTasks):
    email, ip = data.email.lower().strip(), ip_cliente(request)
    with db() as conn:
        exigir_limite(conn, "registro", "-", ip, (10**9, 10**9, 10), 3600)  # 10 altas/hora por IP: evita usar la app para enviar correo masivo
        registrar_intento(conn, "registro", "-", ip)
        if conn.execute("SELECT 1 FROM usuarios WHERE email=?", (email,)).fetchone():
            raise HTTPException(409, "Ya existe una cuenta con ese email")
        uid = conn.execute(
            "INSERT INTO usuarios(email, nombre, password, rol) VALUES (?,?,?,'cliente')",
            (email, data.nombre.strip(), hash_password(data.password)),
        ).lastrowid
        token = crear_sesion(conn, uid)
        emitir_verificacion(conn, uid, email, data.nombre.strip(), tareas)
    return {"token": token, "email": email, "nombre": data.nombre.strip(), "rol": "cliente", "verificado": False}


class VerificarIn(BaseModel):
    token: str = Field(min_length=20, max_length=200)


@app.post("/api/verificar")
def verificar(data: VerificarIn, request: Request):
    ip = ip_cliente(request)
    with db() as conn:
        exigir_limite(conn, "verif-fallo", "-", ip, (10**9, 10**9, 10), VENTANA_LOGIN)
        t = conn.execute("SELECT * FROM verif_tokens WHERE token_hash=?", (hashlib.sha256(data.token.encode()).hexdigest(),)).fetchone()
        u = conn.execute("SELECT * FROM usuarios WHERE id=? AND activo=1", (t["usuario_id"],)).fetchone() if t else None
        if not t or not u or t["expira"] < time.time() or u["email"] != t["email"]:
            registrar_intento(conn, "verif-fallo", "-", ip)
            raise HTTPException(400, "El enlace no es válido, ya se usó o ha caducado.")
        conn.execute("UPDATE usuarios SET verificado=1 WHERE id=?", (u["id"],))
        conn.execute("DELETE FROM verif_tokens WHERE usuario_id=?", (u["id"],))
    return {"ok": True}


@app.post("/api/verificacion/reenviar")
def reenviar_verificacion(request: Request, tareas: BackgroundTasks, u=Depends(usuario_actual)):
    if u["verificado"]:
        return {"mensaje": "Tu email ya está verificado."}
    ip = ip_cliente(request)
    with db() as conn:
        exigir_limite(conn, "verif", str(u["id"]), ip, (10**9, 3, 10**9), 3600)  # 3 reenvíos/hora por cuenta
        registrar_intento(conn, "verif", str(u["id"]), ip)
        emitir_verificacion(conn, u["id"], u["email"], u["nombre"], tareas)
    return {"mensaje": f"Te hemos enviado un correo a {u['email']}. Revisa también la carpeta de spam."}


@app.post("/api/login")
def login(data: LoginIn, request: Request):
    email, ip = data.email.lower().strip(), ip_cliente(request)
    with db() as conn:
        exigir_limite(conn, "login", email, ip, (LIMITE_LOGIN_PAR, LIMITE_LOGIN_EMAIL, LIMITE_LOGIN_IP), VENTANA_LOGIN)
        u = conn.execute("SELECT * FROM usuarios WHERE email=?", (email,)).fetchone()
        ok = check_password(data.password, u["password"] if u else _HASH_FALSO)  # mismo coste exista o no el email
        if not u or not u["activo"] or not ok:
            registrar_intento(conn, "login", email, ip)
            raise HTTPException(401, "Email o contraseña incorrectos")
        conn.execute("DELETE FROM intentos WHERE tipo='login' AND email=? AND ip=?", (email, ip))  # éxito: se perdona
        token = crear_sesion(conn, u["id"])
    return {"token": token, "email": u["email"], "nombre": u["nombre"], "rol": u["rol"], "verificado": bool(u["verificado"])}


class RecuperarIn(BaseModel):
    email: str


class RestablecerIn(BaseModel):
    token: str = Field(min_length=20, max_length=200)
    password: str = Field(min_length=8, max_length=128)


@app.post("/api/recuperar")
def recuperar(data: RecuperarIn, request: Request, tareas: BackgroundTasks):
    """Envía un enlace de recuperación. La respuesta es SIEMPRE la misma exista o no la cuenta."""
    email, ip = data.email.lower().strip(), ip_cliente(request)
    respuesta = {"mensaje": "Si existe una cuenta con ese email, te hemos enviado un enlace para cambiar la contraseña."}
    with db() as conn:
        exigir_limite(conn, "reset", "-", ip, (10**9, 10**9, 10), 3600)       # por IP: 10/hora (429)
        n, _ = _contar(conn, "reset", time.time() - 3600, email=email)
        registrar_intento(conn, "reset", email, ip)
        if n >= 3:                                                              # por email: 3/hora (silencioso)
            return respuesta
        u = conn.execute("SELECT * FROM usuarios WHERE email=? AND activo=1", (email,)).fetchone()
        if u:
            token = secrets.token_urlsafe(32)
            conn.execute("DELETE FROM reset_tokens WHERE usuario_id=?", (u["id"],))  # solo vale el último enlace
            conn.execute("INSERT INTO reset_tokens(token_hash, usuario_id, expira) VALUES (?,?,?)",
                         (hashlib.sha256(token.encode()).hexdigest(), u["id"], time.time() + RESET_TOKEN_MINUTOS * 60))
            tareas.add_task(
                enviar_email, u["email"], "Recupera tu contraseña de Hazmelacompra",
                f"Hola {u['nombre']},\n\nPara elegir una contraseña nueva entra en este enlace "
                f"(caduca en {RESET_TOKEN_MINUTOS} minutos y solo se puede usar una vez):\n\n"
                f"{PUBLIC_URL}/restablecer?token={token}\n\n"
                "Si no lo has pedido tú, ignora este mensaje: tu contraseña no cambiará.\n\nHazmelacompra",
            )
    return respuesta


@app.post("/api/restablecer")
def restablecer(data: RestablecerIn, request: Request):
    ip = ip_cliente(request)
    h = hashlib.sha256(data.token.encode()).hexdigest()
    with db() as conn:
        exigir_limite(conn, "reset-fallo", "-", ip, (10**9, 10**9, 10), VENTANA_LOGIN)
        t = conn.execute("SELECT * FROM reset_tokens WHERE token_hash=?", (h,)).fetchone()
        if not t or t["usado"] or t["expira"] < time.time():
            registrar_intento(conn, "reset-fallo", "-", ip)
            raise HTTPException(400, "El enlace no es válido o ha caducado. Pide uno nuevo.")
        u = conn.execute("SELECT * FROM usuarios WHERE id=? AND activo=1", (t["usuario_id"],)).fetchone()
        if not u:
            raise HTTPException(400, "El enlace no es válido o ha caducado. Pide uno nuevo.")
        conn.execute("UPDATE usuarios SET password=?, verificado=1 WHERE id=?", (hash_password(data.password), u["id"]))
        conn.execute("UPDATE reset_tokens SET usado=1 WHERE token_hash=?", (h,))
        conn.execute("DELETE FROM sesiones WHERE usuario_id=?", (u["id"],))      # cierra sesiones abiertas
        conn.execute("DELETE FROM intentos WHERE tipo='login' AND email=?", (u["email"],))  # levanta bloqueos
    return {"ok": True, "rol": u["rol"]}


@app.get("/api/me")
def me(u=Depends(usuario_actual)):
    return dict(u) | {"verificado": bool(u["verificado"])}


@app.post("/api/logout", status_code=204)
def logout(authorization: str = Header(default="")):
    with db() as conn:
        conn.execute("DELETE FROM sesiones WHERE token=?", (authorization.removeprefix("Bearer ").strip(),))


@app.get("/api/tiendas")
def listar_tiendas():
    with db() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM tiendas ORDER BY nombre")]


def leer_catalogo(conn, incluir_inactivos: bool = False) -> list[dict]:
    filtro = "" if incluir_inactivos else "WHERE activo=1"
    out = []
    for t in conn.execute(f"SELECT * FROM tiendas {filtro} ORDER BY nombre").fetchall():
        prods = conn.execute(
            f"SELECT id, nombre, precio, unidad, activo FROM productos WHERE tienda_id=? {'' if incluir_inactivos else 'AND activo=1'} ORDER BY nombre",
            (t["id"],),
        ).fetchall()
        if prods or incluir_inactivos:  # el público no ve tiendas sin productos
            out.append({**dict(t), "productos": [dict(p) for p in prods]})
    return out


@app.get("/api/catalogo")
def catalogo():
    """Catálogo activo agrupado por tienda."""
    with db() as conn:
        return leer_catalogo(conn)


@app.post("/api/pedidos", status_code=201)
def crear_pedido(data: PedidoIn, u=Depends(usuario_actual)):
    if u["rol"] == "cliente" and not u["verificado"]:
        raise HTTPException(403, "Confirma tu email para poder pedir. Te enviamos un enlace al registrarte (puedes pedir otro).")
    """Crea un pedido multi-tienda con UNA sola entrega."""
    with db() as conn:
        ids = [i.producto_id for i in data.items]
        marcas = ",".join("?" * len(ids))
        prods = {
            r["id"]: r
            for r in conn.execute(
                f"""SELECT p.* FROM productos p JOIN tiendas t ON t.id = p.tienda_id
                    WHERE p.id IN ({marcas}) AND p.activo=1 AND t.activo=1""", ids)
        }
        faltan = set(ids) - set(prods)
        if faltan:
            raise HTTPException(400, f"Productos no disponibles: {sorted(faltan)}")

        subtotal = round(sum(prods[i.producto_id]["precio"] * i.cantidad for i in data.items), 2)
        n_tiendas = len({prods[i.producto_id]["tienda_id"] for i in data.items})
        tarifa = calcular_tarifa(subtotal, n_tiendas)
        pedido_id = uuid.uuid4().hex[:8].upper()

        conn.execute(
            """INSERT INTO pedidos(id, user_id, cliente, telefono, direccion_entrega, franja, estado,
                                   subtotal, tarifa, total, creado, notas)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (pedido_id, u["id"], data.cliente, data.telefono, data.direccion_entrega, data.franja,
             Estado.PENDIENTE_PAGO.value, subtotal, tarifa, round(subtotal + tarifa, 2),
             datetime.now().isoformat(timespec="seconds"), data.notas),
        )
        for i in data.items:
            p = prods[i.producto_id]
            conn.execute(
                """INSERT INTO pedido_items(pedido_id, tienda_id, producto_id, nombre, precio, cantidad)
                   VALUES (?,?,?,?,?,?)""",
                (pedido_id, p["tienda_id"], p["id"], p["nombre"], p["precio"], i.cantidad),
            )
        return cargar_pedido(conn, pedido_id)


@app.get("/api/pedidos/{pedido_id}")
def ver_pedido(pedido_id: str, u=Depends(usuario_actual)):
    with db() as conn:
        p = cargar_pedido(conn, pedido_id.upper())
        if u["rol"] not in ("repartidor", "admin") and p["user_id"] != u["id"]:
            raise HTTPException(404, "Pedido no encontrado")
        return p


@app.get("/api/mis-pedidos")
def mis_pedidos(u=Depends(usuario_actual)):
    with db() as conn:
        rows = conn.execute("SELECT id FROM pedidos WHERE user_id=? ORDER BY creado DESC, rowid DESC", (u["id"],)).fetchall()
        return [cargar_pedido(conn, r["id"]) for r in rows]


@app.get("/api/pedidos", dependencies=[Depends(solo_repartidor)])
def listar_pedidos(estado: Optional[Estado] = None):
    """Para el panel del repartidor / administración."""
    with db() as conn:
        if estado:
            rows = conn.execute(
                "SELECT id FROM pedidos WHERE estado=? AND estado!='pendiente_pago' ORDER BY creado DESC, rowid DESC",
                (estado.value,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id FROM pedidos WHERE estado!='pendiente_pago' ORDER BY creado DESC, rowid DESC"
            ).fetchall()
        return [cargar_pedido(conn, r["id"]) for r in rows]


@app.patch("/api/pedidos/{pedido_id}/estado", dependencies=[Depends(solo_repartidor)])
def cambiar_estado(pedido_id: str, body: EstadoIn):
    if body.estado == Estado.PENDIENTE_PAGO:
        raise HTTPException(400, "Ese estado solo lo gestiona el pago")
    with db() as conn:
        p = cargar_pedido(conn, pedido_id.upper())
        if p["estado"] in (Estado.CANCELADO.value, Estado.ENTREGADO.value):
            raise HTTPException(409, "El pedido ya está cerrado")
        if body.estado == Estado.CANCELADO and p["pago_estado"] == "pagado":
            raise HTTPException(409, "No se puede cancelar un pedido pagado: los reembolsos aún no están disponibles")
        if p["pago_estado"] != "pagado":
            raise HTTPException(400, "El pedido aún no está pagado")
        conn.execute("UPDATE pedidos SET estado=? WHERE id=?", (body.estado.value, pedido_id.upper()))
        return cargar_pedido(conn, pedido_id.upper())


@app.post("/api/pedidos/{pedido_id}/items/{item_id}/recogido", dependencies=[Depends(solo_repartidor)])
def marcar_recogido(pedido_id: str, item_id: int):
    """El repartidor marca cada artículo recogido; al completar todos pasa a EN_CAMINO."""
    pid = pedido_id.upper()
    with db() as conn:
        p = cargar_pedido(conn, pid)
        if p["pago_estado"] != "pagado":
            raise HTTPException(400, "El pedido aún no está pagado")
        if p["estado"] in (Estado.ENTREGADO.value, Estado.CANCELADO.value):
            raise HTTPException(400, "El pedido ya está cerrado")
        resultado = conn.execute(
            "UPDATE pedido_items SET recogido=1 WHERE id=? AND pedido_id=?", (item_id, pid)
        )
        if not resultado.rowcount:
            raise HTTPException(404, "Artículo no encontrado en este pedido")
        pendientes = conn.execute(
            "SELECT COUNT(*) FROM pedido_items WHERE pedido_id=? AND recogido=0", (pid,)
        ).fetchone()[0]
        nuevo = Estado.EN_CAMINO if pendientes == 0 else Estado.RECOGIENDO
        conn.execute("UPDATE pedidos SET estado=? WHERE id=?", (nuevo.value, pid))
        return cargar_pedido(conn, pid)


# ------------------------------------------------------------------ Administración
class RepartidorIn(BaseModel):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    nombre: str = Field(min_length=2)
    password: str = Field(min_length=8, max_length=128)


class UsuarioPatch(BaseModel):
    activo: Optional[bool] = None
    password: Optional[str] = Field(default=None, min_length=8, max_length=128)


class TiendaIn(BaseModel):
    nombre: str = Field(min_length=2, max_length=80)
    direccion: str = Field(min_length=5, max_length=200)
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    activo: bool = True


class ProductoIn(BaseModel):
    tienda_id: int
    nombre: str = Field(min_length=2, max_length=100)
    precio: float = Field(gt=0, le=10000)
    unidad: str = Field(default="ud", pattern=r"^[A-Za-z]{1,8}$")
    activo: bool = True


class CatalogoCSVIn(BaseModel):
    tienda_id: int
    csv: str = Field(max_length=1_000_000)
    aplicar: bool = False
    vista_hash: Optional[str] = None


def validar_catalogo_csv(conn, data: CatalogoCSVIn):
    """Valida el archivo entero antes de permitir cualquier escritura."""
    if not conn.execute("SELECT 1 FROM tiendas WHERE id=?", (data.tienda_id,)).fetchone():
        raise HTTPException(404, "Tienda no encontrada")
    existentes = {}
    for producto in conn.execute("SELECT id, nombre, precio, unidad, activo FROM productos WHERE tienda_id=? ORDER BY id", (data.tienda_id,)):
        existentes.setdefault(producto['nombre'].strip().casefold(), []).append(dict(producto))
    errores, filas, vistos = [], [], set()
    try:
        lector = csv.DictReader(io.StringIO(data.csv.lstrip('\ufeff'), newline=''), delimiter=';', strict=True)
        if lector.fieldnames != ['nombre', 'precio', 'unidad']:
            raise HTTPException(400, 'La cabecera debe ser exactamente: nombre;precio;unidad')
        for numero, fila in enumerate(lector, 2):
            if numero > 5001:
                raise HTTPException(400, 'El archivo supera el límite de 5.000 productos')
            if None in fila or any(v is None for v in fila.values()):
                errores.append(f'Fila {numero}: se esperan tres columnas'); continue
            nombre, precio, unidad = (fila[k].strip() for k in ('nombre', 'precio', 'unidad'))
            clave = nombre.casefold()
            problemas = []
            if not 2 <= len(nombre) <= 100:
                problemas.append('nombre de 2 a 100 caracteres')
            if clave in vistos:
                problemas.append('nombre repetido en el archivo')
            vistos.add(clave)
            if len(existentes.get(clave, [])) > 1:
                problemas.append('hay varios productos con este nombre en la tienda')
            if not re.fullmatch(r'[A-Za-z]{1,8}', unidad):
                problemas.append('unidad de 1 a 8 letras')
            try:
                if not re.fullmatch(r'\d+(?:[,.]\d{1,2})?', precio):
                    raise InvalidOperation
                importe = Decimal(precio.replace(',', '.'))
                if not Decimal('0.01') <= importe <= Decimal('10000'):
                    raise InvalidOperation
            except InvalidOperation:
                problemas.append('precio entre 0,01 y 10000, con hasta dos decimales')
                importe = Decimal(0)
            if problemas:
                errores.append(f"Fila {numero}: {', '.join(problemas)}")
            else:
                ids = existentes.get(clave, [])
                filas.append({'nombre': nombre, 'precio': float(importe), 'unidad': unidad,
                              'producto_id': ids[0]['id'] if ids else None,
                              'actual': ids[0] if ids else None,
                              'accion': 'actualizar' if ids else 'crear'})
    except csv.Error as exc:
        raise HTTPException(400, f'CSV no válido: {exc}') from exc
    if not filas and not errores:
        errores.append('El archivo no contiene productos')
    return filas, errores


@app.post('/api/admin/catalogo/importar')
def admin_importar_catalogo(data: CatalogoCSVIn, _=Depends(solo_admin)):
    with db() as conn:
        if data.aplicar:
            conn.execute('BEGIN IMMEDIATE')
        filas, errores = validar_catalogo_csv(conn, data)
        if errores:
            return {'aplicado': False, 'errores': errores, 'filas': []}
        vista_hash = hashlib.sha256(json.dumps({'tienda_id': data.tienda_id, 'filas': filas},
                                               ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        if data.aplicar and data.vista_hash != vista_hash:
            raise HTTPException(409, 'El catálogo o el archivo ha cambiado: revisa una nueva vista previa')
        if data.aplicar:
            for fila in filas:
                if fila['producto_id'] is not None:
                    conn.execute('UPDATE productos SET nombre=?, precio=?, unidad=? WHERE id=? AND tienda_id=?',
                                 (fila['nombre'], fila['precio'], fila['unidad'], fila['producto_id'], data.tienda_id))
                else:
                    conn.execute('INSERT INTO productos(tienda_id,nombre,precio,unidad,activo) VALUES (?,?,?,?,1)',
                                 (data.tienda_id, fila['nombre'], fila['precio'], fila['unidad']))
        return {'aplicado': data.aplicar, 'errores': [], 'filas': filas, 'vista_hash': vista_hash}


@app.get("/api/admin/resumen")
def admin_resumen(_=Depends(solo_admin)):
    with db() as conn:
        por_estado = {r["estado"]: r["n"] for r in conn.execute("SELECT estado, COUNT(*) n FROM pedidos GROUP BY estado")}
        cobrado = conn.execute("SELECT COALESCE(SUM(total),0) FROM pedidos WHERE pago_estado='pagado'").fetchone()[0]
        n_rep = conn.execute("SELECT COUNT(*) FROM usuarios WHERE rol='repartidor' AND activo=1").fetchone()[0]
        n_cli = conn.execute("SELECT COUNT(*) FROM usuarios WHERE rol='cliente'").fetchone()[0]
    return {"pedidos_por_estado": por_estado, "cobrado": round(cobrado, 2),
            "repartidores_activos": n_rep, "clientes": n_cli}


@app.get("/api/admin/pedidos")
def admin_pedidos(estado: Optional[Estado] = None, _=Depends(solo_admin)):
    with db() as conn:
        if estado:
            rows = conn.execute("SELECT id FROM pedidos WHERE estado=? ORDER BY creado DESC, rowid DESC LIMIT 200", (estado.value,)).fetchall()
        else:
            rows = conn.execute("SELECT id FROM pedidos ORDER BY creado DESC, rowid DESC LIMIT 200").fetchall()
        return [cargar_pedido(conn, r["id"]) for r in rows]


@app.get("/api/admin/usuarios")
def admin_usuarios(rol: Optional[str] = None, _=Depends(solo_admin)):
    with db() as conn:
        sql = "SELECT id, email, nombre, rol, activo FROM usuarios"
        rows = conn.execute(sql + (" WHERE rol=? ORDER BY nombre" if rol else " ORDER BY rol, nombre"), (rol,) if rol else ()).fetchall()
        return [dict(r) | {"activo": bool(r["activo"])} for r in rows]


@app.post("/api/admin/repartidores", status_code=201)
def admin_crear_repartidor(data: RepartidorIn, _=Depends(solo_admin)):
    email = data.email.lower().strip()
    with db() as conn:
        if conn.execute("SELECT 1 FROM usuarios WHERE email=?", (email,)).fetchone():
            raise HTTPException(409, "Ya existe una cuenta con ese email")
        uid = conn.execute(
            "INSERT INTO usuarios(email, nombre, password, rol, verificado) VALUES (?,?,?,'repartidor',1)",
            (email, data.nombre.strip(), hash_password(data.password)),
        ).lastrowid
    return {"id": uid, "email": email, "nombre": data.nombre.strip(), "rol": "repartidor", "activo": True}


@app.patch("/api/admin/usuarios/{uid}")
def admin_editar_usuario(uid: int, data: UsuarioPatch, admin=Depends(solo_admin)):
    """Desactivar/reactivar una cuenta o cambiarle la contraseña. Cierra sus sesiones abiertas."""
    with db() as conn:
        u = conn.execute("SELECT * FROM usuarios WHERE id=?", (uid,)).fetchone()
        if not u:
            raise HTTPException(404, "Usuario no encontrado")
        if u["id"] == admin["id"] and data.activo is False:
            raise HTTPException(400, "No puedes desactivar tu propia cuenta")
        if data.activo is not None:
            conn.execute("UPDATE usuarios SET activo=? WHERE id=?", (int(data.activo), uid))
        if data.password:
            conn.execute("UPDATE usuarios SET password=? WHERE id=?", (hash_password(data.password), uid))
        if data.activo is False or data.password:
            conn.execute("DELETE FROM sesiones WHERE usuario_id=?", (uid,))
        u = conn.execute("SELECT id, email, nombre, rol, activo FROM usuarios WHERE id=?", (uid,)).fetchone()
        return dict(u) | {"activo": bool(u["activo"])}


@app.get("/api/admin/catalogo")
def admin_catalogo(_=Depends(solo_admin)):
    with db() as conn:
        return leer_catalogo(conn, incluir_inactivos=True)


@app.post("/api/admin/tiendas", status_code=201)
def admin_crear_tienda(data: TiendaIn, _=Depends(solo_admin)):
    with db() as conn:
        if conn.execute("SELECT 1 FROM tiendas WHERE nombre=?", (data.nombre.strip(),)).fetchone():
            raise HTTPException(409, "Ya existe una tienda con ese nombre")
        tid = conn.execute(
            "INSERT INTO tiendas(nombre, direccion, lat, lon, activo) VALUES (?,?,?,?,?)",
            (data.nombre.strip(), data.direccion.strip(), data.lat, data.lon, int(data.activo)),
        ).lastrowid
        return dict(conn.execute("SELECT * FROM tiendas WHERE id=?", (tid,)).fetchone())


@app.put("/api/admin/tiendas/{tid}")
def admin_editar_tienda(tid: int, data: TiendaIn, _=Depends(solo_admin)):
    with db() as conn:
        if not conn.execute("SELECT 1 FROM tiendas WHERE id=?", (tid,)).fetchone():
            raise HTTPException(404, "Tienda no encontrada")
        if conn.execute("SELECT 1 FROM tiendas WHERE nombre=? AND id!=?", (data.nombre.strip(), tid)).fetchone():
            raise HTTPException(409, "Ya existe una tienda con ese nombre")
        conn.execute(
            "UPDATE tiendas SET nombre=?, direccion=?, lat=?, lon=?, activo=? WHERE id=?",
            (data.nombre.strip(), data.direccion.strip(), data.lat, data.lon, int(data.activo), tid),
        )
        return dict(conn.execute("SELECT * FROM tiendas WHERE id=?", (tid,)).fetchone())


@app.delete("/api/admin/tiendas/{tid}", status_code=204)
def admin_baja_tienda(tid: int, _=Depends(solo_admin)):
    """Baja lógica: desaparece del catálogo pero los pedidos antiguos la conservan."""
    with db() as conn:
        if conn.execute("UPDATE tiendas SET activo=0 WHERE id=?", (tid,)).rowcount == 0:
            raise HTTPException(404, "Tienda no encontrada")


@app.post("/api/admin/productos", status_code=201)
def admin_crear_producto(data: ProductoIn, _=Depends(solo_admin)):
    with db() as conn:
        if not conn.execute("SELECT 1 FROM tiendas WHERE id=?", (data.tienda_id,)).fetchone():
            raise HTTPException(400, "La tienda no existe")
        pid = conn.execute(
            "INSERT INTO productos(tienda_id, nombre, precio, unidad, activo) VALUES (?,?,?,?,?)",
            (data.tienda_id, data.nombre.strip(), round(data.precio, 2), data.unidad, int(data.activo)),
        ).lastrowid
        return dict(conn.execute("SELECT * FROM productos WHERE id=?", (pid,)).fetchone())


@app.put("/api/admin/productos/{pid}")
def admin_editar_producto(pid: int, data: ProductoIn, _=Depends(solo_admin)):
    with db() as conn:
        if not conn.execute("SELECT 1 FROM productos WHERE id=?", (pid,)).fetchone():
            raise HTTPException(404, "Producto no encontrado")
        if not conn.execute("SELECT 1 FROM tiendas WHERE id=?", (data.tienda_id,)).fetchone():
            raise HTTPException(400, "La tienda no existe")
        conn.execute(
            "UPDATE productos SET tienda_id=?, nombre=?, precio=?, unidad=?, activo=? WHERE id=?",
            (data.tienda_id, data.nombre.strip(), round(data.precio, 2), data.unidad, int(data.activo), pid),
        )
        return dict(conn.execute("SELECT * FROM productos WHERE id=?", (pid,)).fetchone())


@app.delete("/api/admin/productos/{pid}", status_code=204)
def admin_baja_producto(pid: int, _=Depends(solo_admin)):
    with db() as conn:
        if conn.execute("UPDATE productos SET activo=0 WHERE id=?", (pid,)).rowcount == 0:
            raise HTTPException(404, "Producto no encontrado")


# ----------------------------------------------------------------------------- Pagos
def stripe_post(path: str, data: dict, clave: Optional[str] = None) -> dict:
    """Llamada a la API de Stripe (aislada para poder simularla en tests)."""
    try:
        r = httpx.post(f"https://api.stripe.com/v1/{path}", data=data, auth=(STRIPE_SECRET_KEY, ""),
                       headers={'Idempotency-Key': clave} if clave else {}, timeout=20)
    except httpx.RequestError as exc:
        raise HTTPException(502, "No se pudo contactar con Stripe; inténtalo de nuevo más tarde") from exc
    if r.status_code >= 400:
        raise HTTPException(502, "No se pudo iniciar el pago con Stripe")
    return r.json()


def stripe_get(path: str) -> dict:
    try:
        r = httpx.get(f'https://api.stripe.com/v1/{path}', auth=(STRIPE_SECRET_KEY, ''), timeout=20)
        r.raise_for_status()
        return r.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(502, 'No se pudo consultar el pago en Stripe') from exc


def marcar_pagado(conn, pedido_id: str):
    conn.execute(
        "UPDATE pedidos SET pago_estado='pagado', estado=? WHERE id=? AND estado=?",
        (Estado.PENDIENTE.value, pedido_id, Estado.PENDIENTE_PAGO.value),
    )


def pedido_propio_sin_pagar(conn, pedido_id: str, u) -> dict:
    p = cargar_pedido(conn, pedido_id.upper())
    if p["user_id"] != u["id"]:
        raise HTTPException(404, "Pedido no encontrado")
    if p["pago_estado"] == "pagado":
        raise HTTPException(409, "El pedido ya está pagado")
    if p["estado"] != Estado.PENDIENTE_PAGO.value:
        raise HTTPException(409, "El pedido ya no admite pago")
    return p


@app.get("/api/config")
def config():
    return {"stripe": bool(STRIPE_SECRET_KEY)}


@app.post("/api/pedidos/{pedido_id}/pagar")
def pagar(pedido_id: str, u=Depends(usuario_actual)):
    """Devuelve la URL de pago. El importe sale SIEMPRE de la base de datos, nunca del cliente."""
    with db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        p = pedido_propio_sin_pagar(conn, pedido_id, u)
        if not STRIPE_SECRET_KEY:
            return {"demo": True}
        intento = conn.execute('SELECT * FROM intentos_pago WHERE pedido_id=?', (p['id'],)).fetchone()
        anterior = conn.execute('SELECT stripe_session_id FROM pedidos WHERE id=?', (p['id'],)).fetchone()
        if not intento and anterior['stripe_session_id']:
            raise HTTPException(409, 'Este pedido tiene un pago anterior que debe revisar administración')
        if intento and intento['url']:
            return {"demo": False, "url": intento['url']}
        if intento and time.time() - intento['creado'] >= 23 * 3600:
            raise HTTPException(409, 'El pago necesita revisión por administración antes de volver a intentarlo')
        if not intento:
            clave = 'pedido-' + uuid.uuid4().hex
            conn.execute('INSERT INTO intentos_pago(pedido_id,clave,creado) VALUES (?,?,?)', (p['id'], clave, time.time()))
        else:
            clave = intento['clave']
        # La reserva debe sobrevivir a errores de red y a reinicios del proceso.
        conn.commit()
        sesion = stripe_post("checkout/sessions", {
            "mode": "payment",
            "payment_method_types[0]": "card",
            "locale": "es",
            "customer_email": u["email"],
            "client_reference_id": p["id"],
            "metadata[pedido_id]": p["id"],
            "success_url": f"{PUBLIC_URL}/?pago=ok&pedido={p['id']}",
            "cancel_url": f"{PUBLIC_URL}/?pago=cancelado&pedido={p['id']}",
            "line_items[0][quantity]": 1,
            "line_items[0][price_data][currency]": "eur",
            "line_items[0][price_data][unit_amount]": round(p["total"] * 100),
            "line_items[0][price_data][product_data][name]": f"Pedido Hazmelacompra #{p['id']}",
        }, clave)
        conn.execute('BEGIN IMMEDIATE')
        intento = conn.execute('SELECT session_id FROM intentos_pago WHERE pedido_id=?', (p['id'],)).fetchone()
        if intento['session_id'] and intento['session_id'] != sesion['id']:
            raise HTTPException(409, 'El pago necesita revisión por administración')
        conn.execute('UPDATE intentos_pago SET session_id=?, url=? WHERE pedido_id=?', (sesion['id'], sesion['url'], p['id']))
        conn.execute("UPDATE pedidos SET stripe_session_id=? WHERE id=?", (sesion["id"], p["id"]))
        return {"demo": False, "url": sesion["url"]}


@app.post("/api/pedidos/{pedido_id}/pago-demo")
def pago_demo(pedido_id: str, u=Depends(usuario_actual)):
    """Confirma el pago sin pasarela. Solo existe si NO hay clave de Stripe configurada."""
    if STRIPE_SECRET_KEY:
        raise HTTPException(404, "No disponible")
    with db() as conn:
        p = pedido_propio_sin_pagar(conn, pedido_id, u)
        marcar_pagado(conn, p["id"])
        return cargar_pedido(conn, p["id"])


@app.post("/api/pedidos/{pedido_id}/cancelar")
def cancelar_propio(pedido_id: str, u=Depends(usuario_actual)):
    """El cliente puede cancelar un pedido que todavía no ha pagado."""
    with db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        p = pedido_propio_sin_pagar(conn, pedido_id, u)
        intento = conn.execute('SELECT * FROM intentos_pago WHERE pedido_id=?', (p['id'],)).fetchone()
        anterior = conn.execute('SELECT stripe_session_id FROM pedidos WHERE id=?', (p['id'],)).fetchone()['stripe_session_id']
        if intento:
            if not STRIPE_SECRET_KEY or not intento['session_id']:
                raise HTTPException(409, 'No se puede confirmar el estado del pago. Contacta con administración.')
            session_id = intento['session_id']
            try:
                sesion = stripe_post(f'checkout/sessions/{session_id}/expire', {})
            except HTTPException:
                # La sesión puede haberse cerrado antes de recibir la respuesta; consulta su estado real.
                sesion = stripe_get(f'checkout/sessions/{session_id}')
            if sesion.get('id') != session_id or sesion.get('status') != 'expired' or sesion.get('payment_status') != 'unpaid':
                raise HTTPException(409, 'No se ha podido cancelar: el pago está completado o pendiente de confirmación.')
        elif anterior:
            raise HTTPException(409, 'Este pago anterior necesita revisión por administración.')
        conn.execute("UPDATE pedidos SET estado=? WHERE id=?", (Estado.CANCELADO.value, p["id"]))
        return cargar_pedido(conn, p["id"])


def firma_valida(payload: bytes, cabecera: str, secreto: str, tolerancia: int = 300) -> bool:
    try:
        partes = dict(x.split("=", 1) for x in cabecera.split(","))
        t = int(partes["t"])
    except (ValueError, KeyError):
        return False
    if abs(time.time() - t) > tolerancia:
        return False
    esperada = hmac.new(secreto.encode(), f"{t}.".encode() + payload, hashlib.sha256).hexdigest()
    firmas = [x.split("=", 1)[1] for x in cabecera.split(",") if x.startswith("v1=")]
    return any(secrets.compare_digest(esperada, f) for f in firmas)


@app.post("/api/stripe/webhook")
async def stripe_webhook(request: Request, stripe_signature: str = Header(default="")):
    if not STRIPE_WEBHOOK_SECRET:
        raise HTTPException(503, "Webhook no configurado")
    payload = await request.body()
    if not firma_valida(payload, stripe_signature, STRIPE_WEBHOOK_SECRET):
        raise HTTPException(400, "Firma no válida")
    evento = json.loads(payload)
    if evento.get("type") in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
        sesion = evento["data"]["object"]
        pid = sesion.get("client_reference_id")
        with db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            p = conn.execute("SELECT * FROM pedidos WHERE id=?", (pid,)).fetchone()
            intento = conn.execute('SELECT * FROM intentos_pago WHERE pedido_id=?', (pid,)).fetchone()
            session_id = sesion.get('id')
            coincide = (p and p['stripe_session_id'] == session_id and session_id is not None)
            if intento and not intento['session_id'] and p and p['estado'] == Estado.PENDIENTE_PAGO.value:
                coincide = bool(session_id)
            elif intento and intento['session_id']:
                coincide = intento['session_id'] == session_id
            if (p and sesion.get("payment_status") == "paid"
                    and coincide and sesion.get('currency') == 'eur'
                    and sesion.get("amount_total") == round(p["total"] * 100)):
                if intento and not intento['session_id']:
                    conn.execute('UPDATE intentos_pago SET session_id=? WHERE pedido_id=?', (session_id, pid))
                    conn.execute('UPDATE pedidos SET stripe_session_id=? WHERE id=?', (session_id, pid))
                payment_intent = sesion.get('payment_intent')
                if intento and isinstance(payment_intent, str) and re.fullmatch(r'pi_[A-Za-z0-9_]+', payment_intent):
                    conn.execute('UPDATE intentos_pago SET payment_intent_id=? WHERE pedido_id=? AND (payment_intent_id IS NULL OR payment_intent_id=?)',
                                 (payment_intent, pid, payment_intent))
                marcar_pagado(conn, pid)
    return {"recibido": True}


# Frontend estático
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


@app.get("/")
def index():
    return FileResponse(BASE_DIR / "static" / "index.html")


@app.get("/verificar")
def pagina_verificar():
    return FileResponse(BASE_DIR / "static" / "verificar.html")


@app.get("/restablecer")
def pagina_restablecer():
    return FileResponse(BASE_DIR / "static" / "restablecer.html")


@app.get("/admin")
def panel_admin():
    return FileResponse(BASE_DIR / "static" / "admin.html")


@app.get("/repartidor")
def panel_repartidor():
    return FileResponse(BASE_DIR / "static" / "repartidor.html")
