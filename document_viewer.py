"""Consulta controlada via rasterização PDF e emissão de cópias numeradas.

Bibliotecas de licenças permissivas: pypdfium2, Pillow, pypdf e ReportLab.
Não fornece DRM absoluto: imagens podem ser fotografadas/capturadas.
"""
from __future__ import annotations
from collections import OrderedDict
from io import BytesIO
from threading import RLock, Lock
from time import monotonic
import re

try:
    import pypdfium2 as pdfium
    from PIL import Image, ImageDraw, ImageFont
    from pypdf import PdfReader, PdfWriter, Transformation
    from reportlab.pdfgen import canvas
except ImportError:
    pdfium = None
    Image = ImageDraw = ImageFont = None
    PdfReader = PdfWriter = Transformation = canvas = None

_MAX_PDF_BYTES = 40 * 1024 * 1024
_MAX_PDF_PAGES = 500
_MAX_RENDER_PIXELS = 18_000_000
_CACHE_BUDGET = 48 * 1024 * 1024
_CACHE_TTL = 600  # 10 minutos; permissao/versao vigente verificadas a cada acesso
_cache: OrderedDict[tuple, tuple[float, bytes]] = OrderedDict()
_guard = RLock()
_loading: dict[tuple, Lock] = {}


def get_cached_pdf(key: tuple, loader):
    """Cache LRU na memoria, isolado por revisao. Deduplica downloads simultaneos.

    Requisicoes diferentes para o mesmo arquivo esperam o mesmo carregamento;
    falha de download nao cria cache e sera propagada ao chamador.
    """
    def cached():
        hit = _cache.get(key)
        if hit and monotonic() - hit[0] < _CACHE_TTL:
            _cache.move_to_end(key)
            return hit[1]
        if hit:
            _cache.pop(key, None)
        return None

    with _guard:
        content = cached()
        if content is not None:
            return content
        flight = _loading.get(key)
        if flight is None:
            flight = Lock()
            _loading[key] = flight

    try:
        with flight:
            # Outra requisicao pode ter carregado o PDF enquanto aguardavamos.
            with _guard:
                content = cached()
                if content is not None:
                    return content
            content = loader()
            if not isinstance(content, bytes) or not content.startswith(b'%PDF-'):
                raise ValueError('Arquivo indicado como PDF não possui assinatura PDF válida.')
            if len(content) > _MAX_PDF_BYTES:
                raise ValueError('PDF acima de 40 MB: necessário tratar como documento especial.')
            with _guard:
                if len(content) <= _CACHE_BUDGET:
                    _cache[key] = (monotonic(), content)
                    _cache.move_to_end(key)
                    while sum(len(entry[1]) for entry in _cache.values()) > _CACHE_BUDGET:
                        _cache.popitem(last=False)
            return content
    finally:
        with _guard:
            if _loading.get(key) is flight and not flight.locked():
                _loading.pop(key, None)


def _open_pdf(content: bytes):
    if pdfium is None:
        raise RuntimeError('Bibliotecas de visualização PDF ausentes. Execute INICIAR_WINDOWS.bat novamente.')
    if not content.startswith(b'%PDF-'):
        raise ValueError('Arquivo não é um PDF válido.')
    try:
        pdf = pdfium.PdfDocument(content)
        if not len(pdf):
            pdf.close()
            raise ValueError('PDF não possui páginas.')
        if len(pdf) > _MAX_PDF_PAGES:
            pdf.close()
            raise ValueError('PDF acima do limite de 500 páginas para consulta online.')
        return pdf
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError('Não foi possível interpretar o PDF (pode estar protegido por senha).') from exc


def pdf_page_count(content: bytes) -> int:
    pdf = _open_pdf(content)
    try: return len(pdf)
    finally: pdf.close()


def search_pages(content: bytes, query: str) -> list[int]:
    query = query.strip()[:80]
    if len(query) < 2:
        return []
    pdf = _open_pdf(content)
    try:
        hits = []
        for idx in range(len(pdf)):
            page = pdf[idx]
            try:
                textpage = page.get_textpage()
                try:
                    if query.casefold() in textpage.get_text_range().casefold():
                        hits.append(idx + 1)
                finally: textpage.close()
            finally: page.close()
        return hits
    finally: pdf.close()


def render_page(content: bytes, page_number: int, user_label: str, stamp: str, query: str = '') -> bytes:
    pdf = _open_pdf(content)
    try:
        if page_number < 1 or page_number > len(pdf):
            raise IndexError('Página fora do documento.')
        page = pdf[page_number-1]
        try:
            width, height = page.get_size()
            scale = max(1, min(1.7, 1450 / max(width, 1)))
            if width <= 0 or height <= 0 or width * height * scale * scale > _MAX_RENDER_PIXELS:
                raise ValueError('Página com dimensões excessivas para visualização online.')
            bitmap = page.render(scale=scale)
            try:
                img = bitmap.to_pil().convert('RGB')
            finally: bitmap.close()
        finally: page.close()
    finally: pdf.close()
    # Rodapé extra NÃO cobre conteúdo do documento. Identifica usuário e consulta.
    footer_height = 32
    out = Image.new('RGB', (img.width, img.height + footer_height), (246, 248, 250))
    out.paste(img, (0, 0))
    draw = ImageDraw.Draw(out)
    label = re.sub(r'[^\w@.\- ]+', ' ', user_label or 'Usuário')[:55]
    text = f'CONSULTA ONLINE  |  {label}  |  {stamp}  |  pag. {page_number}'
    draw.text((12, img.height+9), text, fill=(70, 80, 91), font=ImageFont.load_default(size=13))
    dst = BytesIO()
    out.save(dst, format='PNG')
    return dst.getvalue()


def controlled_print_pdf(content: bytes, number: str, code: str, revision: str, recipient: str, location: str) -> bytes:
    """Cria exemplar com faixa *adicional*, sem sobrescrever PDF oficial."""
    reader = PdfReader(BytesIO(content), strict=False)
    if reader.is_encrypted:
        raise ValueError('O PDF está criptografado.')
    if len(reader.pages) > _MAX_PDF_PAGES:
        raise ValueError('PDF excede o limite de 500 páginas para cópia controlada.')
    writer = PdfWriter()
    label = f'COPIA CONTROLADA No {number} | {code} Rev.{revision}'
    who = f'Destino: {recipient[:65]} | Local: {location[:65]}'
    for source in reader.pages:
        width = float(source.mediabox.width)
        height = float(source.mediabox.height)
        target = writer.add_blank_page(width=width, height=height+44)
        target.merge_transformed_page(source, Transformation().translate(tx=0, ty=44))
        raw_footer = BytesIO()
        c = canvas.Canvas(raw_footer, pagesize=(width,height+44), pageCompression=1)
        c.setFillColorRGB(.95,.96,.97)
        c.rect(0, 0, width, 44, stroke=0, fill=1)
        c.setFillColorRGB(.20,.25,.30)
        c.setFont('Helvetica', 8)
        c.drawString(14, 26, label.encode('ascii','ignore').decode()[:110])
        c.drawString(14, 12, who.encode('ascii','ignore').decode()[:110])
        c.save()
        raw_footer.seek(0)
        target.merge_page(PdfReader(raw_footer).pages[0])
    target_file=BytesIO()
    writer.write(target_file)
    return target_file.getvalue()
