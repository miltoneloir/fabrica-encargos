# Fábrica de Encargos

Pedidos de promoción para pequeños negocios: el cliente captura ocasión, texto,
estilo, oferta, precio, fecha y contacto; paga por QR CoDi (Pey) y, al confirmarse
el pago por webhook, se genera un póster PNG 1080×1350 — el arte lo genera
GPT-Image-2.6 Sunburst y el texto comercial se compone aparte. Sin pago no hay
generación: el pago es el interruptor.

- **Demo pública:** https://fabrica-encargos-production.up.railway.app/
- **Precio:** $30 MXN por póster (costo medido de generación: $0.0344 USD).
- **Tope de la demo:** 10 pósteres al día.

## Estado

Flujo completo verificado de punta a punta con un pago real de $0.01 el 8 de
diciembre de 2026: QR CoDi pagado desde la app de Santander → webhook
`codi.qr.payment_received` → póster generado en 18.5 s, en un intento.

Entrada al Hackatón México 2026 (Pey + AI Builders). Entrega: 12 de diciembre
de 2026.

## Estructura

- `backend/` — API FastAPI: pedidos, QR CoDi, receptor de webhook con firma
  Standard Webhooks, generación del póster y descarga. Desplegado en Railway.
- `frontend/` — Demo web (mismo origen que el backend): encargo → revisión →
  QR CoDi con cuenta regresiva de 600 s → seguimiento del pago → descarga.

## Arranque local

```bash
cd backend
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # pega PEY_API_KEY, PEY_WEBHOOK_SECRET y OPENAI_API_KEY
uvicorn main:app --reload --port 8000
```

La demo queda en http://localhost:8000 (el backend sirve el frontend).

Variables en `backend/.env.example`. Nunca subas un `.env` real al repo:
las llaves viven en 1Password y, en producción, en las variables de Railway.

## Licencia

MIT — ver `LICENSE`.
