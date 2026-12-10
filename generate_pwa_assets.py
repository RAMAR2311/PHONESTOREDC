"""Genera los iconos PWA (any y maskable), Apple Touch Icon y favicons (16x16, 32x32, 48x48, .ico) para PHONE STORE DC."""
import os
import subprocess
from PIL import Image

EDGE_EXE = r'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe'

# Icono PWA cuadrado redondeado (512x512) con ADN visual exacto de PHONE STORE DC
PWA_ANY_HTML = """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
  * { margin: 0; padding: 0; box-sizing: border-box; }
  html, body {
    width: 512px; height: 512px;
    background: transparent;
    display: flex; align-items: center; justify-content: center;
    overflow: hidden;
  }
</style>
</head>
<body>
  <svg width="512" height="512" viewBox="0 0 512 512" fill="none" xmlns="http://www.w3.org/2000/svg">
    <defs>
      <linearGradient id="bgDark" x1="0%" y1="0%" x2="100%" y2="100%">
        <stop offset="0%" stop-color="#0F172A" />
        <stop offset="65%" stop-color="#0B0F19" />
        <stop offset="100%" stop-color="#1E3A8A" />
      </linearGradient>
      <linearGradient id="ringGrad" x1="0%" y1="0%" x2="100%" y2="100%">
        <stop offset="0%" stop-color="#38BDF8" stop-opacity="0.75" />
        <stop offset="50%" stop-color="#2563EB" stop-opacity="0.55" />
        <stop offset="100%" stop-color="#E2E8F0" stop-opacity="0.35" />
      </linearGradient>
      <linearGradient id="blueAccent" x1="0%" y1="0%" x2="100%" y2="0%">
        <stop offset="0%" stop-color="#2563EB" />
        <stop offset="100%" stop-color="#38BDF8" />
      </linearGradient>
    </defs>

    <!-- Squircle base de alto contraste (nítido en fondos claros y oscuros) -->
    <rect x="16" y="16" width="480" height="480" rx="108" fill="url(#bgDark)" stroke="url(#ringGrad)" stroke-width="5" />
    <rect x="24" y="24" width="464" height="464" rx="100" fill="none" stroke="#FFFFFF" stroke-opacity="0.08" stroke-width="1.5" />

    <!-- Marco Smartphone minimalista inspirado en LOGO (2).png -->
    <g transform="translate(14, 12) scale(0.94)">
      <path d="M222 108 H134 C118 108 106 120 106 136 V346 C106 362 118 374 134 374 H218 C234 374 246 362 246 346 V324"
            stroke="#F8FAFC" stroke-width="14" stroke-linecap="round" stroke-linejoin="round" fill="none"/>
      <path d="M246 148 V136 C246 120 234 108 222 108"
            stroke="#F8FAFC" stroke-width="14" stroke-linecap="round" stroke-linejoin="round" fill="none"/>
      <!-- Notch / cámara superior -->
      <rect x="154" y="114" width="42" height="10" rx="5" fill="#F8FAFC" />

      <!-- Tipografía condensed PHONE / STORE / DC centrada dentro del marco -->
      <text x="164" y="226"
            font-family="Arial Narrow, Impact, 'Segoe UI', sans-serif"
            font-size="76" font-weight="900" letter-spacing="0.5" fill="#FFFFFF">PHONE</text>
      <text x="208" y="294"
            font-family="Arial Narrow, 'Segoe UI', sans-serif"
            font-size="62" font-weight="700" letter-spacing="1.5" fill="#E2E8F0">STORE</text>

      <!-- Doble barra azul eléctrica + DC -->
      <rect x="252" y="318" width="66" height="8" rx="4" fill="url(#blueAccent)" />
      <rect x="276" y="338" width="42" height="8" rx="4" fill="url(#blueAccent)" />
      <text x="330" y="354"
            font-family="Arial Narrow, 'Segoe UI', sans-serif"
            font-size="48" font-weight="800" fill="#38BDF8">DC</text>
    </g>

    <!-- Descriptor inferior -->
    <text x="256" y="426" text-anchor="middle"
          font-family="'Segoe UI', Arial, sans-serif"
          font-size="14.5" font-weight="700" letter-spacing="2.4" fill="#94A3B8">TECNOLOGÍA, CELULARES Y ACCESORIOS</text>
  </svg>
</body>
</html>
"""

