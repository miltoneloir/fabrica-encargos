/* Fábrica de Encargos — demo pública. Flujo: encargo → revisión → QR CoDi →
   pago (webhook) → generando → listo (PNG) · con estados de incidencia. */
const API = (window.FABRICA_API_URL || "").replace(/\/$/, "");
// Tarifa del servicio que muestra el botón. La autoridad es el servidor
// (SERVICE_FEE_MXN en main.py, $30); si difieren, manda el servidor y el
// QR se genera por la tarifa del servidor, no por este valor.
const SERVICE_FEE = 30;
const $ = (id) => document.getElementById(id);
let orderId = null, pollTimer = null, qrTimer = null, qrLeft = 0;

function setStep(n) {
  document.querySelectorAll(".steps li").forEach((li) => {
    const s = +li.dataset.step;
    li.classList.toggle("active", s === n);
    li.classList.toggle("done", s < n);
  });
  ["paso-1", "paso-2", "paso-3", "paso-4"].forEach((id, i) => {
    $(id).classList.toggle("hidden", i + 1 !== n);
  });
}

function api(path, opts) {
  return fetch(API + path, opts).then(async (r) => {
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.detail || `Error ${r.status}`);
    return data;
  });
}

function encargo() {
  return {
    occasion: $("f-ocasion").value,
    text: $("f-texto").value.trim(),
    style: document.querySelector('input[name="estilo"]:checked').value,
    offer: $("f-oferta").value.trim(),
    price: Math.max(1, parseInt($("f-precio").value, 10) || 30),
    date: $("f-fecha").value.trim(),
    contact: $("f-contacto").value.trim(),
  };
}

$("form-encargo").addEventListener("submit", (e) => {
  e.preventDefault();
  const d = encargo();
  $("resumen").innerHTML =
    `<p><b>Ocasión:</b> ${d.occasion} · <b>Estilo:</b> ${d.style}</p>` +
    `<p><b>Oferta:</b> ${d.offer}</p>` +
    `<p><b>Fecha:</b> ${d.date}</p>` +
    `<p><b>Contacto:</b> ${d.contact}</p>` +
    `<p class="precio">Precio de tu promoción (va en el póster): $${d.price} MXN</p>` +
    `<p><b>Servicio Fábrica de Encargos (lo que pagas hoy):</b> $${SERVICE_FEE} MXN</p>` +
    `<p><b>Tema del arte:</b> ${d.text}</p>`;
  $("btn-pagar").textContent = `Generar QR y pagar · $${SERVICE_FEE} MXN`;
  setStep(2);
});

$("btn-volver").addEventListener("click", () => setStep(1));

$("btn-pagar").addEventListener("click", async () => {
  const d = encargo();
  $("error-pedido").classList.add("hidden");
  $("btn-pagar").disabled = true;
  try {
    const order = await api("/orders", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        // Sin amount a propósito: el servidor fija la tarifa ($30). El precio
        // de la promoción viaja en metadata.price y solo va impreso en el póster.
        concept: `Fábrica de Encargos — ${d.offer}`.slice(0, 40),
        metadata: d,
      }),
    });
    orderId = order.id;
    await pedirQR();
    setStep(3);
    poll();
  } catch (err) {
    $("error-pedido").textContent = err.message;
    $("error-pedido").classList.remove("hidden");
  } finally {
    $("btn-pagar").disabled = false;
  }
});

async function pedirQR() {
  const qr = await api(`/orders/${orderId}/qr`, { method: "POST" });
  $("qr-img").src = "data:image/png;base64," + qr.qr_image;
  $("qr-numref").textContent = qr.num_ref;
  $("btn-nuevo-qr").classList.add("hidden");
  $("incidencia").classList.add("hidden");
  qrLeft = qr.expires_in || 600;
  clearInterval(qrTimer);
  tickQR();
  qrTimer = setInterval(tickQR, 1000);
}

function tickQR() {
  qrLeft -= 1;
  if (qrLeft <= 0) {
    clearInterval(qrTimer);
    $("qr-countdown").textContent = "00:00";
    $("estado-pago").textContent = "El QR venció antes del pago. Genera uno nuevo para el mismo pedido.";
    $("btn-nuevo-qr").classList.remove("hidden");
    return;
  }
  const m = String(Math.floor(qrLeft / 60)).padStart(2, "0");
  const s = String(qrLeft % 60).padStart(2, "0");
  $("qr-countdown").textContent = `${m}:${s}`;
}

$("btn-nuevo-qr").addEventListener("click", async () => {
  try { await pedirQR(); $("estado-pago").textContent = "Esperando tu pago…"; }
  catch (err) { $("estado-pago").textContent = err.message; }
});

function poll() {
  clearInterval(pollTimer);
  pollTimer = setInterval(refresh, 4000);
  refresh();
}

async function refresh() {
  if (!orderId) return;
  let o;
  try { o = await api(`/orders/${orderId}`); }
  catch { return; } // sin conexión: se reintenta en el siguiente ciclo
  const inc = o.incidencias && o.incidencias[o.incidencias.length - 1];
  if (inc && (inc.kind === "monto_distinto" || inc.kind === "pago_adicional")) {
    const box = $("incidencia");
    box.textContent = inc.kind === "monto_distinto"
      ? `Incidencia: llegó un pago de monto distinto al solicitado (${inc.detail}). No se generó el póster; el caso queda en revisión.`
      : `Incidencia: llegó un segundo pago a este pedido (${inc.detail}). No se generó un segundo póster.`;
    box.classList.remove("hidden");
  }
  if (o.status === "pagado" || o.status === "generando") {
    clearInterval(qrTimer);
    setStep(4);
    $("estado-gen").textContent = "Pago confirmado — generando tu póster… (hasta ~2 min)";
    $("poster-box").classList.add("hidden");
    $("error-gen").classList.add("hidden");
  } else if (o.status === "listo" && o.poster) {
    clearInterval(pollTimer);
    clearInterval(qrTimer);
    setStep(4);
    $("estado-gen").textContent = "¡Listo! Aquí está tu póster.";
    $("poster-img").src = API + o.poster.poster_url + "?t=" + Date.now();
    $("btn-descargar").href = API + o.poster.poster_url;
    $("poster-meta").textContent =
      `Costo de generación: ${o.poster.cost_usd != null ? "$" + o.poster.cost_usd + " USD" : "no reportado"} · ` +
      `Tiempo: ${o.poster.latency_s != null ? Math.round(o.poster.latency_s) + " s" : "—"}`;
    $("poster-box").classList.remove("hidden");
    $("error-gen").classList.add("hidden");
  } else if (o.status === "error_generacion") {
    clearInterval(pollTimer);
    setStep(4);
    $("estado-gen").textContent = "Pago recibido, generando…";
    $("error-gen-text").textContent =
      "Tu pago está reconocido, pero la generación falló" +
      (o.poster && o.poster.last_error ? `: ${o.poster.last_error}` : ".");
    $("resolution-text").textContent = o.resolution || "";
    $("error-gen").classList.remove("hidden");
    $("poster-box").classList.add("hidden");
  }
}

$("btn-reintentar").addEventListener("click", async () => {
  try {
    await api(`/orders/${orderId}/retry-generation`, { method: "POST" });
    $("error-gen").classList.add("hidden");
    $("estado-gen").textContent = "Reintentando la generación…";
    poll();
  } catch (err) {
    $("error-gen-text").textContent = err.message;
  }
});

$("btn-otro").addEventListener("click", () => {
  clearInterval(pollTimer); clearInterval(qrTimer);
  orderId = null; setStep(1);
});
