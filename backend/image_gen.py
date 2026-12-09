"""Generación del póster — Fábrica de Encargos (Hackatón México 2026).

Regla del spec v4.1: el modelo genera SOLO el arte; el texto comercial
(oferta, precio, fecha, contacto) se compone como capa aparte con PIL,
nunca dentro de la imagen generada. Un precio o un teléfono mal escrito
por el modelo arruina el encargo aunque el cobro funcione.

Modelo: GPT-Image-2.6 Sunburst (`gpt-image-2.6-sunburst`), endpoint
POST https://api.openai.com/v1/images/generations, auth Bearer OPENAI_API_KEY.
Precios verificados 7 dic 2026 (developers.openai.com):
$5/1M tokens de texto de entrada, $30/1M tokens de imagen de salida.

La llave NUNCA se escribe en archivos ni en el chat: llega por
OPENAI_API_KEY del entorno (Railway) o del .env local.
"""

import base64
import io
import os
import time

import httpx
from PIL import Image, ImageDraw, ImageFont

OPENAI_API_URL = "https://api.openai.com/v1/images/generations"
IMAGE_MODEL = os.environ.get("IMAGE_MODEL", "gpt-image-2.6-sunburst")
TEXT_COST_PER_M_TOKENS = 5.0    # USD por millón de tokens de texto (entrada)
IMAGE_OUT_COST_PER_M_TOKENS = 30.0  # USD por millón de tokens de imagen (salida)

# Tres estilos de la demo (definidos para el build; Milton Eloir puede renombrarlos).
STYLES = {
    "moderno": {
        "label": "Moderno",
        "art": "clean modern flat illustration, bold geometric shapes, teal and warm cream palette, minimal, high contrast",
        "accent": (15, 118, 110),      # teal
        "ink": (27, 35, 38),
    },
    "clasico": {
        "label": "Clásico",
        "art": "classic elegant editorial illustration, refined composition, deep navy and muted gold accents, timeless, understated",
        "accent": (30, 58, 95),        # navy
        "ink": (27, 35, 38),
    },
    "festivo": {
        "label": "Festivo",
        "art": "festive vibrant illustration, warm colors, celebration energy, joyful, bold, dynamic",
        "accent": (194, 65, 12),       # warm orange-red
        "ink": (27, 35, 38),
    },
}

POSTER_W, POSTER_H = 1080, 1350
ART_H = 880  # banda superior de arte; el resto es la capa comercial

_FONT_DIR = "/usr/share/fonts/truetype/dejavu"
_BUNDLED_FONT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")


def _font(name: str, size: int) -> ImageFont.FreeTypeFont:
    # Las fuentes van INCLUIDAS en el repo (fonts/ junto a este archivo):
    # el contenedor de Railway no trae DejaVu del sistema y load_default()
    # ignoraba el tamaño, dejando el panel comercial diminuto (visto en el
    # póster de prueba del 8 dic). Primero las del repo, luego las del sistema.
    for base in (_BUNDLED_FONT_DIR, _FONT_DIR):
        path = os.path.join(base, name)
        if os.path.exists(path):
            return ImageFont.truetype(path, size)
    return ImageFont.load_default()


class ImageGenError(Exception):
    """Error de generación. `retryable` dice si vale reintentar."""

    def __init__(self, message: str, retryable: bool = True):
        super().__init__(message)
        self.message = message
        self.retryable = retryable


def build_art_prompt(occasion: str, text: str, style: str) -> str:
    """Prompt SOLO de arte: nunca pide texto, cifras, precios ni logos."""
    direction = STYLES.get(style, STYLES["moderno"])["art"]
    return (
        f"Advertising poster artwork, {direction}, for a small business promotion. "
        f"Occasion: {occasion}. Theme: {text}. "
        "Composition with a clear subject and generous clean space, professional, high detail. "
        "IMPORTANT: the image must contain NO text, NO letters, NO numbers, NO prices, "
        "NO logos, NO watermarks, NO readable signs."
    )


def estimate_cost_usd(usage: dict | None) -> float | None:
    """Costo en USD a partir del usage que reporta la API (None si no viene)."""
    if not usage:
        return None
    in_tokens = usage.get("input_tokens") or 0
    out_tokens = usage.get("output_tokens") or 0
    return round(
        in_tokens * TEXT_COST_PER_M_TOKENS / 1_000_000
        + out_tokens * IMAGE_OUT_COST_PER_M_TOKENS / 1_000_000,
        4,
    )


