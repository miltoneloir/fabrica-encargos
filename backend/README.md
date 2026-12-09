# Fábrica de Encargos — backend

API FastAPI: crear pedido, generar el QR CoDi con la API de Pey, recibir el
webhook y ver el pago asociado al pedido por `numRef`. Al confirmarse el pago
(`on_payment_confirmed` en `main.py`), GPT-Image-2.6 Sunburst genera el arte
y el backend compone el póster PNG 1080×1350. Flujo completo verificado de
punta a punta con un pago real de $0.01 el 8 dic 2026.

Contrato usado: snapshot OpenAPI «CoDi API» 2026-10-20. **Antes de la primera llamada
real, contrasta `POST /codi/qr` y los webhooks contra https://docs.pey.mx/openapi.json**
(la API es joven y cambia; si algo difiere, manda la spec).

## Arranque local

```bash
cd build/backend
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # pega PEY_API_KEY (1Password: «Pey — Fábrica de Encargos»)
uvicorn main:app --reload --port 8000
```

## Fuentes del póster

El compositor busca DejaVu primero en `backend/fonts/`, luego en el sistema.
Si no hay ninguna, el texto sale diminuto. Los `.ttf` no van al repo como
binarios: desde un clon limpio, corre `bash backend/fonts/download-fonts.sh`
(los baja del release oficial de DejaVu 2.37). En Railway ya van incluidos
con el despliegue. Detalle en `backend/fonts/README.md`.

## Probar el flujo completo con $0.01 (cuenta de pruebas de Pey)

1. **Pedido de prueba** (importe esperado $0.01, no $30):

   ```bash
   curl -s -X POST localhost:8000/orders -H 'Content-Type: application/json' \
     -d '{"amount": 0.01, "concept": "Prueba Fábrica"}'
   ```

2. **QR del pedido**: `curl -s -X POST localhost:8000/orders/<id>/qr`
   La respuesta trae `qr_image` (PNG base64, listo para `<img src="data:image/png;base64,…">`)
   y `qr_string` (el contenido CoDi tal cual; si renderizas QR propio, codifícalo sin tocarlo).

3. **Exponer el webhook** para recibir el aviso en local (elige una):
   - Túnel: `ngrok http 8000` → registra `https://<tunel>/webhook/pey` en portal.pey.mx.
   - O despliega ya en Railway y registra la URL pública de Railway.
   Registra la URL del webhook en **portal.pey.mx → Desarrollador** y pega el secreto
   (`whsec_…`) en `PEY_WEBHOOK_SECRET`. Sin secreto, todos los webhooks se rechazan (401).

4. **Pagar $0.01** desde tu app bancaria escaneando el QR (cuenta de pruebas de Pey:
   CLABE `012180015826225713` — los pagos ahí **no se devuelven**, por eso $0.01).

5. **Verificar**: `curl -s localhost:8000/orders/<id>`
   Debe mostrar `status: "pagado"`, el pago en `payments` y sin incidencias.

## Qué ya cumple el código (spec v4.1)

- Asociación por **`numRef`** (1–7 dígitos, lo genera el backend), nunca por `codiQrId`.
- Procesa `codi.qr.payment_received` **y** `codi.pn.payment_received`.
- Dedupe por `webhook-id` y por `transactionId`: un aviso repetido no duplica nada.
- Monto distinto al esperado o segundo pago real → **incidencia**, sin marcar pagado.
- El pedido conserva **todos** los QR emitidos; un QR nuevo para el mismo pedido no borra el anterior.
- `bankAccountId` se omite hasta que tu cuenta esté ACTIVE (se fija en `.env`).

## Generación del póster (cableada 7 dic)

- `image_gen.py`: arte con GPT-Image-2.6 Sunburst (`gpt-image-2.6-sunburst`,
  `POST https://api.openai.com/v1/images/generations`, 1024x1536, `quality: medium`).
  Precios verificados 7 dic 2026: $5/1M tokens de texto de entrada, $30/1M de imagen
  de salida. El prompt pide SOLO arte (prohíbe texto, cifras, precios y logos).
- `compose_poster` (PIL): póster final 1080x1350 — arte arriba, capa comercial abajo
  (oferta, precio, fecha, contacto). El texto comercial nunca va dentro de la imagen.
- `run_generation` (hilo tras el commit del webhook): pagado → generando → listo |
  error_generacion. Reintento acotado (3 intentos) solo para errores transitorios;
  sin llave de OpenAI falla de inmediato con estado visible. El costo (USD) y la
  latencia quedan en `GET /orders/<id>` (`poster.cost_usd`, `poster.latency_s`).
- **Tope de la demo pública:** `MAX_POSTERS_PER_DAY` (default 10). Al llegar al tope,
  crear pedidos devuelve 429 y la generación se detiene. El tope cuenta pósteres
  listos/en curso del día (UTC); un fallo de generación no consume tope (no hubo costo).
- **Resolución manual (spec v4.1):** `POST /orders/<id>/retry-generation` reintenta un
  pedido en `error_generacion`; `GET /orders/<id>` trae `resolution` con el texto
  de atención y la ruta de devolución. `GET /orders/<id>/poster` descarga el PNG.
- **Página demo:** `build/frontend/` (misma carpeta que va a Cloudflare Pages;
  el backend la sirve en local para el E2E). Flujo con estados visibles y manejo
  de incidencias (monto distinto, pago adicional, QR vencido con renovación).
  `config.js` apunta al backend público en Pages.
- **Pruebas locales:** `tests/sim_webhook.py` simula un webhook firmado (PN) contra
  una BD de test. Requiere `PEY_WEBHOOK_SECRET` de prueba en el entorno del servidor.

## Llave de OpenAI — PENDIENTE de Milton Eloir

No hay llave de OpenAI en el proyecto (ni en `.env`, ni en entorno, ni conector).
Sin ella la generación falla con estado visible y el póster no se produce.
Para activarla, él pone `OPENAI_API_KEY` en Railway (variable de entorno) o en
el `.env` local; nunca en el código ni en chat. Con la llave, la prueba es UNA
llamada pequeña y se mide latencia + costo real por póster.

## Despliegue

- **Backend → Railway:** servicio desde `build/backend/` (`Procfile` incluido).
  Volumen montado y `DATABASE_PATH=/data/fabrica.db`, `POSTERS_DIR=/data/posters`.
  Variables: `PEY_API_KEY`, `PEY_WEBHOOK_SECRET`, `OPENAI_API_KEY`,
  (después) `PEY_BANK_ACCOUNT_ID`, `PEY_API_KEY_ID`.
  Webhook en el portal: `https://<tu-servicio>.up.railway.app/webhook/pey`.
  ⚠️ Sin desplegar aún: no hay CLI de Railway en la VM y el despliegue usa su cuenta.
- **Frontend → Cloudflare Pages:** proyecto estático desde `build/frontend/`,
  con `config.js` apuntando al backend de Railway.
  ⚠️ Sin desplegar aún: Cloudflare no está conectado en la VM; pide su login.
- **Pendientes solo de él:** `PEY_API_KEY_ID` y `PEY_BANK_ACCOUNT_ID` (portal),
  secreto del webhook (al registrar la URL), pago real de $0.01, URL pública
  del webhook, respuesta de legal@pey.mx, llave de OpenAI.
