"""Monthly invoices for plots owned by legal entities.

The layout follows the TSN's paper invoice: bank details box, title, supplier
and buyer, one line item, totals with the amount in words, and the signed and
stamped footer cut from the approved scan (templates/documents/assets).
"""

from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from io import BytesIO
from pathlib import Path
import re
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

from .claims import clean_xml_text, convert_docx_to_pdf


SUPPLIER = {
    "name": 'ТСН "МИКРОРАЙОН ЭКОПАРК"',
    "inn": "5473022627",
    "kpp": "547301001",
    "bank": "СИБИРСКИЙ БАНК ПАО СБЕРБАНК",
    "bik": "045004641",
    "correspondent_account": "30101 810 5 0000 0000641",
    "account": "40703 810 6 4475 0000109",
}

# Plots owned by legal entities, keyed by plot number, with the buyer line
# printed on the invoice. The buyer can still be edited before issuing.
INVOICE_BUYERS = {
    "12": (
        'ООО "РУССТРОЙГРУПП", ИНН 5403066885, КПП 540601001, 630099, 54, '
        "НОВОСИБИРСКАЯ ОБЛАСТЬ, г. Новосибирск, ул. ЯДРИНЦЕВСКАЯ, д. 68/1, кв. 205"
    ),
}

DEFAULT_ITEM_NAME = "Членские взносы"

MONTH_NAMES = (
    "январь", "февраль", "март", "апрель", "май", "июнь",
    "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь",
)

FOOTER_IMAGE_MEDIA_PATH = "word/media/invoice_footer.jpg"
FOOTER_IMAGE_WIDTH_PX = 1600
FOOTER_IMAGE_HEIGHT_PX = 439

# A4 with the same margins as the paper invoice, in twentieths of a point.
PAGE_WIDTH = 11906
PAGE_HEIGHT = 16838
MARGIN_LEFT = 737
MARGIN_RIGHT = 567
MARGIN_TOP = 1134
MARGIN_BOTTOM = 567
CONTENT_WIDTH = PAGE_WIDTH - MARGIN_LEFT - MARGIN_RIGHT
EMU_PER_TWIP = 635


def invoice_buyer_for_plot(plot_number):
    return INVOICE_BUYERS.get(str(plot_number or "").strip())


def month_start(value):
    return date(value.year, value.month, 1)


def next_month_start(value):
    if value.month == 12:
        return date(value.year + 1, 1, 1)
    return date(value.year, value.month + 1, 1)


def parse_period(value):
    match = re.fullmatch(r"\s*(\d{4})-(\d{2})\s*", str(value or ""))
    if not match or not 1 <= int(match.group(2)) <= 12:
        raise ValueError("Укажите месяц счёта")
    return date(int(match.group(1)), int(match.group(2)), 1)


def parse_amount(value):
    text = re.sub(r"[\s ]", "", str(value or "")).replace(",", ".")
    if not text:
        return None
    try:
        amount = Decimal(text)
    except Exception as exc:
        raise ValueError("Сумма указана неверно") from exc
    amount = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if amount <= 0:
        raise ValueError("Сумма счёта должна быть больше нуля")
    return amount


def month_name(period):
    return MONTH_NAMES[period.month - 1]


def default_basis(item_name, period, plot_number):
    return f"{item_name} за {month_name(period)} {period.year} участок {plot_number}"


def invoice_filename(invoice):
    return (
        f"Счет уч {invoice.plot_number} {month_name(invoice.period)}"
        f"{invoice.period.year % 100:02d} №{invoice.number}.pdf"
    )


def format_invoice_money(value):
    amount = Decimal(value or 0).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    rubles, kopecks = f"{amount:.2f}".split(".")
    groups = []
    while rubles:
        groups.insert(0, rubles[-3:])
        rubles = rubles[:-3]
    return " ".join(groups) + "," + kopecks


_UNITS = {
    "m": ("", "один", "два", "три", "четыре", "пять", "шесть", "семь", "восемь", "девять"),
    "f": ("", "одна", "две", "три", "четыре", "пять", "шесть", "семь", "восемь", "девять"),
}
_TEENS = (
    "десять", "одиннадцать", "двенадцать", "тринадцать", "четырнадцать",
    "пятнадцать", "шестнадцать", "семнадцать", "восемнадцать", "девятнадцать",
)
_TENS = (
    "", "", "двадцать", "тридцать", "сорок", "пятьдесят",
    "шестьдесят", "семьдесят", "восемьдесят", "девяносто",
)
_HUNDREDS = (
    "", "сто", "двести", "триста", "четыреста", "пятьсот",
    "шестьсот", "семьсот", "восемьсот", "девятьсот",
)
_SCALES = (
    ("m", ("", "", "")),
    ("f", ("тысяча", "тысячи", "тысяч")),
    ("m", ("миллион", "миллиона", "миллионов")),
    ("m", ("миллиард", "миллиарда", "миллиардов")),
)