# Versión Maskable (fondo completo sin esquinas recortadas, contenido dentro de zona segura 72%)
PWA_MASKABLE_HTML = """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
  * { margin: 0; padding: 0; box-sizing: border-box; }
  html, body {
    width: 512px; height: 512px;
    background: #0B0F19;
    display: flex; align-items: center; justify-content: center;
    overflow: hidden;
  }
</style>
</head>
<body>
  <svg width="512" height="512" viewBox="0 0 512 512" fill="none" xmlns="http://www.w3.org/2000/svg">
    <defs>
      <linearGradient id="bgFull" x1="0%" y1="0%" x2="100%" y2="100%">
        <stop offset="0%" stop-color="#0F172A" />
        <stop offset="65%" stop-color="#0B0F19" />
        <stop offset="100%" stop-color="#1E3A8A" />
      </linearGradient>
      <linearGradient id="blueAccentM" x1="0%" y1="0%" x2="100%" y2="0%">
        <stop offset="0%" stop-color="#2563EB" />
        <stop offset="100%" stop-color="#38BDF8" />
      </linearGradient>
    </defs>
    <rect x="0" y="0" width="512" height="512" fill="url(#bgFull)" />
    <g transform="translate(86, 86) scale(0.68)">
      <path d="M222 108 H134 C118 108 106 120 106 136 V346 C106 362 118 374 134 374 H218 C234 374 246 362 246 346 V324"
            stroke="#F8FAFC" stroke-width="15" stroke-linecap="round" stroke-linejoin="round" fill="none"/>
      <path d="M246 148 V136 C246 120 234 108 222 108"
            stroke="#F8FAFC" stroke-width="15" stroke-linecap="round" stroke-linejoin="round" fill="none"/>
      <rect x="154" y="114" width="42" height="10" rx="5" fill="#F8FAFC" />
      <text x="164" y="226"
            font-family="Arial Narrow, Impact, 'Segoe UI', sans-serif"
            font-size="76" font-weight="900" letter-spacing="0.5" fill="#FFFFFF">PHONE</text>
      <text x="208" y="294"
            font-family="Arial Narrow, 'Segoe UI', sans-serif"
            font-size="62" font-weight="700" letter-spacing="1.5" fill="#E2E8F0">STORE</text>
      <rect x="252" y="318" width="66" height="8" rx="4" fill="url(#blueAccentM)" />
      <rect x="276" y="338" width="42" height="8" rx="4" fill="url(#blueAccentM)" />
      <text x="330" y="354"
            font-family="Arial Narrow, 'Segoe UI', sans-serif"
            font-size="48" font-weight="800" fill="#38BDF8">DC</text>
    </g>
  </svg>
</body>
</html>
"""

# Favicon ultra nítido (64x64) pensado para leerse perfecto en 16x16, 32x32 y 48x48 tanto en pestañas claras como oscuras
FAVICON_HTML = """<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
  * { margin: 0; padding: 0; box-sizing: border-box; }
  html, body {
    width: 64px; height: 64px;
    background: transparent;
    display: flex; align-items: center; justify-content: center;
    overflow: hidden;
  }
</style>
</head>
<body>
  <svg width="64" height="64" viewBox="0 0 64 64" fill="none" xmlns="http://www.w3.org/2000/svg">
    <defs>
      <linearGradient id="favBg" x1="0%" y1="0%" x2="100%" y2="100%">
        <stop offset="0%" stop-color="#0F172A" />
        <stop offset="100%" stop-color="#1E3A8A" />
      </linearGradient>
    </defs>
    <!-- Borde sutil azul/plata para que destaque sobre pestañas blancas Y negras -->
    <rect x="2" y="2" width="60" height="60" rx="15" fill="url(#favBg)" stroke="#38BDF8" stroke-width="2" stroke-opacity="0.85" />
    <!-- Silueta de teléfono + monograma DC + barra azul -->
    <rect x="11" y="12" width="22" height="40" rx="5" stroke="#FFFFFF" stroke-width="3.5" fill="none" />
    <line x1="19" y1="16" x2="25" y2="16" stroke="#38BDF8" stroke-width="2.5" stroke-linecap="round" />
    <text x="27" y="42" font-family="Arial Narrow, Impact, sans-serif" font-size="24" font-weight="900" fill="#FFFFFF">DC</text>
    <rect x="28" y="46" width="24" height="4" rx="2" fill="#38BDF8" />
  </svg>
</body>
</html>
"""


def render_html_to_png(html_str, out_path, width, height):
    temp_html = os.path.abspath('_tmp_asset_render.html')
    with open(temp_html, 'w', encoding='utf-8') as f:
        f.write(html_str)
    try:
        cmd = [
            EDGE_EXE,
            '--headless',
            '--disable-gpu',
            f'--window-size={width},{height}',
            '--hide-scrollbars',
            '--default-background-color=00000000',
            f'--screenshot={os.path.abspath(out_path)}',
            'file:///' + temp_html.replace('\\', '/'),
        ]
        subprocess.run(cmd, check=True)
    finally:
        if os.path.exists(temp_html):
            os.remove(temp_html)


if __name__ == '__main__':
    os.makedirs('static/img/icons', exist_ok=True)

    out_512 = 'static/img/icons/icon-512x512.png'
    out_512_mask = 'static/img/icons/icon-512x512-maskable.png'
    out_fav64 = '_tmp_fav64.png'

    render_html_to_png(PWA_ANY_HTML, out_512, 512, 512)
    render_html_to_png(PWA_MASKABLE_HTML, out_512_mask, 512, 512)
    render_html_to_png(FAVICON_HTML, out_fav64, 64, 64)

    im512 = Image.open(out_512)
    im512.resize((192, 192), Image.Resampling.LANCZOS).save('static/img/icons/icon-192x192.png', 'PNG', optimize=True)
    im512.resize((180, 180), Image.Resampling.LANCZOS).save('static/img/icons/apple-touch-icon.png', 'PNG', optimize=True)

    im512_mask = Image.open(out_512_mask)
    im512_mask.resize((192, 192), Image.Resampling.LANCZOS).save('static/img/icons/icon-192x192-maskable.png', 'PNG', optimize=True)

    im_fav = Image.open(out_fav64)
    fav16 = im_fav.resize((16, 16), Image.Resampling.LANCZOS)
    fav32 = im_fav.resize((32, 32), Image.Resampling.LANCZOS)
    fav48 = im_fav.resize((48, 48), Image.Resampling.LANCZOS)

    fav16.save('static/favicon-16x16.png', 'PNG', optimize=True)
    fav32.save('static/favicon-32x32.png', 'PNG', optimize=True)
    fav48.save('static/favicon-48x48.png', 'PNG', optimize=True)
    fav48.save('static/favicon.ico', format='ICO', sizes=[(16, 16), (32, 32), (48, 48)])

    if os.path.exists(out_fav64):
        os.remove(out_fav64)

    print('PWA icons & favicons for PHONE STORE DC generated successfully.')
