"""Fábrica de Encargos — backend día 1 (Hackatón México 2026).

Alcance del día 1 (sáb 5 dic): crear pedido → crear QR CoDi con la API de Pey →
recibir el webhook de pago → asociar el pago al pedido por numRef → estado visible.
Generación del póster cableada el 7 dic (run_generation): arte GPT-Image-2.6
Sunburst + composición PIL con el texto comercial como capa aparte (spec v4.1),
reintento acotado, tope diario de uso/costo y estados visibles.

Reglas del spec v4.1 que este código ya cumple:
- Asociación por numRef (dato del integrador), nunca por codiQrId.
- Deduplicación por webhook-id (entrega) y por transactionId (pago).
- Un pago correcto marca el pedido; monto distinto o pago adicional = incidencia,
  sin autorizar generación.
- El pedido conserva TODOS los QR emitidos (renovación de QR incluida).
- Procesa ambos eventos: codi.qr.payment_received y codi.pn.payment_received.
- Verificación del receptor completa (C1–C7, 6 dic 2026): solo los dos eventos
  de pago (sin inferir el tipo), transactionId obligatorio, ventana de
  expiración del QR, amount numérico, secreto mal formado = 401, rate limiting
  por IP y SQLite en WAL con timeout explícito.

Contrato de la API según snapshot OpenAPI "CoDi API" 2026-10-20 (docs.pey.mx).
Verificar contra https://docs.pey.mx/openapi.json antes de la primera llamada real.
"""
import base64
import hashlib
import hmac
import json
import os
import sqlite3
import threading
import time
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from image_gen import ImageGenError, STYLES, generate_poster

load_dotenv()

PEY_API_KEY = os.environ.get("PEY_API_KEY", "")
PEY_WEBHOOK_SECRET = os.environ.get("PEY_WEBHOOK_SECRET", "")
PEY_BANK_ACCOUNT_ID = os.environ.get("PEY_BANK_ACCOUNT_ID", "")  # opcional; omitir = cuenta vinculada a la llave
PEY_API_KEY_ID = os.environ.get("PEY_API_KEY_ID", "")  # ID de la llave API en portal.pey.mx → Desarrollador (no la llave). Sin él no se contrasta apiKeyId.
QR_EXPIRATION_SECONDS = int(os.environ.get("QR_EXPIRATION_SECONDS", "600"))
DATABASE_PATH = os.environ.get("DATABASE_PATH", "fabrica.db")
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")  # llave de OpenAI (cuenta de Milton Eloir); nunca en código
MAX_POSTERS_PER_DAY = int(os.environ.get("MAX_POSTERS_PER_DAY", "10"))  # tope de uso/costo de la demo pública
# Tarifa del servicio, fija en el servidor (9 dic 2026): el precio del
# formulario es el precio de la PROMOCIÓN (va en el póster, en metadata.price),
# nunca el monto a cobrar. Antes app.js mandaba ese precio como amount y el
# servidor lo aceptaba tal cual: con $80 en la promoción cobraba $80.
SERVICE_FEE_MXN = float(os.environ.get("SERVICE_FEE_MXN", "30"))
POSTERS_DIR = os.environ.get("POSTERS_DIR", "posters")
GENERATION_MAX_ATTEMPTS = 3  # reintento acotado (riesgo central «pagó y no recibió»)
PEY_API_BASE = "https://api.pey.mx"

ALLOWED_EVENT_TYPES = {"codi.qr.payment_received", "codi.pn.payment_received"}

# Rate limiting en memoria (sin infraestructura nueva): (límite, ventana en s) por IP.
RATE_LIMIT_ORDERS = (10, 60)
RATE_LIMIT_QR = (30, 60)
RATE_LIMIT_WEBHOOK = (120, 60)

app = FastAPI(title="Fábrica de Encargos — backend")


