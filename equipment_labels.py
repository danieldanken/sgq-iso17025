"""Etiquetas A4, QR para ficha autenticada; informações datadas, não autorização física."""
from datetime import datetime
from io import BytesIO
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4
from reportlab.lib.colors import HexColor
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.graphics import renderPDF
from reportlab.pdfbase.pdfmetrics import stringWidth


def fit(text,width,font,size):
    text=str(text or '—').replace('\r',' ').replace('\n',' ')
    while stringWidth(text,font,size)>width and text:
        text=text[:-1]
    return text


def labels_pdf(rows):
    out=BytesIO();c=canvas.Canvas(out,pagesize=A4);c.setTitle('SGQIA — Etiquetas de equipamentos')
    w,h=A4;cw=(w-64)/2;ch=109
    for i,r in enumerate(rows):
        if i and i%14==0:c.showPage()
        x=26+(i%2)*(cw+12);y=h-26-(i%14//2+1)*ch
        eq=r['item'];state=r['state'];color={'released':'#1C6648','attention':'#9E3B33','inativo':'#5F6569'}[state]
        c.setStrokeColor(HexColor('#A1AEAA'));c.roundRect(x,y,cw,ch-7,5,stroke=1,fill=0)
        c.setFillColor(HexColor(color));c.rect(x+1,y+1,cw-2,18,stroke=0,fill=1)
        c.setFillColor(HexColor('#FFFFFF'));c.setFont('Helvetica-Bold',9);c.drawCentredString(x+cw/2,y+6,fit(r['label'].upper(),cw-12,'Helvetica-Bold',9))
        c.setFillColor(HexColor('#172722'));c.setFont('Helvetica-Bold',13);c.drawString(x+9,y+83,fit(eq.display_code,cw-78,'Helvetica-Bold',13))
        c.setFont('Helvetica',9);c.drawString(x+9,y+69,fit(eq.name,cw-78,'Helvetica',9))
        c.drawString(x+9,y+54,fit('Série: '+(eq.serial or '—'),cw-78,'Helvetica',9))
        due=r['next_due'].strftime('%d/%m/%Y') if r['next_due'] else 'Não definido'
        c.drawString(x+9,y+41,fit('Próx. controle: '+due,cw-78,'Helvetica',9))
        c.setFont('Helvetica',7);c.drawString(x+9,y+29,'Emitida em '+datetime.now().strftime('%d/%m/%Y')+' · Consulte a ficha')
        qr=QrCodeWidget(f'https://app.sgqia.com.br/equipment/{eq.id}');a,b,d,e=qr.getBounds();size=54
        drawing=Drawing(size,size,transform=[size/(d-a),0,0,size/(e-b),0,0]);drawing.add(qr);renderPDF.draw(drawing,c,x+cw-65,y+37)
    c.save();return out.getvalue()
