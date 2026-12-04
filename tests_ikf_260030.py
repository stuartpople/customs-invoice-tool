"""IKF/RS vertical-table invoices: short stock codes (e.g. 'BS23') must not drop the last line.

IKF_260030_LTD.pdf: 6 lines, goods 2 503,37, freight 450,00, invoice total 2 953,37.
"""
import json
import tempfile
from pathlib import Path

from line_item_parser import LineItemParser
from parse_coverage import coverage_warnings, invoice_total_hint, items_total, parse_money


def test_ikf_short_stock_code_accepted():
    p = LineItemParser()
    assert p._is_ikf_stock_number('BS23')
    assert p._is_ikf_stock_number('D200-SS')
    # Plain short words in descriptions are not stock numbers
    assert not p._is_ikf_stock_number('Set')
    assert not p._is_ikf_stock_number('Kit')


def test_european_money_and_total_hint():
    assert parse_money('2 953,37') == 2953.37
    assert parse_money('1 216,66') == 1216.66
    text = """
    Goods Value
    2 503,37 Total Net Wt
    28,350
    Freight charge
    450,00
    2 953,37
    Name of Signatory
    Invoice Total   GBP
    Page 1 of 1
    """
    assert abs((invoice_total_hint(text) or 0) - 2953.37) < 0.01


def test_ikf_260030_pdf_all_six_lines():
    try:
        import pymupdf
    except ImportError:
        return
    pdf = Path(
        '/Users/stuartpople/.cursor/projects/Users-stuartpople-logisticore/'
        'attachments/9859445d-1ddd-42b8-9a2f-4f95132db15b/IKF_260030_LTD.pdf'
    )
    if not pdf.exists():
        return
    doc = pymupdf.open(pdf)
    text = '\n'.join(p.get_text() for p in doc)
    pages = [{'page_number': i + 1, 'status': 'success', 'text': p.get_text()} for i, p in enumerate(doc)]
    with tempfile.TemporaryDirectory() as tmp:
        job = Path(tmp)
        (job / 'pages.json').write_text(json.dumps({'pages': pages}))
        (job / 'metadata.json').write_text(json.dumps({'pdf_path': str(pdf)}))
        result = LineItemParser().parse_job_items('ikf-260030', job, 'export')
    items = result.get('items') or []
    assert len(items) == 6, [it.get('stock_number') for it in items]
    by = {str(it.get('item_number')): it for it in items}
    assert by['6']['stock_number'] == 'BS23'
    assert by['6']['commodity_code'] == '84849000'
    assert by['6']['country_of_origin'] == 'GB'
    assert abs(items_total(items) - 2503.37) < 0.01
    _, _, warnings = coverage_warnings(items, text)
    assert not any('do not match invoice total' in w for w in warnings), warnings


if __name__ == '__main__':
    test_ikf_short_stock_code_accepted()
    test_european_money_and_total_hint()
    test_ikf_260030_pdf_all_six_lines()
    print('ok')