def pey_surrogate_token() -> str:
    """Token Bearer para Pey desde el conector custom.pey (sin llave en .env).

    En la VM de Muse la llave vive en el Secure Vault como conector
    custom.pey; authd entrega un sustituto hsurr: que se intercambia por la
    llave real solo en la petición aprobada a api.pey.mx. En Railway se usa
    PEY_API_KEY del entorno, sin pasar por aquí.
    """
    import os
    import sys

    skills_bin = "/opt/muse/skills/custom-connector-setup/bin"
    if not os.path.isdir(skills_bin):
        raise HTTPException(500, "PEY_API_KEY no está configurada en el entorno (Railway → Variables).")
    sys.path.insert(0, skills_bin)
    try:
        from dynamic_credentials import (
            DynamicCredentialError,
            dynamic_credential_entry,
            ensure_allowed_url,
        )
    except ImportError as exc:
        raise HTTPException(500, "PEY_API_KEY no está configurada en el entorno (Railway → Variables).") from exc

    ensure_allowed_url(f"{PEY_API_BASE}/codi/qr", ["api.pey.mx"])
    try:
        entry = dynamic_credential_entry("custom.pey")
    except DynamicCredentialError as exc:
        raise HTTPException(500, f"Sin credencial de Pey disponible: {exc}") from exc
    return str(entry["surrogate"])


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DATABASE_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db() -> None:
    with closing(db()) as conn, conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS orders (
                id          TEXT PRIMARY KEY,
                num_ref     TEXT NOT NULL UNIQUE,
                amount      REAL NOT NULL,
                concept     TEXT NOT NULL DEFAULT '',
                status      TEXT NOT NULL DEFAULT 'pendiente_pago',
                metadata    TEXT NOT NULL DEFAULT '{}',
                created_at  TEXT NOT NULL,
                paid_at     TEXT
            );
            CREATE TABLE IF NOT EXISTS qrs (
                id             TEXT PRIMARY KEY,   -- id (IDC) que devuelve Pey
                order_id       TEXT NOT NULL REFERENCES orders(id),
                num_ref        TEXT NOT NULL,
                qr_string      TEXT,
                qr_image       TEXT,               -- base64 PNG (generateImage=true)
                expiration     INTEGER NOT NULL,
                expires_at     TEXT,               -- ISO: created_at + expiration (C4)
                raw_response   TEXT,
                created_at     TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS payments (
                transaction_id TEXT PRIMARY KEY,
                order_id       TEXT REFERENCES orders(id),
                num_ref        TEXT,
                amount         REAL,
                event_type     TEXT,
                codi_qr_id     TEXT,
                bank_account_id TEXT,
                concept        TEXT,
                date_paid      TEXT,
                metadata       TEXT,
                raw_payload    TEXT,
                received_at    TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS incidencias (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id       TEXT REFERENCES orders(id),
                kind           TEXT NOT NULL,  -- monto_distinto | pago_adicional | pago_sin_pedido | receptor_distinto | qr_expirado
                detail         TEXT,
                transaction_id TEXT,
                created_at     TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS webhook_events (
                webhook_id     TEXT PRIMARY KEY,
                event_type     TEXT,
                transaction_id TEXT,
                result         TEXT NOT NULL,  -- aplicado | duplicado | incidencia | sin_pedido | rechazado
                received_at    TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS posters (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id    TEXT NOT NULL REFERENCES orders(id),
                status      TEXT NOT NULL,  -- generando | listo | error
                art_path    TEXT,
                poster_path TEXT,
                attempts    INTEGER NOT NULL DEFAULT 0,
                last_error  TEXT,
                usage_json  TEXT,
                cost_usd    REAL,
                latency_s   REAL,
                created_at  TEXT NOT NULL,
                updated_at  TEXT NOT NULL
            );
            """
        )
        # Migración C4: los QR creados antes de este cambio no tienen expires_at.
        cols = [r[1] for r in conn.execute("PRAGMA table_info(qrs)").fetchall()]
        if "expires_at" not in cols:
            conn.execute("ALTER TABLE qrs ADD COLUMN expires_at TEXT")


@app.on_event("startup")
def _startup() -> None:
    init_db()
    if not PEY_WEBHOOK_SECRET:
        print("[fabrica] ¡ADVERTENCIA! PEY_WEBHOOK_SECRET no está configurado: "
              "todos los webhooks serán rechazados (firma no verificable). "
              "Configúralo en .env (secreto whsec_… de portal.pey.mx → Desarrollador).")
    elif _decoded_webhook_key() is None:
        print("[fabrica] ¡ADVERTENCIA! PEY_WEBHOOK_SECRET está mal formado (base64 inválido): "
              "todos los webhooks serán rechazados (401). Revisa el valor en .env.")
    if not PEY_API_KEY_ID:
        print("[fabrica] Nota: PEY_API_KEY_ID no está configurado: el apiKeyId del webhook "
              "no se contrasta (C1 parcial). Consíguelo en portal.pey.mx → Desarrollador → API Keys.")


# ---------------------------------------------------------------- rate limiting
_rate_buckets: dict[tuple[str, str], list[float]] = {}
_rate_lock = threading.Lock()


def _check_rate_limit(key: str, request: Request, limit: int, window_s: int) -> None:
    """C7 — límite mínimo por IP (ventana deslizante, en memoria, sin infraestructura nueva)."""
    client_ip = request.client.host if request.client else "desconocida"
    now = time.monotonic()
    with _rate_lock:
        bucket = _rate_buckets.setdefault((key, client_ip), [])
        bucket[:] = [t for t in bucket if t > now - window_s]
        if len(bucket) >= limit:
            raise HTTPException(429, "Demasiadas solicitudes", headers={"Retry-After": str(window_s)})
        bucket.append(now)


# ---------------------------------------------------------------- pedidos / QR
class OrderIn(BaseModel):
    # amount se acepta por compatibilidad pero se IGNORA: el cobro siempre es
    # SERVICE_FEE_MXN, fijado en el servidor. El precio de la promoción viaja
    # en metadata.price y solo se imprime en el póster.
    amount: float | None = None
    concept: str = ""
    metadata: dict | None = None


def next_num_ref(conn: sqlite3.Connection) -> str:
    """numRef de Pey: ^[0-9]{1,7}$. Secuencial desde 100001 para no chocar con el default '0'."""
    row = conn.execute(
        "SELECT COALESCE(MAX(CAST(num_ref AS INTEGER)), 100000) + 1 FROM orders"
    ).fetchone()
    return str(row[0])


def _daily_usage_count(conn: sqlite3.Connection) -> int:
    """Pósteres en curso o listos hoy (UTC) + pedidos pagados sin póster aún.

    El tope de la demo pública es de costo: cada póster pagado cuenta,
    aunque la generación todavía no haya terminado.
    """
    row = conn.execute(
        "SELECT COUNT(*) FROM ("
        "  SELECT order_id FROM posters"
        "  WHERE date(created_at) = date('now') AND status IN ('generando', 'listo')"
        "  UNION SELECT id FROM orders"
        "  WHERE date(created_at) = date('now') AND status IN ('pagado', 'generando')"
        ")"
    ).fetchone()
    return row[0]


@app.post("/orders")
def create_order(body: OrderIn, request: Request):
    _check_rate_limit("orders", request, *RATE_LIMIT_ORDERS)
    fee = SERVICE_FEE_MXN  # tarifa del servicio; nunca el monto del cliente
    with closing(db()) as conn:
        if _daily_usage_count(conn) >= MAX_POSTERS_PER_DAY:
            raise HTTPException(
                429,
                f"Límite diario de la demo alcanzado ({MAX_POSTERS_PER_DAY} pósteres/día). Vuelve mañana.",
            )
    order_id = uuid.uuid4().hex
    with closing(db()) as conn, conn:
        num_ref = next_num_ref(conn)
        conn.execute(
            "INSERT INTO orders (id, num_ref, amount, concept, metadata, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (order_id, num_ref, fee, body.concept,
             json.dumps(body.metadata or {}), now_iso()),
        )
    return {"id": order_id, "num_ref": num_ref, "amount": fee, "status": "pendiente_pago"}


@app.post("/orders/{order_id}/qr")
def create_qr(order_id: str, request: Request):
    _check_rate_limit("qr", request, *RATE_LIMIT_QR)
    with closing(db()) as conn:
        order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if order is None:
        raise HTTPException(404, "Pedido no encontrado")
    if order["status"] == "pagado":
        raise HTTPException(409, "El pedido ya está pagado")

    payload = {
        "amount": order["amount"],
        "concept": (order["concept"] or "Fábrica de Encargos")[:40],
        "expiration": QR_EXPIRATION_SECONDS,
        "numRef": order["num_ref"],
        "generateImage": True,
        "metadata": {"orderId": order_id},
    }
    if PEY_BANK_ACCOUNT_ID:
        payload["bankAccountId"] = PEY_BANK_ACCOUNT_ID

    token = PEY_API_KEY or pey_surrogate_token()
    # Proxy explícito: httpx no sabe parsear los literales IPv6 con corchetes
    # ([::1], [fd8b:...]) que trae no_proxy en esta VM y revienta al crear el
    # cliente (InvalidURL Invalid port ':1]'). Con proxy explícito no lee el
    # entorno. En Railway no hay proxy y se omite.
    _proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY") or None
    try:
        resp = httpx.post(
            f"{PEY_API_BASE}/codi/qr",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json=payload,
            timeout=30,
            proxy=_proxy,
        )
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"Error de red contra Pey: {exc}") from exc
    if resp.status_code != 201:
        raise HTTPException(resp.status_code, f"Pey rechazó el QR: {resp.text[:500]}")

    data = resp.json()  # {id, qrString, qrImage}
    qr_id = data.get("id")
    created_at = now_iso()
    expires_at = (datetime.now(timezone.utc) + timedelta(seconds=QR_EXPIRATION_SECONDS)).isoformat()
    with closing(db()) as conn, conn:
        conn.execute(
            "INSERT INTO qrs (id, order_id, num_ref, qr_string, qr_image, expiration, expires_at, raw_response, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (qr_id, order_id, order["num_ref"], data.get("qrString"), data.get("qrImage"),
             QR_EXPIRATION_SECONDS, expires_at, json.dumps(data), created_at),
        )
    return {
        "qr_id": qr_id,
        "num_ref": order["num_ref"],
        "qr_string": data.get("qrString"),
        "qr_image": data.get("qrImage"),
        "expires_in": QR_EXPIRATION_SECONDS,
        "expires_at": expires_at,
    }


@app.get("/orders/{order_id}")
def get_order(order_id: str):
    with closing(db()) as conn:
        order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        if order is None:
            raise HTTPException(404, "Pedido no encontrado")
        qrs = conn.execute(
            "SELECT id, num_ref, expiration, expires_at, created_at FROM qrs WHERE order_id = ? ORDER BY created_at",
            (order_id,),
        ).fetchall()
        payments = conn.execute(
            "SELECT transaction_id, amount, event_type, date_paid FROM payments WHERE order_id = ? ORDER BY received_at",
            (order_id,),
        ).fetchall()
        incidencias = conn.execute(
            "SELECT kind, detail, transaction_id, created_at FROM incidencias WHERE order_id = ? ORDER BY created_at",
            (order_id,),
        ).fetchall()
        poster = conn.execute(
            "SELECT status, attempts, last_error, cost_usd, latency_s, updated_at FROM posters"
            " WHERE order_id = ? ORDER BY id DESC LIMIT 1",
            (order_id,),
        ).fetchone()
    poster_info = None
    if poster:
        poster_info = {
            "status": poster["status"],
            "attempts": poster["attempts"],
            "last_error": poster["last_error"],
            "cost_usd": poster["cost_usd"],
            "latency_s": poster["latency_s"],
            "updated_at": poster["updated_at"],
            "poster_url": f"/orders/{order_id}/poster" if poster["status"] == "listo" else None,
        }
    return {
        "id": order["id"],
        "num_ref": order["num_ref"],
        "amount": order["amount"],
        "status": order["status"],
        "created_at": order["created_at"],
        "paid_at": order["paid_at"],
        "qrs": [dict(r) for r in qrs],
        "payments": [dict(r) for r in payments],
        "incidencias": [dict(r) for r in incidencias],
        "poster": poster_info,
        # Texto de resolución manual (spec v4.1): visible cuando la generación falla.
        "resolution": RESOLUTION_TEXT if order["status"] == "error_generacion" else None,
    }


@app.get("/orders/{order_id}/poster")
def get_poster(order_id: str):
    """Descarga el póster PNG final (solo cuando está listo)."""
    with closing(db()) as conn:
        row = conn.execute(
            "SELECT poster_path, status FROM posters WHERE order_id = ? ORDER BY id DESC LIMIT 1",
            (order_id,),
        ).fetchone()
    if row is None or row["status"] != "listo" or not row["poster_path"]:
        raise HTTPException(409, "El póster todavía no está listo")
    if not os.path.exists(row["poster_path"]):
        raise HTTPException(404, "Archivo del póster no encontrado en el servidor")
    return FileResponse(row["poster_path"], media_type="image/png",
                        filename=f"poster-{order_id}.png")


@app.post("/orders/{order_id}/retry-generation")
def retry_generation(order_id: str, request: Request):
    """Resolución manual: reintenta la generación de un pedido con pago confirmado.

    Solo cuando el pedido está en error_generacion (o pagado sin póster).
    """
    _check_rate_limit("retry", request, 5, 60)
    with closing(db()) as conn:
        order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if order is None:
        raise HTTPException(404, "Pedido no encontrado")
    if order["status"] not in ("error_generacion", "pagado"):
        raise HTTPException(409, f"No se puede reintentar: el pedido está {order['status']}")
    threading.Thread(target=run_generation, args=(order_id,), daemon=True).start()
    return {"ok": True, "status": "generando"}


# ---------------------------------------------------------------- webhook Pey
def _decoded_webhook_key() -> bytes | None:
    """Clave HMAC del secreto whsec_…, o None si no hay secreto válido.

    C6: un secreto mal formado (base64 inválido) se trata como «sin secreto
    válido» (401 en cada webhook + aviso al arrancar), no como 500.
    """
    if not PEY_WEBHOOK_SECRET:
        return None
    secret = PEY_WEBHOOK_SECRET
    try:
        # validate=True: con validate=False, b64decode descarta en silencio los
        # caracteres fuera del alfabeto y un secreto basura parecería válido.
        # R1: un secreto literal "whsec_" decodifica a b""; una clave vacía
        # no es un secreto válido.
        key = base64.b64decode(secret[6:], validate=True) if secret.startswith("whsec_") else secret.encode()
        return key or None
    except Exception:
        return None


def verify_signature(webhook_id: str, timestamp: str, signature_header: str, body: bytes) -> bool:
    """Standard Webhooks: v1,base64(hmac-sha256(key, '{id}.{ts}.{body}')).

    Fail-closed: sin secreto configurado la verificación NO pasa nunca.
    Un webhook no verificado no debe marcar un pedido como pagado.
    """
    key = _decoded_webhook_key()
    if key is None:
        return False
    signed = f"{webhook_id}.{timestamp}.".encode() + body
    expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    for entry in signature_header.split():
        if entry.startswith("v1,") and hmac.compare_digest(entry[3:], expected):
            return True
    return False


# ---------------------------------------------------------------- generación del póster
RESOLUTION_TEXT = (
    "Tu pago está reconocido. El póster no se generó todavía: estamos reintentando. "
    "Si el problema persiste, escribe a contacto@nuevesiete.com con tu número de referencia "
    "y te respondemos en 24 h. Si el encargo no puede entregarse, la devolución se hace "
    "desde el banco del comercio (Pey no revierte pagos liquidados)."
)


def _set_order_status(order_id: str, status: str) -> None:
    with closing(db()) as conn, conn:
        conn.execute("UPDATE orders SET status = ? WHERE id = ?", (status, order_id))


def _poster_paths(order_id: str) -> tuple[str, str]:
    os.makedirs(POSTERS_DIR, exist_ok=True)
    return (
        os.path.join(POSTERS_DIR, f"art-{order_id}.png"),
        os.path.join(POSTERS_DIR, f"poster-{order_id}.png"),
    )


def run_generation(order_id: str) -> None:
    """Genera el póster en segundo plano: pagado → generando → listo | error_generacion.

    Reintento acotado (3 intentos) solo para errores transitorios. Un error de
    configuración (sin llave de OpenAI) falla de inmediato, sin reintentos
    inútiles. El estado queda siempre visible en GET /orders/{id}; nunca una
    pantalla de «generando» sin salida (riesgo central del spec v4.1).
    """
    with closing(db()) as conn:
        order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if order is None or order["status"] not in ("pagado", "error_generacion"):
        return
    meta = json.loads(order["metadata"] or "{}")
    occasion = str(meta.get("occasion") or "negocio")
    text = str(meta.get("text") or meta.get("concept") or "Promoción")
    style = str(meta.get("style") or "moderno")
    if style not in STYLES:
        style = "moderno"
    offer = str(meta.get("offer") or text)
    date_text = str(meta.get("date") or "")
    contact = str(meta.get("contact") or "")
    # Precio de la PROMOCIÓN para el póster: metadata.price. El monto del
    # pedido (order.amount) es la tarifa del servicio ($30) y NO va en el
    # cartel. Fallback a order.amount solo para pedidos viejos sin price.
    try:
        promo_price = float(meta.get("price"))
    except (TypeError, ValueError):
        promo_price = float(order["amount"])

    _set_order_status(order_id, "generando")
    with closing(db()) as conn, conn:
        row = conn.execute(
            "SELECT id FROM posters WHERE order_id = ? ORDER BY id DESC LIMIT 1", (order_id,)
        ).fetchone()
        if row:
            conn.execute(
                "UPDATE posters SET status='generando', attempts=0, last_error=NULL, updated_at=? WHERE id=?",
                (now_iso(), row["id"]),
            )
        else:
            conn.execute(
                "INSERT INTO posters (order_id, status, attempts, created_at, updated_at)"
                " VALUES (?, 'generando', 0, ?, ?)",
                (order_id, now_iso(), now_iso()),
            )
    art_path, poster_path = _poster_paths(order_id)

    last_error = ""
    for attempt in range(1, GENERATION_MAX_ATTEMPTS + 1):
        try:
            with closing(db()) as conn:
                # Guarda de carrera: la creación ya aplica el tope; aquí el
                # pedido mismo ya cuenta como «generando», por eso es > y no >=.
                if _daily_usage_count(conn) > MAX_POSTERS_PER_DAY:
                    raise ImageGenError(
                        f"Límite diario de la demo alcanzado ({MAX_POSTERS_PER_DAY} pósteres/día).",
                        retryable=False,
                    )
            art_png, poster_png, usage, cost_usd, latency = generate_poster(
                OPENAI_API_KEY, occasion, text, style, offer,
                promo_price, date_text, contact,
            )
            with open(art_path, "wb") as f:
                f.write(art_png)
            with open(poster_path, "wb") as f:
                f.write(poster_png)
            with closing(db()) as conn, conn:
                conn.execute(
                    "UPDATE posters SET status='listo', art_path=?, poster_path=?, attempts=?,"
                    " usage_json=?, cost_usd=?, latency_s=?, updated_at=? WHERE order_id=? AND status='generando'",
                    (art_path, poster_path, attempt, json.dumps(usage or {}),
                     cost_usd, latency, now_iso(), order_id),
                )
            _set_order_status(order_id, "listo")
            print(f"[fabrica] póster listo pedido={order_id} costo_usd={cost_usd} latencia_s={latency:.1f}")
            return
        except ImageGenError as exc:
            last_error = exc.message
            print(f"[fabrica] generación intento {attempt}/{GENERATION_MAX_ATTEMPTS} pedido={order_id}: {exc.message}")
            if not exc.retryable:
                break
            if attempt < GENERATION_MAX_ATTEMPTS:
                time.sleep(2 * attempt)
        except Exception as exc:  # error inesperado (PIL, disco…): reintentable
            last_error = f"Error interno de generación: {exc}"
            print(f"[fabrica] generación intento {attempt}/{GENERATION_MAX_ATTEMPTS} pedido={order_id}: {last_error}")
            if attempt < GENERATION_MAX_ATTEMPTS:
                time.sleep(2 * attempt)

    with closing(db()) as conn, conn:
        conn.execute(
            "UPDATE posters SET status='error', attempts=?, last_error=?, updated_at=? WHERE order_id=? AND status='generando'",
            (attempt, last_error, now_iso(), order_id),
        )
    _set_order_status(order_id, "error_generacion")
    print(f"[fabrica] póster FALLIDO pedido={order_id}: {last_error}")


def on_payment_confirmed(order_row) -> None:
    """Gancho de confirmación: el disparo real es el hilo de run_generation tras el commit."""
    print(f"[fabrica] pago confirmado pedido={order_row['id']} numRef={order_row['num_ref']} "
          f"monto={order_row['amount']} — generación en marcha")


def _record_webhook_event(webhook_id: str, event_type, txid, result: str) -> None:
    """Registra el evento en su propia transacción (sobrevive al 400 y al retorno)."""
    if not webhook_id:
        return
    with closing(db()) as conn, conn:
        conn.execute(
            "INSERT OR IGNORE INTO webhook_events (webhook_id, event_type, transaction_id, result, received_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (webhook_id, event_type, txid, result, now_iso()),
        )


def _receptor_mismatch(conn: sqlite3.Connection, order, payload: dict) -> str | None:
    """C1 — contrasta los identificadores del payload con lo esperado.

    Devuelve el detalle del primer desajuste, o None si todo coincide (o no hay
    nada que contrastar). Solo se contrasta lo configurable: si PEY_API_KEY_ID
    o PEY_BANK_ACCOUNT_ID no están configurados, esa comprobación se salta
    (queda anotado al arrancar y en .env.example).
    """
    api_key_id = payload.get("apiKeyId")
    if api_key_id and PEY_API_KEY_ID and api_key_id != PEY_API_KEY_ID:
        return f"apiKeyId recibido {api_key_id}, esperado {PEY_API_KEY_ID}"
    bank_account_id = payload.get("bankAccountId")
    if bank_account_id and PEY_BANK_ACCOUNT_ID and bank_account_id != PEY_BANK_ACCOUNT_ID:
        return f"bankAccountId recibido {bank_account_id}, esperado {PEY_BANK_ACCOUNT_ID}"
    codi_qr_id = payload.get("codiQrId")
    if codi_qr_id:
        found = conn.execute(
            "SELECT 1 FROM qrs WHERE id = ? AND order_id = ?", (codi_qr_id, order["id"])
        ).fetchone()
        if not found:
            return f"codiQrId {codi_qr_id} no es un QR emitido para este pedido"
    return None


def _qr_expired_detail(conn: sqlite3.Connection, order, payload: dict) -> str | None:
    """C4 — comprueba la ventana de 600 s del QR (solo eventos QR con codiQrId).

    Devuelve el detalle si el pago llegó fuera de ventana. Los eventos PN no
    llevan QR y no se les aplica ventana.
    """
    codi_qr_id = payload.get("codiQrId")
    if not codi_qr_id:
        return None
    row = conn.execute(
        "SELECT created_at, expiration, expires_at FROM qrs WHERE id = ? AND order_id = ?",
        (codi_qr_id, order["id"]),
    ).fetchone()
    if row is None:
        return None  # QR desconocido: ya lo marca C1.
    expires_at = row["expires_at"]
    if not expires_at:
        # QR creado antes de la migración C4: ventana desde created_at + expiration.
        created = datetime.fromisoformat(row["created_at"])
        expires_at = (created + timedelta(seconds=row["expiration"] or QR_EXPIRATION_SECONDS)).isoformat()
    if datetime.now(timezone.utc) > datetime.fromisoformat(expires_at):
        return f"QR {codi_qr_id} expiró el {expires_at} (ventana {row['expiration']} s)"
    return None


@app.post("/webhook/pey")
async def pey_webhook(request: Request):
    body = await request.body()
    webhook_id = request.headers.get("webhook-id", "")
    timestamp = request.headers.get("webhook-timestamp", "")
    signature = request.headers.get("webhook-signature", "")

    # Fail-closed: sin webhook-id no hay nada que verificar — se rechaza
    # sin tocar el pedido ni registrar el pago.
    if not webhook_id:
        raise HTTPException(401, "Falta webhook-id: webhook no verificable")
    if not verify_signature(webhook_id, timestamp, signature, body):
        raise HTTPException(401, "Firma de webhook inválida")
    _check_rate_limit("webhook", request, *RATE_LIMIT_WEBHOOK)

    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception as exc:
        raise HTTPException(400, "Cuerpo no es JSON válido") from exc

    # C2 — solo los dos eventos de pago; el tipo no se infiere cuando falta.
    event_type = payload.get("type")
    if event_type not in ALLOWED_EVENT_TYPES:
        _record_webhook_event(webhook_id, event_type, payload.get("transactionId"), "rechazado")
        return {"ok": True, "result": "rechazado",
                "detail": "type no permitido o ausente: solo codi.qr.payment_received y codi.pn.payment_received"}

    txid = payload.get("transactionId")
    num_ref = str(payload.get("numRef", ""))
    amount = payload.get("amount")

    # C5 — amount debe ser numérico; si no, 400 y el evento queda registrado.
    try:
        amount_f = float(amount) if amount is not None else 0.0
    except (TypeError, ValueError):
        _record_webhook_event(webhook_id, event_type, txid, "rechazado")
        raise HTTPException(400, "amount no es numérico") from None

    # C3 — sin transactionId no hay forma de deduplicar el pago: se rechaza sin procesar.
    if not txid:
        _record_webhook_event(webhook_id, event_type, txid, "rechazado")
        return {"ok": True, "result": "rechazado",
                "detail": "falta transactionId: el pago no se puede deduplicar"}

    with closing(db()) as conn, conn:
        # 1) Dedupe por webhook-id (entrega repetida)
        if webhook_id:
            seen = conn.execute("SELECT 1 FROM webhook_events WHERE webhook_id = ?", (webhook_id,)).fetchone()
            if seen:
                return {"ok": True, "duplicado": "webhook-id"}

        result = "aplicado"
        paid_order_id = None
        order = conn.execute("SELECT * FROM orders WHERE num_ref = ?", (num_ref,)).fetchone() if num_ref else None

        # 2) Dedupe por transactionId (mismo pago avisado dos veces)
        if txid and conn.execute("SELECT 1 FROM payments WHERE transaction_id = ?", (txid,)).fetchone():
            result = "duplicado"
        else:
            conn.execute(
                "INSERT INTO payments (transaction_id, order_id, num_ref, amount, event_type, codi_qr_id,"
                " bank_account_id, concept, date_paid, metadata, raw_payload, received_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (txid, order["id"] if order else None, num_ref, amount_f, event_type,
                 payload.get("codiQrId"), payload.get("bankAccountId"), payload.get("concept"),
                 payload.get("datePaid"), json.dumps(payload.get("metadata") or {}),
                 json.dumps(payload), now_iso()),
            )
            if order is None:
                result = "sin_pedido"
                conn.execute(
                    "INSERT INTO incidencias (order_id, kind, detail, transaction_id, created_at)"
                    " VALUES (NULL, 'pago_sin_pedido', ?, ?, ?)",
                    (f"Pago sin pedido para numRef={num_ref} monto={amount_f}", txid, now_iso()),
                )
            elif (mismatch := _receptor_mismatch(conn, order, payload)) is not None:
                # C1 — identificadores del receptor no coinciden con lo esperado.
                result = "incidencia"
                conn.execute(
                    "INSERT INTO incidencias (order_id, kind, detail, transaction_id, created_at)"
                    " VALUES (?, 'receptor_distinto', ?, ?, ?)",
                    (order["id"], mismatch, txid, now_iso()),
                )
            elif (expired := _qr_expired_detail(conn, order, payload)) is not None:
                # C4 — pago fuera de la ventana de 600 s del QR: queda pendiente.
                result = "incidencia"
                conn.execute(
                    "INSERT INTO incidencias (order_id, kind, detail, transaction_id, created_at)"
                    " VALUES (?, 'qr_expirado', ?, ?, ?)",
                    (order["id"], expired, txid, now_iso()),
                )
            elif round(amount_f, 2) != round(float(order["amount"]), 2):
                result = "incidencia"
                conn.execute(
                    "INSERT INTO incidencias (order_id, kind, detail, transaction_id, created_at)"
                    " VALUES (?, 'monto_distinto', ?, ?, ?)",
                    (order["id"], f"Esperado {order['amount']}, recibido {amount_f}", txid, now_iso()),
                )
            elif order["status"] == "pagado":
                result = "incidencia"
                conn.execute(
                    "INSERT INTO incidencias (order_id, kind, detail, transaction_id, created_at)"
                    " VALUES (?, 'pago_adicional', ?, ?, ?)",
                    (order["id"], f"Segundo pago real al pedido ya pagado: monto={amount_f}", txid, now_iso()),
                )
            else:
                conn.execute(
                    "UPDATE orders SET status = 'pagado', paid_at = ? WHERE id = ?",
                    (now_iso(), order["id"]),
                )
                paid_order_id = order["id"]
                on_payment_confirmed(order)

        if webhook_id:
            conn.execute(
                "INSERT INTO webhook_events (webhook_id, event_type, transaction_id, result, received_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (webhook_id, event_type, txid, result, now_iso()),
            )
    # Tras el commit: la generación corre en segundo plano, sin bloquear el 200 al webhook.
    if paid_order_id:
        threading.Thread(target=run_generation, args=(paid_order_id,), daemon=True).start()
    return {"ok": True, "result": result}


@app.get("/health")
def health():
    return {"ok": True, "ts": time.time()}


# ---------------------------------------------------------------- página demo
# Sirve el frontend desde el mismo origen que la API (Railway), para que el
# navegador no necesite CORS y el HTML llegue con su Content-Type correcto.
# La demo pública vive en la URL de Railway, no en Pages: Pages sirvió el
# index.html sin Content-Type y el backend no tiene CORS, así que la demo
# en pages.dev no renderizaba ni podía llamar a la API.
# Orden de búsqueda: ./frontend (copia de despliegue) y luego ../frontend (local).
_HERE = os.path.dirname(os.path.abspath(__file__))
_FRONTEND_DIR = os.path.join(_HERE, "frontend")
if not os.path.isdir(_FRONTEND_DIR):
    _FRONTEND_DIR = os.path.join(_HERE, "..", "frontend")
if os.path.isdir(_FRONTEND_DIR):
    app.mount("/", StaticFiles(directory=_FRONTEND_DIR, html=True), name="frontend")
