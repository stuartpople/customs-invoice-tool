"""When lines do not add up to the invoice total, recover the row whose printed amount
makes up the gap (exactly one place in the document), flagged for review."""
from pathlib import Path

from parse_coverage import (
    amount_gap,
    coverage_warnings,
    harvest_amount_gap_rows,
    items_total,
)


def _pad(code: str) -> str:
    return code


def _page(_idx: int) -> int:
    return 1


def test_synthetic_missing_row_recovered_by_amount():
    text = "\n".join([
        "Widget A  2 EA  84131900  GB  50.00",
        "Gasket set  1 EA  84849000  GB  30.00",
        "Bearing kit  1 EA  84829900  GB  12.50",
        "Total Value  92.50",
    ])
    items = [
        {'description': 'Widget A', 'total_value': '50.00', 'commodity_code': '84131900'},
        {'description': 'Gasket set', 'total_value': '30.00', 'commodity_code': '84849000'},
    ]
    gap = amount_gap(items, text)
    assert gap == 12.50, gap
    rows = harvest_amount_gap_rows(
        text.split('\n'), gap, pad_hs=_pad, page_at=_page, existing_keys=set(), currency='GBP'
    )
    assert len(rows) == 1
    row = rows[0]
    assert row['total_value'] == '12.50'
    assert row['commodity_code'] == '84829900'
    assert row['needs_review'] is True
    assert 'Bearing kit' in row['description']
    items.extend(rows)
    _, _, warnings = coverage_warnings(items, text)
    assert not any('do not match invoice total' in w for w in warnings), warnings


def test_ambiguous_amount_not_auto_added():
    text = "\n".join([
        "Widget A  1 EA  84131900  GB  50.00",
        "Spare one  1 EA  84829900  GB  12.50",
        "Spare two  1 EA  84829900  GB  12.50",
        "Total Value  75.00",
    ])
    items = [{'description': 'Widget A', 'total_value': '50.00', 'commodity_code': '84131900'}]
    gap = amount_gap(items, text)
    assert gap == 25.00, gap
    rows = harvest_amount_gap_rows(
        text.split('\n'), 12.50, pad_hs=_pad, page_at=_page, existing_keys=set()
    )
    assert rows == []


def test_no_matching_amount_no_row():
    text = "\n".join([
        "Widget A  1 EA  84131900  GB  50.00",
        "Total Value  92.50",
    ])
    rows = harvest_amount_gap_rows(
        text.split('\n'), 42.50, pad_hs=_pad, page_at=_page, existing_keys=set()
    )
    assert rows == []


def test_total_and_freight_lines_never_recovered():
    text = "\n".join([
        "Widget A  1 EA  84131900  GB  50.00",
        "Freight charge  12.50",
        "Total Value  62.50",
    ])
    rows = harvest_amount_gap_rows(
        text.split('\n'), 12.50, pad_hs=_pad, page_at=_page, existing_keys=set()
    )
    assert rows == []


def test_no_gap_when_carriage_explains_difference():
    text = "\n".join([
        "Widget A  1 EA  84131900  GB  50.00",
        "Freight charge  12.50",
        "Total Value  50.00",
        "Invoice Total  GBP 62.50",
    ])
    assert amount_gap([{'total_value': '50.00'}], text) is None


def test_ikf_real_invoice_item_6_recovered_from_gap():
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
    text = pymupdf.open(pdf)[0].get_text()
    # Simulate a parser that dropped the last row (item 6, BS23, 102.22)
    items = [
        {'description': 'x', 'total_value': v, 'commodity_code': hs}
        for v, hs in [
            ('546.64', '82059090'), ('202.75', '85364900'), ('1216.66', '85480000'),
            ('99.50', '39174000'), ('335.60', '85285290'),
        ]
    ]
    gap = amount_gap(items, text)
    assert gap == 102.22, gap
    rows = harvest_amount_gap_rows(
        text.split('\n'), gap, pad_hs=_pad, page_at=_page, existing_keys=set(), currency='GBP'
    )
    assert len(rows) == 1, rows
    assert rows[0]['commodity_code'] == '84849000', rows[0]
    assert 'Gasket' in rows[0]['description'], rows[0]['description']
    assert abs(items_total(items + rows) - 2503.37) < 0.01


if __name__ == '__main__':
    test_synthetic_missing_row_recovered_by_amount()
    test_ambiguous_amount_not_auto_added()
    test_no_matching_amount_no_row()
    test_total_and_freight_lines_never_recovered()
    test_no_gap_when_carriage_explains_difference()
    test_ikf_real_invoice_item_6_recovered_from_gap()
    print('ok')