def _plural(number, forms):
    if 11 <= number % 100 <= 19:
        return forms[2]
    if number % 10 == 1:
        return forms[0]
    if 2 <= number % 10 <= 4:
        return forms[1]
    return forms[2]


def _triplet_words(number, gender):
    words = [_HUNDREDS[number // 100]]
    rest = number % 100
    if 10 <= rest <= 19:
        words.append(_TEENS[rest - 10])
    else:
        words.append(_TENS[rest // 10])
        words.append(_UNITS[gender][rest % 10])
    return [word for word in words if word]


def number_in_words(number):
    number = int(number)
    if number == 0:
        return "ноль"
    if number < 0 or number >= 10 ** 12:
        raise ValueError("Сумма вне допустимого диапазона")
    parts = []
    for gender, forms in _SCALES:
        triplet = number % 1000
        if triplet:
            words = _triplet_words(triplet, gender)
            if forms[0]:
                words.append(_plural(triplet, forms))
            parts.insert(0, " ".join(words))
        number //= 1000
    return " ".join(parts)


def amount_in_words(value):
    amount = Decimal(value or 0).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    rubles = int(amount)
    kopecks = int((amount - rubles) * 100)
    text = f"{number_in_words(rubles)} руб. {kopecks:02d} коп."
    return text[0].upper() + text[1:]


def invoice_footer_path():
    return (
        Path(__file__).resolve().parent.parent
        / "templates"
        / "documents"
        / "assets"
        / "invoice_footer.jpg"
    )


# --- DOCX building -------------------------------------------------------

def _run(text, bold=False, size=None):
    properties = ""
    if bold:
        properties += "<w:b/>"
    if size:
        properties += f'<w:sz w:val="{size}"/><w:szCs w:val="{size}"/>'
    if properties:
        properties = f"<w:rPr>{properties}</w:rPr>"
    text = escape(clean_xml_text(text))
    return f'<w:r>{properties}<w:t xml:space="preserve">{text}</w:t></w:r>'


def _paragraph(text="", bold=False, size=None, align=None, spacing_after=0, border_bottom=None,
               spacing_before=0):
    properties = f'<w:spacing w:before="{spacing_before}" w:after="{spacing_after}"/>'
    if border_bottom:
        properties += (
            f'<w:pBdr><w:bottom w:val="single" w:sz="{border_bottom}" w:space="1" '
            'w:color="000000"/></w:pBdr>'
        )
    if align:
        properties += f'<w:jc w:val="{align}"/>'
    run = _run(text, bold=bold, size=size) if text else ""
    return f"<w:p><w:pPr>{properties}</w:pPr>{run}</w:p>"


def _cell(width, paragraphs, *, span=1, vmerge=None, valign=None, borders=True, margin=None):
    properties = f'<w:tcW w:w="{width}" w:type="dxa"/>'
    if span > 1:
        properties += f'<w:gridSpan w:val="{span}"/>'
    if vmerge == "restart":
        properties += '<w:vMerge w:val="restart"/>'
    elif vmerge == "continue":
        properties += "<w:vMerge/>"
    if not borders:
        properties += (
            "<w:tcBorders>"
            + "".join(f'<w:{side} w:val="nil"/>' for side in ("top", "left", "bottom", "right"))
            + "</w:tcBorders>"
        )
    if margin is not None:
        properties += (
            "<w:tcMar>"
            + "".join(
                f'<w:{side} w:w="{margin}" w:type="dxa"/>'
                for side in ("left", "right")
            )
            + "</w:tcMar>"
        )
    if valign:
        properties += f'<w:vAlign w:val="{valign}"/>'
    body = "".join(paragraphs) or _paragraph()
    return f"<w:tc><w:tcPr>{properties}</w:tcPr>{body}</w:tc>"


def _table(widths, rows, borders=True):
    border_xml = ""
    if borders:
        border_xml = (
            "<w:tblBorders>"
            + "".join(
                f'<w:{side} w:val="single" w:sz="8" w:space="0" w:color="000000"/>'
                for side in ("top", "left", "bottom", "right", "insideH", "insideV")
            )
            + "</w:tblBorders>"
        )
    grid = "".join(f'<w:gridCol w:w="{width}"/>' for width in widths)
    body = "".join(rows)
    return (
        "<w:tbl><w:tblPr>"
        f'<w:tblW w:w="{sum(widths)}" w:type="dxa"/>'
        '<w:tblLayout w:type="fixed"/>'
        f"{border_xml}"
        '<w:tblCellMar><w:left w:w="60" w:type="dxa"/><w:right w:w="60" w:type="dxa"/></w:tblCellMar>'
        f"</w:tblPr><w:tblGrid>{grid}</w:tblGrid>{body}</w:tbl>"
    )


def _row(cells, height=None):
    properties = ""
    if height:
        properties = f'<w:trPr><w:trHeight w:val="{height}"/></w:trPr>'
    return f"<w:tr>{properties}{''.join(cells)}</w:tr>"


def _bank_details_table():
    widths = (2700, 2970, 1135, CONTENT_WIDTH - 2700 - 2970 - 1135)
    left = widths[0] + widths[1]
    return _table(widths, [
        _row([
            _cell(left, [_paragraph(SUPPLIER["bank"]), _paragraph(), _paragraph("Банк получателя")],
                  span=2, vmerge="restart"),
            _cell(widths[2], [_paragraph("БИК")]),
            _cell(widths[3], [_paragraph(SUPPLIER["bik"])]),
        ]),
        _row([
            _cell(left, [], span=2, vmerge="continue"),
            _cell(widths[2], [_paragraph("Счёт №")]),
            _cell(widths[3], [_paragraph(SUPPLIER["correspondent_account"])]),
        ]),
        _row([
            _cell(widths[0], [_paragraph(f"ИНН {SUPPLIER['inn']}")]),
            _cell(widths[1], [_paragraph(f"КПП {SUPPLIER['kpp']}")]),
            _cell(widths[2], [_paragraph("Счёт №")], vmerge="restart", valign="bottom"),
            _cell(widths[3], [_paragraph(SUPPLIER["account"])], vmerge="restart", valign="bottom"),
        ]),
        _row([
            _cell(left, [_paragraph(SUPPLIER["name"]), _paragraph(), _paragraph("Получатель")], span=2),
            _cell(widths[2], [], vmerge="continue"),
            _cell(widths[3], [], vmerge="continue"),
        ]),
    ])


def _parties_table(invoice):
    widths = (1600, CONTENT_WIDTH - 1600)
    supplier = f"{SUPPLIER['name']}, ИНН {SUPPLIER['inn']}, КПП {SUPPLIER['kpp']}"
    rows = []
    for label, value in (
        ("Поставщик:", supplier),
        ("Покупатель:", invoice.buyer),
        ("Основание:", invoice.basis),
    ):
        rows.append(_row([
            _cell(widths[0], [_paragraph(label, spacing_after=240)], borders=False, margin=0),
            _cell(widths[1], [_paragraph(value, bold=False, spacing_after=240)], borders=False, margin=0),
        ]))
    return _table(widths, rows, borders=False)


def _items_table(invoice):
    widths = (500, 4300, 1300, 900, 900, 1350)
    widths = widths + (CONTENT_WIDTH - sum(widths),)
    headers = ("№", "Товары (работы, услуги)", "Кол-во", "Ед. изм.", "НДС", "Цена за ед.", "Сумма")
    amount = format_invoice_money(invoice.amount)
    values = (
        ("1", "center"),
        (invoice.item_name, None),
        ("1,00", "right"),
        ("шт.", "center"),
        ("Без НДС", "center"),
        (amount, "right"),
        (amount, "right"),
    )
    return _table(widths, [
        _row([
            _cell(width, [_paragraph(text, align="center")])
            for width, text in zip(widths, headers)
        ]),
        _row([
            _cell(width, [_paragraph(text, align=align, size=18)])
            for width, (text, align) in zip(widths, values)
        ]),
    ])


def _totals_table(invoice):
    widths = (5200, 2900)
    widths = widths + (CONTENT_WIDTH - sum(widths),)
    amount = format_invoice_money(invoice.amount)

    def cells(left, label, value, left_bold=False):
        return _row([
            _cell(widths[0], [_paragraph(left, bold=left_bold, spacing_after=120)], borders=False, margin=0),
            _cell(widths[1], [_paragraph(label, bold=True, spacing_after=120)], borders=False),
            _cell(widths[2], [_paragraph(value, bold=True, align="right", spacing_after=120)], borders=False),
        ])

    return _table(widths, [
        cells("", "Итого:", amount),
        cells(f"Всего наименований 1 на {amount} руб.", "Без НДС", ""),
        cells(amount_in_words(invoice.amount), "Итого к оплате:", amount, left_bold=True),
    ], borders=False)


def _footer_image():
    cx = CONTENT_WIDTH * EMU_PER_TWIP
    cy = cx * FOOTER_IMAGE_HEIGHT_PX // FOOTER_IMAGE_WIDTH_PX
    return (
        '<w:p><w:pPr><w:spacing w:before="360" w:after="0"/></w:pPr><w:r><w:drawing>'
        '<wp:inline distT="0" distB="0" distL="0" distR="0">'
        f'<wp:extent cx="{cx}" cy="{cy}"/>'
        '<wp:docPr id="1" name="Подписи и печать"/>'
        '<a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
        '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
        '<pic:pic xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">'
        '<pic:nvPicPr><pic:cNvPr id="1" name="invoice_footer.jpg"/><pic:cNvPicPr/></pic:nvPicPr>'
        '<pic:blipFill><a:blip r:embed="rIdInvoiceFooter"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
        '<pic:spPr><a:xfrm><a:off x="0" y="0"/>'
        f'<a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr>'
        "</pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>"
    )


def invoice_document_xml(invoice):
    title = f"Счёт на оплату №{invoice.number} от {invoice.invoice_date.strftime('%d.%m.%Y')}"
    body = "".join((
        _bank_details_table(),
        _paragraph(title, bold=True, size=32, border_bottom=12, spacing_before=360, spacing_after=240),
        _parties_table(invoice),
        _paragraph(spacing_after=120),
        _items_table(invoice),
        _paragraph(spacing_after=120),
        _totals_table(invoice),
        _paragraph(border_bottom=12),
        _footer_image(),
    ))
    section = (
        f'<w:sectPr><w:pgSz w:w="{PAGE_WIDTH}" w:h="{PAGE_HEIGHT}"/>'
        f'<w:pgMar w:top="{MARGIN_TOP}" w:right="{MARGIN_RIGHT}" w:bottom="{MARGIN_BOTTOM}" '
        f'w:left="{MARGIN_LEFT}" w:header="0" w:footer="0" w:gutter="0"/></w:sectPr>'
    )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
        'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing">'
        f"<w:body>{body}{section}</w:body></w:document>"
    )


CONTENT_TYPES_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="xml" ContentType="application/xml"/>'
    '<Default Extension="jpg" ContentType="image/jpeg"/>'
    '<Override PartName="/word/document.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
    '<Override PartName="/word/styles.xml" '
    'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
    "</Types>"
)

PACKAGE_RELS_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rId1" '
    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
    'Target="word/document.xml"/>'
    "</Relationships>"
)

DOCUMENT_RELS_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Id="rIdStyles" '
    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
    'Target="styles.xml"/>'
    '<Relationship Id="rIdInvoiceFooter" '
    'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
    'Target="media/invoice_footer.jpg"/>'
    "</Relationships>"
)