def generate_art(api_key: str, prompt: str, timeout_s: int = 180) -> tuple[bytes, dict | None, float]:
    """Llama a la API de imágenes. Devuelve (png_bytes, usage, latency_s).

    Sin llave o con llave inválida: error NO reintentable (configuración).
    429 / 5xx / timeout: reintentable.
    """
    if not api_key:
        raise ImageGenError(
            "Generación no configurada: falta OPENAI_API_KEY en el entorno.",
            retryable=False,
        )
    started = time.monotonic()
    try:
        resp = httpx.post(
            OPENAI_API_URL,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": IMAGE_MODEL,
                "prompt": prompt,
                "size": "1024x1536",
                "quality": "medium",
                "n": 1,
                "output_format": "png",
            },
            timeout=timeout_s,
        )
    except httpx.TimeoutException as exc:
        raise ImageGenError(f"Tiempo de espera agotado con OpenAI ({exc}).") from exc
    except httpx.HTTPError as exc:
        raise ImageGenError(f"Error de red contra OpenAI: {exc}.") from exc
    latency = time.monotonic() - started
    if resp.status_code == 401:
        raise ImageGenError(
            "OpenAI rechazó la llave (401): revísala en platform.openai.com.",
            retryable=False,
        )
    if resp.status_code == 429:
        raise ImageGenError("OpenAI devolvió 429 (límite de tasa); reintentando.")
    if resp.status_code >= 400:
        raise ImageGenError(
            f"OpenAI devolvió {resp.status_code}: {resp.text[:300]}",
            retryable=resp.status_code >= 500,
        )
    try:
        data = resp.json()["data"][0]
        png_bytes = base64.b64decode(data["b64_json"])
    except (KeyError, ValueError, TypeError) as exc:
        raise ImageGenError("Respuesta de OpenAI sin imagen (b64_json ausente).") from exc
    return png_bytes, resp.json().get("usage"), latency


def _wrap(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, max_w: int) -> list[str]:
    """Envuelve el texto por palabras según el ancho real de la fuente."""
    lines, current = [], ""
    for word in text.split():
        trial = f"{current} {word}".strip()
        if draw.textlength(trial, font=font) <= max_w:
            current = trial
        else:
            if current:
                lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines or [""]


def compose_poster(
    art_png: bytes,
    offer: str,
    price_mxn: float,
    date_text: str,
    contact: str,
    style: str = "moderno",
) -> bytes:
    """Compone el póster final 1080x1350: arte arriba, capa comercial abajo.

    Todo el texto comercial va aquí, con fuentes del sistema — nunca dentro
    de la imagen generada.
    """
    palette = STYLES.get(style, STYLES["moderno"])
    accent, ink = palette["accent"], palette["ink"]
    poster = Image.new("RGB", (POSTER_W, POSTER_H), (251, 247, 239))
    draw = ImageDraw.Draw(poster)

    art = Image.open(io.BytesIO(art_png)).convert("RGB")
    # Recorte centrado del arte al marco 1080x880.
    target_ratio = POSTER_W / ART_H
    w, h = art.size
    if w / h > target_ratio:  # sobra ancho
        new_w = int(h * target_ratio)
        left = (w - new_w) // 2
        art = art.crop((left, 0, left + new_w, h))
    else:  # sobra alto
        new_h = int(w / target_ratio)
        top = (h - new_h) // 2
        art = art.crop((0, top, w, top + new_h))
    poster.paste(art.resize((POSTER_W, ART_H)), (0, 0))
    draw.rectangle([0, ART_H - 6, POSTER_W, ART_H], fill=accent)

    x, y = 72, ART_H + 48
    content_w = POSTER_W - 2 * x
    f_offer = _font("DejaVuSerif-Bold.ttf", 58)
    f_price = _font("DejaVuSans-Bold.ttf", 92)
    f_line = _font("DejaVuSans.ttf", 38)
    f_foot = _font("DejaVuSans.ttf", 28)

    for line in _wrap(draw, offer, f_offer, content_w)[:3]:
        draw.text((x, y), line, font=f_offer, fill=ink)
        y += 70
    y += 18
    # Precios de prueba menores a $1 se muestran con centavos (antes salían $0).
    if price_mxn >= 1:
        price_text = f"${price_mxn:,.0f} MXN"
    else:
        price_text = f"${price_mxn:,.2f} MXN"
    draw.text((x, y), price_text, font=f_price, fill=accent)
    y += 118
    for label, value in (("Fecha:", date_text), ("Contacto:", contact)):
        lines = _wrap(draw, f"{label} {value}", f_line, content_w)
        for line in lines[:2]:
            draw.text((x, y), line, font=f_line, fill=ink)
            y += 48
        y += 8
    draw.text(
        (x, POSTER_H - 64),
        "Fábrica de Encargos · Pago por CoDi",
        font=f_foot,
        fill=(120, 120, 115),
    )
    out = io.BytesIO()
    poster.save(out, format="PNG")
    return out.getvalue()


def generate_poster(
    api_key: str,
    occasion: str,
    text: str,
    style: str,
    offer: str,
    price_mxn: float,
    date_text: str,
    contact: str,
) -> tuple[bytes, bytes, dict | None, float | None, float]:
    """Arte + composición. Devuelve (art_png, poster_png, usage, cost_usd, latency_s)."""
    prompt = build_art_prompt(occasion, text, style)
    art_png, usage, latency = generate_art(api_key, prompt)
    poster_png = compose_poster(art_png, offer, price_mxn, date_text, contact, style)
    return art_png, poster_png, usage, estimate_cost_usd(usage), latency
