# Fuentes del compositor

`image_gen.py` busca las fuentes en este orden: este directorio (`fonts/`),
luego las DejaVu del sistema (`/usr/share/fonts/truetype/dejavu`).

Sin ninguna de las dos, Pillow cae a `load_default()`, que ignora el tamaño
y deja el panel comercial del póster diminuto (pasó en Railway el 8 dic 2026,
porque su contenedor no trae DejaVu del sistema).

Los `.ttf` no se suben al repo como binarios. Para poblar este directorio
desde un clon limpio:

```bash
bash backend/fonts/download-fonts.sh
```

Baja DejaVu 2.37 del release oficial y deja aquí `DejaVuSans.ttf`,
`DejaVuSans-Bold.ttf` y `DejaVuSerif-Bold.ttf` (licencia Bitstream Vera,
libre). En el despliegue de Railway las fuentes ya van incluidas con
`railway up`.