STYLES_XML = (
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
    '<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
    "<w:docDefaults><w:rPrDefault><w:rPr>"
    '<w:rFonts w:ascii="Arial" w:hAnsi="Arial" w:cs="Arial" w:eastAsia="Arial"/>'
    '<w:sz w:val="20"/><w:szCs w:val="20"/><w:lang w:val="ru-RU"/>'
    "</w:rPr></w:rPrDefault>"
    '<w:pPrDefault><w:pPr><w:spacing w:before="0" w:after="0" w:line="240" w:lineRule="auto"/></w:pPr></w:pPrDefault>'
    "</w:docDefaults>"
    '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/>'
    '<w:rPr><w:rFonts w:ascii="Arial" w:hAnsi="Arial" w:cs="Arial" w:eastAsia="Arial"/></w:rPr></w:style>'
    "</w:styles>"
)


def render_invoice_docx(invoice, footer_path=None):
    footer = Path(footer_path or invoice_footer_path()).read_bytes()
    if not footer.startswith(b"\xff\xd8"):
        raise ValueError("Подвал счёта должен быть в формате JPEG")
    output = BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as package:
        package.writestr("[Content_Types].xml", CONTENT_TYPES_XML)
        package.writestr("_rels/.rels", PACKAGE_RELS_XML)
        package.writestr("word/_rels/document.xml.rels", DOCUMENT_RELS_XML)
        package.writestr("word/styles.xml", STYLES_XML)
        package.writestr("word/document.xml", invoice_document_xml(invoice))
        package.writestr(FOOTER_IMAGE_MEDIA_PATH, footer)
    output.seek(0)
    return output


def render_invoice_pdf(invoice, converter=None):
    return convert_docx_to_pdf(render_invoice_docx(invoice), converter=converter)
