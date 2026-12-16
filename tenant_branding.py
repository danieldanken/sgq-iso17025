"""Tenant-scoped brand assets and accessible palettes (SGQIA v0.9.8.11)."""
from __future__ import annotations

from collections import Counter
from colorsys import rgb_to_hls, hls_to_rgb
from io import BytesIO
from pathlib import Path
from uuid import uuid4
import re

from PIL import Image, ImageOps, UnidentifiedImageError

from .storage import ROOT

HEX = re.compile(r'^#[0-9a-fA-F]{6}$')
DEFAULT_PRIMARY = '#1f6b4f'
DEFAULT_SOFT = '#eef6f1'
MAX_UPLOAD = 5 * 1024 * 1024
MAX_PIXELS = 14_000_000


def rgb(hexcolor: str):
    return tuple(int(hexcolor[i:i+2], 16) for i in (1, 3, 5))


def fmt(values):
    return '#' + ''.join(f'{max(0, min(255, round(c))):02X}' for c in values)


def mix(first: str, second: str, amount: float) -> str:
    a, b = rgb(first), rgb(second)
    return fmt(tuple(a[i] * (1-amount) + b[i]*amount for i in range(3)))


def luminance(hexcolor: str) -> float:
    colors = [v/255 for v in rgb(hexcolor)]
    linear = [c/12.92 if c <= .04045 else ((c+.055)/1.055)**2.4 for c in colors]
    return .2126*linear[0] + .7152*linear[1] + .0722*linear[2]


def contrast(a: str, b: str) -> float:
    x, y = luminance(a), luminance(b)
    return (max(x,y)+.05)/(min(x,y)+.05)


def readable_primary(hexcolor: str) -> str:
    """Darker variant of a logo color for primary buttons with white text."""
    if not HEX.fullmatch(hexcolor):
        raise ValueError('Cor invalida: use #RRGGBB')
    color = hexcolor.upper()
    for _ in range(24):
        if contrast(color, '#FFFFFF') >= 4.5:
            break
        color = mix(color, '#000000', .07)
    return color


def tenant_theme(primary: str, secondary: str = DEFAULT_SOFT) -> dict:
    """Accessible navigation tones derived from the organization color."""
    primary = readable_primary(primary) if primary and HEX.fullmatch(primary) else DEFAULT_PRIMARY
    secondary = secondary.upper() if secondary and HEX.fullmatch(secondary) and contrast(secondary, '#152033') >= 4.5 else DEFAULT_SOFT
    common = {'primary':primary, 'soft':secondary}
    if primary.lower() == DEFAULT_PRIMARY:
        return {**common, 'nav':'#0b241f', 'nav_bottom':'#071b17', 'nav_label':'#8eaea4'}
    h, l, s = rgb_to_hls(*(c/255 for c in rgb(primary)))
    top = fmt(tuple(c*255 for c in hls_to_rgb(h, .145, min(.55, max(.38, s)))))
    bottom = fmt(tuple(c*255 for c in hls_to_rgb(h, .088, min(.55, max(.35, s)))))
    label = mix(primary, '#FFFFFF', .63)
    return {**common, 'nav':top, 'nav_bottom':bottom, 'nav_label':label}


def brand_file(org_id: int, path: str | None) -> Path | None:
    if not path:
        return None
    candidate = Path(path).resolve()
    root = (ROOT / str(org_id) / 'branding').resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    if candidate.suffix.lower() not in ('.png', '.jpg', '.jpeg', '.webp'):
        return None
    if not candidate.is_file():
        return None
    return candidate


def decode_uploaded_logo(upload) -> tuple[bytes, Image.Image]:
    stream = upload.file
    raw = stream.read(MAX_UPLOAD + 1)
    if len(raw) > MAX_UPLOAD:
        raise ValueError('A imagem excede o limite de 5 MB')
    if len(raw) < 64:
        raise ValueError('Arquivo de imagem vazio ou invalido')
    try:
        with Image.open(BytesIO(raw)) as test:
            if test.format not in ('PNG','JPEG','WEBP'):
                raise ValueError('Formato de imagem nao permitido')
            if test.width * test.height > MAX_PIXELS or min(test.size) < 12:
                raise ValueError('Dimensoes de imagem invalidas ou excessivas')
            image = ImageOps.exif_transpose(test).convert('RGBA')
            image.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError('O arquivo nao e uma imagem PNG, JPG ou WebP valida') from exc
    output = BytesIO()
    image.save(output, format='PNG', optimize=True)
    return output.getvalue(), image


def save_brand_logo(upload, org_id: int) -> str:
    payload, _ = decode_uploaded_logo(upload)
    directory = ROOT / str(org_id) / 'branding'
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f'logo_{uuid4().hex}.png'
    with path.open('xb') as dest:
        dest.write(payload)
    return str(path.resolve())


def analyze_colors(image: Image.Image) -> tuple[str,str,str]:
    """Most frequent saturated colors, excluding transparent/white backdrop."""
    small = image.copy()
    small.thumbnail((240, 120), Image.Resampling.LANCZOS)
    counts = Counter()
    for r,g,b,a in small.getdata():
        if a < 190:
            continue
        if max(r,g,b) > 245 and min(r,g,b) > 230:
            continue
        if max(r,g,b)-min(r,g,b) < 24:
            continue
        h,l,s = rgb_to_hls(r/255,g/255,b/255)
        if s < .24 or l > .83 or l < .11:
            continue
        key = (round(r/12)*12,round(g/12)*12,round(b/12)*12)
        counts[fmt(key)] += 1
    if not counts:
        return '#1477A8', '#15253E', '#67C8AD'
    ordered = [v for v,_ in counts.most_common(30)]
    # Blue/saturated dominant; dark text might be present in the wordmark.
    primary = ordered[0]
    dark = min(ordered, key=luminance)
    bright = [x for x in ordered if rgb_to_hls(*(c/255 for c in rgb(x)))[1] >= .45]
    accent = next((x for x in bright if max(abs(xv-yv) for xv,yv in zip(rgb(x),rgb(primary))) > 65), '#67C8AD')
    return primary, dark, accent


def palette_suggestions(org_id: int, path: str | None):
    safe = brand_file(org_id,path)
    if not safe:
        return []
    try:
        with Image.open(safe) as logo:
            primary, dark, accent = analyze_colors(logo.convert('RGBA'))
    except (OSError, ValueError, Image.DecompressionBombError):
        return []
    p = readable_primary(primary)
    d = readable_primary(dark)
    a = readable_primary(accent)
    return [
        {'name':'Institucional', 'primary':p,'secondary':mix(primary,'#FFFFFF',.89), 'detail':accent},
        {'name':'Sofisticada', 'primary':d,'secondary':mix(dark,'#FFFFFF',.92), 'detail':primary},
        {'name':'Com destaque', 'primary':p,'secondary':mix(accent,'#FFFFFF',.85), 'detail':accent},
    ]


def validate_palette(primary: str, secondary: str) -> tuple[str,str]:
    if not HEX.fullmatch(primary or '') or not HEX.fullmatch(secondary or ''):
        raise ValueError('As cores devem ter formato #RRGGBB')
    primary,secondary = primary.upper(),secondary.upper()
    if contrast(primary,'#FFFFFF') < 4.5:
        raise ValueError('Cor principal com contraste insuficiente para texto branco; escolha um tom mais escuro')
    if contrast(secondary,'#152033') < 4.5:
        raise ValueError('Cor de apoio deve permitir leitura do texto escuro')
    return primary,secondary
