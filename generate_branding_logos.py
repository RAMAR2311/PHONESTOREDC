"""Genera las variantes Light, Dark y Print del logo oficial PHONE STORE DC a partir de static/img/LOGO (2).png."""
import os
from PIL import Image


def extract_transparent_light_dark(src_path, out_light, out_dark, out_print):
    im = Image.open(src_path).convert('RGBA')
    w, h = im.size
    pixels = im.load()

    light_img = Image.new('RGBA', (w, h), (0, 0, 0, 0))
    dark_img = Image.new('RGBA', (w, h), (0, 0, 0, 0))
    print_img = Image.new('RGBA', (w, h), (0, 0, 0, 0))

    lp = light_img.load()
    dp = dark_img.load()
    pp = print_img.load()

    # Umbral de blanco para fondo (254, 254, 254) -> alpha suave en bordes
    for y in range(h):
        for x in range(w):
            r, g, b, _ = pixels[x, y]
            # Luminancia percibida y cromaticidad azul
            lum = 0.299 * r + 0.587 * g + 0.114 * b
            blue_dom = b - max(r, g)

            if lum >= 248 and abs(r - b) < 12:
                continue

            # Calcular alpha continuo para anti-aliasing limpio desde fondo blanco (~254)
            if lum > 200 and blue_dom < 20:
                alpha = int(max(0, min(255, (250 - lum) * (255.0 / 50.0))))
            elif blue_dom >= 20 and r > 180 and g > 180:
                # Bordes anti-aliased azules sobre blanco
                alpha = int(max(0, min(255, (254 - min(r, g)) * (255.0 / 74.0))))
            else:
                alpha = 255

            if alpha <= 4:
                continue

            # Descontaminar borde blanco para evitar halo en fondo oscuro
            if alpha < 255:
                inv = 255.0 / alpha
                r_clean = int(max(0, min(255, (r - 254 * (1 - alpha / 255.0)) * inv)))
                g_clean = int(max(0, min(255, (g - 254 * (1 - alpha / 255.0)) * inv)))
                b_clean = int(max(0, min(255, (b - 254 * (1 - alpha / 255.0)) * inv)))
            else:
                r_clean, g_clean, b_clean = r, g, b

            # Light Mode: conservar colores originales del logo (#0F172A, #2563EB, #475569)
            lp[x, y] = (r_clean, g_clean, b_clean, alpha)

            # Dark Mode: azul eléctrico permanece vibrante (#38BDF8 / #60A5FA); texto oscuro pasa a blanco/plata (#F8FAFC / #CBD5E1)
            is_blue_accent = (b_clean - r_clean) >= 35
            if is_blue_accent:
                dr = min(255, int(r_clean * 1.15 + 22))
                dg = min(255, int(g_clean * 1.35 + 32))
                db_val = min(255, int(b_clean * 1.05 + 15))
                dp[x, y] = (dr, dg, db_val, alpha)
            else:
                # La zona inferior (y > 86% de la altura) corresponde al subtítulo "TECNOLOGÍA, CELULARES Y ACCESORIOS"
                if y > int(h * 0.855):
                    dp[x, y] = (203, 213, 225, alpha)  # #CBD5E1 uniforme en subtítulo y sus bordes
                else:
                    dp[x, y] = (248, 250, 252, alpha)  # #F8FAFC uniforme sin halo en título e ícono

            # Print Mode: monocromo alto contraste (#000000) para impresoras térmicas
            pp[x, y] = (0, 0, 0, alpha)

    # Recortar exactamente el contenido con margen limpio y escalar a resolución web nítida
    bbox = light_img.getbbox()
    if bbox:
        pad = 24
        crop_box = (
            max(0, bbox[0] - pad),
            max(0, bbox[1] - pad),
            min(w, bbox[2] + pad),
            min(h, bbox[3] + pad),
        )
        light_img = light_img.crop(crop_box)
        dark_img = dark_img.crop(crop_box)
        print_img = print_img.crop(crop_box)

    target_width = 960
    cw, ch = light_img.size
    target_height = int(ch * (target_width / cw))

    for img_obj, out_path in [
        (light_img, out_light),
        (dark_img, out_dark),
        (print_img, out_print),
    ]:
        resized = img_obj.resize((target_width, target_height), Image.Resampling.LANCZOS)
        resized.save(out_path, 'PNG', optimize=True)
        print(f'Generado: {out_path} ({resized.size[0]}x{resized.size[1]})')


if __name__ == '__main__':
    os.makedirs('static/img', exist_ok=True)
    extract_transparent_light_dark(
        src_path='static/img/LOGO (2).png',
        out_light='static/img/phonestoredc_logo_light.png',
        out_dark='static/img/phonestoredc_logo_dark.png',
        out_print='static/img/phonestoredc_logo_print.png',
    )
