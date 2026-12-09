"""Simulador LOCAL de webhook de Pey (solo para pruebas E2E en una BD de test).

Firma el payload con PEY_WEBHOOK_SECRET del .env (Standard Webhooks) y lo
envía a localhost:8000/webhook/pey. No toca Pey, no genera QR, no paga nada.

Uso (con el servidor levantado en BD de test, p. ej. DATABASE_PATH=/tmp/fabrica-e2e.db):
    python3 tests/sim_webhook.py <num_ref> <amount> <transaction_id>
"""
import base64
import hashlib
import hmac
import json
import os
import sys
import time
import uuid

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dotenv import dotenv_values  # noqa: E402

ENV = dotenv_values(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))
# El secreto puede venir del entorno (servidor de pruebas) o del .env.
SECRET = os.environ.get("PEY_WEBHOOK_SECRET") or ENV.get("PEY_WEBHOOK_SECRET", "")


def main() -> None:
    num_ref, amount, txid = sys.argv[1], float(sys.argv[2]), sys.argv[3]
    payload = {
        "type": "codi.pn.payment_received",
        "transactionId": txid,
        "numRef": num_ref,
        "amount": amount,
        "concept": "Prueba local E2E",
        "datePaid": "2026-12-07T12:00:00Z",
        "metadata": {"orderId": "test-local"},
    }
    body = json.dumps(payload).encode()
    webhook_id = str(uuid.uuid4())
    ts = str(int(time.time()))
    key = base64.b64decode(SECRET[6:], validate=True)
    signed = f"{webhook_id}.{ts}.".encode() + body
    sig = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    # trust_env=False: localhost no pasa por el proxy de la VM (que no lo alcanza).
    with httpx.Client(trust_env=False, timeout=15) as client:
        resp = client.post(
            "http://localhost:8000/webhook/pey",
            content=body,
            headers={
                "webhook-id": webhook_id,
                "webhook-timestamp": ts,
                "webhook-signature": f"v1,{sig}",
                "Content-Type": "application/json",
            },
        )
    print(resp.status_code, resp.text[:300])


if __name__ == "__main__":
    main()
