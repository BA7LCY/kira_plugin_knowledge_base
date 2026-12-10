from io import BytesIO

from PIL import Image
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject

from ..engine.knowledge_base.parsers.pdf_parser import PDFParser


async def test_pdf_flate_image_is_a_real_png_without_changing_text():
    writer = PdfWriter()
    page = writer.add_blank_page(100, 100)
    pixels = bytes([255, 0, 0, 0, 255, 0, 0, 0, 255, 240, 240, 240])
    raster = DecodedStreamObject()
    raster.set_data(pixels)
    encoded = raster.flate_encode()
    encoded.update({
        NameObject('/Type'): NameObject('/XObject'),
        NameObject('/Subtype'): NameObject('/Image'),
        NameObject('/Width'): NumberObject(2),
        NameObject('/Height'): NumberObject(2),
        NameObject('/ColorSpace'): NameObject('/DeviceRGB'),
        NameObject('/BitsPerComponent'): NumberObject(8),
    })
    page[NameObject('/Resources')] = DictionaryObject({
        NameObject('/XObject'): DictionaryObject({NameObject('/Im0'): writer._add_object(encoded)}),
        NameObject('/Font'): DictionaryObject({NameObject('/F1'): DictionaryObject({
            NameObject('/Type'): NameObject('/Font'),
            NameObject('/Subtype'): NameObject('/Type1'),
            NameObject('/BaseFont'): NameObject('/Helvetica'),
        })}),
    })
    content = DecodedStreamObject()
    content.set_data(b'BT /F1 10 Tf 4 60 Td (normal text) Tj ET\nq 20 0 0 20 4 10 cm /Im0 Do Q')
    page[NameObject('/Contents')] = writer._add_object(content)
    pdf = BytesIO()
    writer.write(pdf)

    result = await PDFParser().parse(pdf.getvalue(), 'synthetic.pdf')
    assert result.text.strip() == 'normal text'
    (asset,) = result.media
    assert asset.file_name == 'page_0_img_1.png' and asset.mime_type == 'image/png'
    with Image.open(BytesIO(asset.content)) as decoded:
        assert decoded.format == 'PNG' and decoded.size == (2, 2)
        assert decoded.tobytes() == pixels
