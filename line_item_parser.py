"""
Line Item Parser - Pass 2: Extract structured data from extracted text
Handles multi-page items and uses proven parsing from pdf_extractor.py
Uses GPT-4o when an OpenAI API key is available (st.secrets["OPENAI_API_KEY"]
or the OPENAI_API_KEY environment variable); falls back to regex otherwise.
"""
import os
import re
from typing import List, Dict, Tuple, Optional
import json
from pathlib import Path
from ocr_utils import clean_ocr_text
from countries import normalize_country_iso, looks_like_country_token


_IKF_UOM_TOKENS = frozenset({
    'EA', 'BAG', 'REEL', 'BOX', 'PK', 'PCS', 'SET', 'PACK', 'M', 'KG',
    'PAIR', 'PAIRS', 'RL', 'ROLL', 'KIT', 'CAN', 'TUB', 'DRM', 'LOT', 'FA',
    'CASE', 'MREEL', 'EACH', 'ITEM', 'UNIT', 'ST',
})

_IKF_FOOTER_MARKERS = (
    'bank details:', 'please remit', 'total invoice', 'grand total',
    'payment terms', 'account number', 'goods value', 'freight charge',
    'name of signatory', 'invoice total', 'product information/packing',
    'please mention in all correspondence',
)


class LineItemParser:
    """Parse line items from extracted page text using proven patterns"""

    @staticmethod
    def _page_at(page_map: Dict, offset: int, default: int = 1) -> int:
        """Resolve character offset to page number (sparse boundary map)."""
        bounds = page_map.get("_boundaries") if isinstance(page_map, dict) else None
        if not bounds:
            if isinstance(page_map, dict) and offset in page_map:
                return page_map[offset]
            return default
        result = default
        for start, num in bounds:
            if offset >= start:
                result = num
        return result

    def _dispatch_dedicated_parser(
        self,
        parser_id: str,
        all_text: str,
        direction: str,
        page_map: Dict,
        pages_data: Dict,
        job_dir: Optional[Path] = None,
    ) -> Optional[Dict]:
        """Run one known layout parser by id. Returns packed result or None."""
        from supplier_layout_cache import DEDICATED_PARSERS

        if parser_id not in DEDICATED_PARSERS:
            return None
        lines = all_text.split("\n")
        pad_to_10 = direction.lower() == "import"
        items: List[Dict] = []
        allow_ai = False

        try:
            if parser_id == "rs_sitpro":
                items = self._parse_pattern_format(
                    lines, direction, page_map, explicit_only=True
                )
            elif parser_id == "solarlux":
                items = self._parse_solarlux_format(lines, direction, page_map)
            elif parser_id == "marlow":
                items = self._parse_marlow_format(lines, direction, page_map)
            elif parser_id == "vertical_table_ikf":
                data_start = 0
                for i, line in enumerate(lines):
                    tok = line.strip()
                    if (
                        tok.isdigit()
                        and int(tok) == 1
                        and i + 1 < len(lines)
                        and self._is_ikf_stock_number(lines[i + 1])
                    ):
                        data_start = i
                        break
                items = (
                    self._parse_vertical_table_ikf(
                        lines, data_start, 12, direction, page_map, pad_to_10
                    )
                    if data_start
                    else []
                )
            elif parser_id == "arrow_export":
                items = self._parse_arrow_export_format(lines, direction, page_map)
            elif parser_id == "xosil":
                items = self._parse_xosil_format(all_text, direction, page_map)
            elif parser_id == "sugatsune":
                items = self._finalize_parsed_items(
                    self._parse_sugatsune_format(lines, direction, page_map),
                    all_text,
                )
            elif parser_id == "tintometer":
                items = self._finalize_parsed_items(
                    self._parse_tintometer_format(lines, direction, page_map),
                    all_text,
                )
            elif parser_id == "yacht_package":
                items = self._finalize_parsed_items(
                    self._parse_yacht_package_format(lines, direction, page_map),
                    all_text,
                )
            elif parser_id == "noc_scientific":
                items = self._finalize_parsed_items(
                    self._parse_noc_scientific_format(lines, direction, page_map),
                    all_text,
                )
            elif parser_id in ("bas_commercial", "goods_description_commodity"):
                items = self._finalize_parsed_items(
                    self._parse_bas_commercial_format(lines, direction, page_map),
                    all_text,
                )
                parser_id = "bas_commercial"
            elif parser_id == "ati":
                pdf_path = ""
                if job_dir:
                    metadata_path = Path(job_dir) / "metadata.json"
                    if metadata_path.exists():
                        with open(metadata_path) as _mf:
                            pdf_path = (json.load(_mf) or {}).get("pdf_path", "")
                if pdf_path and Path(pdf_path).exists():
                    import fitz as _fitz_ati
                    _ati_doc = _fitz_ati.open(pdf_path)
                    items = self._parse_ati_format(_ati_doc, direction, page_map)
                    _ati_doc.close()
                else:
                    return None
            else:
                return None
        except Exception as exc:
            print(f"[LayoutCache] dispatch {parser_id} failed: {exc}")
            return None

        if not items:
            return None
        return self._pack_result(
            items,
            pages_data,
            direction,
            parser_id,
            all_text,
            page_map,
            allow_ai=allow_ai,
        )

    def _attach_layout_cache(
        self,
        packed: Dict,
        fingerprint_info: Dict,
        *,
        cache_hit: bool = False,
        source: str = "detect",
    ) -> Dict:
        """Stamp fingerprint on the result and remember successful dedicated parses."""
        if not isinstance(packed, dict):
            return packed
        packed["supplier_fingerprint"] = fingerprint_info or {}
        packed["layout_cache_hit"] = bool(cache_hit)
        try:
            from supplier_layout_cache import (
                DEDICATED_PARSERS,
                record_parse_success,
            )
            fmt = packed.get("format_type") or ""
            if (
                fmt in DEDICATED_PARSERS
                and packed.get("items")
                and not packed.get("parse_warning")
                and (fingerprint_info or {}).get("fingerprint")
            ):
                record_parse_success(fingerprint_info, fmt, source=source)
        except Exception as exc:
            print(f"[LayoutCache] record failed: {exc}")
        return packed

    def parse_job_items(self, job_id: str, job_dir: Path, direction: str = "export") -> Dict:
        """
        Parse line items from a completed job's pages.json
        
        Args:
            job_id: ID of the job
            job_dir: Path to job directory
            direction: "export" or "import"
            
        Returns:
            Dict with parsed items and metadata
        """
        pages_json_path = job_dir / "pages.json"
        
        if not pages_json_path.exists():
            return {"error": "pages.json not found", "items": []}
        
        with open(pages_json_path) as f:
            pages_data = json.load(f)
        
        # Concatenate all successful page texts
        all_text = ""
        page_map = {}  # Track which page each character position is on
        
        page_boundaries: List[Tuple[int, int]] = []
        for page in pages_data.get("pages", []):
            if page.get("status") == "success":
                page_num = page.get("page_number")
                text = page.get("text", "")
                start_pos = len(all_text)
                page_boundaries.append((start_pos, page_num))
                all_text += f"\n--- PAGE {page_num} ---\n{text}\n"
        page_map = {"_boundaries": page_boundaries}
        
        if not all_text:
            return {"error": "No text extracted", "items": []}

        # Clean up OCR text before extraction
        ocr_text = clean_ocr_text(all_text)

        # ── Supplier layout cache: reuse the dedicated parser that worked before ─
        from supplier_layout_cache import (
            classify_layout_hint,
            extract_supplier_fingerprint,
            get_cached_parser,
        )
        fp_info = extract_supplier_fingerprint(all_text)
        self._current_fingerprint = fp_info
        self._layout_source = "detect"
        self._layout_cache_hit = False
        _fp_key = (fp_info or {}).get("fingerprint")
        if _fp_key:
            _cached = get_cached_parser(_fp_key)
            if _cached and not int(_cached.get("needs_regen") or 0):
                _pid = _cached.get("parser_id") or ""
                print(
                    f"[LayoutCache] hit {_fp_key} → {_pid} "
                    f"(successes={_cached.get('success_count')})"
                )
                self._layout_source = "cache"
                self._layout_cache_hit = True
                _cached_packed = self._dispatch_dedicated_parser(
                    _pid, all_text, direction, page_map, pages_data, job_dir
                )
                if (
                    _cached_packed
                    and _cached_packed.get("items")
                    and not _cached_packed.get("parse_warning")
                ):
                    return _cached_packed
                print(
                    "[LayoutCache] cached parser returned gaps — "
                    "falling through to detectors"
                )
                self._layout_source = "detect"
                self._layout_cache_hit = False

        # ── Format pre-detection: skip AI for known regex-handled formats ─────
        # RS Components SITPRO invoices have "HS export code XXXXXXXX" on its own
        # line below each item. The regex parser handles this perfectly. AI cannot
        # reliably distinguish the HS code from item prices in this layout.
        _is_rs_sitpro = (
            re.search(r'HS\s+export\s+code\s+\d{6,10}', all_text, re.IGNORECASE) is not None
            or (
                'RS Components' in all_text
                and 'SITPRO' in all_text
            )
        )
        if _is_rs_sitpro:
            print("[Parser] RS Components SITPRO format detected — using regex parser directly")
            lines = all_text.split('\n')
            items = self._parse_pattern_format(lines, direction, page_map, explicit_only=True)
            return self._pack_result(
                items, pages_data, direction, "rs_sitpro", all_text, page_map, allow_ai=False
            )

        # ── Solarlux / "Comm. code" table format ──────────────────────────────
        # Invoices with "Article no." and "Comm. code" column headers use a
        # table layout: Article no. | Description | Qty | Unit price EUR |
        # Total price EUR | Net weight (kg) | Comm. code | Country of origin
        # e.g. SOLARLUX GmbH invoices. All numeric data sits on the same line
        # as the article number; descriptions may wrap to subsequent lines.
        _is_solarlux = (
            re.search(r'Comm\.?\s*code', all_text, re.IGNORECASE) is not None
            and re.search(r'Article\s+no\.?', all_text, re.IGNORECASE) is not None
        )
        if _is_solarlux:
            print("[Parser] Solarlux 'Comm. code' table format detected — using dedicated parser")
            lines = all_text.split('\n')
            items = self._parse_solarlux_format(lines, direction, page_map)
            return self._pack_result(items, pages_data, direction, "solarlux", all_text, page_map)

        # ── Marlow Ropes / "Item No. … HS Code … UoM" table format ───────────
        # Invoices with "Item No.", "HS Code", and "UoM" column headers.
        # Column order: Item No. | Description | Qty | UoM | HS Code | COO |
        #               Total Item Weight | Unit Price | Total Amount
        # SOR/PSHPT/POR order-reference lines are interspersed and must be skipped.
        _is_marlow = (
            (
                re.search(r'Marlow\s+Ropes', all_text, re.IGNORECASE) is not None
                or 'marlowropes.com' in all_text.lower()
            )
            and (
                re.search(r'HS\s*Code', all_text, re.IGNORECASE) is not None
                or re.search(r'\bItem\s*No', all_text, re.IGNORECASE) is not None
            )
        )
        if _is_marlow:
            print("[Parser] Marlow Ropes 'HS Code / UoM' table format detected — using dedicated parser")
            lines = all_text.split('\n')
            items = self._parse_marlow_format(lines, direction, page_map)
            return self._pack_result(items, pages_data, direction, "marlow", all_text, page_map)

        # ── IKF / RS Components vertical table (HS Codes + CofO per line) ─────
        # PyMuPDF emits one field per line: item#, stock, description, UOM, qty,
        # prices, weights, 8-digit HS, CofO, country. Must use regex — AI often
        # treats stock numbers or amounts as commodity codes.
        _is_ikf_vertical = (
            re.search(r'\bHS\s+Codes\b', all_text) is not None
            and re.search(r'\bCofO\b', all_text) is not None
            and re.search(r'Stock\s+No', all_text, re.IGNORECASE) is not None
            and re.search(r'\bUnit\s+Price\b', all_text, re.IGNORECASE) is not None
        )
        if _is_ikf_vertical:
            print("[Parser] IKF/RS vertical table detected — using dedicated IKF parser (skip AI)")
            lines = all_text.split("\n")
            pad_to_10 = direction.lower() == "import"
            # Prefer the variable-stride IKF parser directly. Going via
            # _parse_line_items_proven used to mis-detect stride when item 1
            # qty was 2 and then fall into the ATI fixed-stride path (0 items).
            data_start = 0
            for i, line in enumerate(lines):
                if "HS Codes" in line or "HS Code" in line:
                    for j in range(i + 1, min(i + 8, len(lines))):
                        tok = lines[j].strip()
                        if (
                            tok.isdigit()
                            and int(tok) == 1
                            and j + 1 < len(lines)
                            and self._is_ikf_stock_number(lines[j + 1])
                        ):
                            data_start = j
                            break
                    if data_start:
                        break
            if not data_start:
                for i, line in enumerate(lines):
                    tok = line.strip()
                    if (
                        tok.isdigit()
                        and int(tok) == 1
                        and i + 1 < len(lines)
                        and self._is_ikf_stock_number(lines[i + 1])
                    ):
                        data_start = i
                        break
            items = (
                self._parse_vertical_table_ikf(lines, data_start, 12, direction, page_map, pad_to_10)
                if data_start
                else []
            )
            if not items:
                # Fallback: previous tabular detector (still includes stride fix)
                items, _fmt = self._parse_line_items_proven(all_text, direction, page_map)
            return self._pack_result(
                items, pages_data, direction, "vertical_table_ikf", all_text, page_map, allow_ai=False
            )

        # ── Arrow Export / (cc:XXXXXXXXXX) bracket HS code format ─────────────
        # Invoices from Arrow Export (and similar) embed HS codes inline as
        # "(cc:8204120000)". PyMuPDF extracts the columns in an unusual order:
        #   TOTAL_PRICE → ITEM_NUM. → UNIT_PRICE → description lines →
        #   (cc:HS_CODE) → UOM → QTY
        _is_arrow_export = re.search(r'\(cc:\d{8,10}\)', all_text) is not None
        if _is_arrow_export:
            print("[Parser] Arrow Export '(cc:...)' bracket HS code format detected — using dedicated parser")
            lines = all_text.split('\n')
            items = self._parse_arrow_export_format(lines, direction, page_map)
            # Dedicated parser owns this layout — AI merge only invents duplicates
            # when page footers / MAWB digits look like "missing" HS codes.
            return self._pack_result(
                items, pages_data, direction, "arrow_export", all_text, page_map,
                allow_ai=False,
            )

        # ── X-OSIL (Ocean Scientific) / "HS DDDD DDDD DD" spaced HS code format ─
        # Invoices from Ocean Scientific International have HS codes formatted as
        # "HS 9015 8080 00" (digit groups separated by spaces). PyMuPDF extracts
        # the two columns interleaved: all price rows first (unit, total, VAT, qty
        # as 4 separate lines per item), then all description rows.
        _is_xosil = re.search(r'HS\s+\d{4}\s+\d{4}\s+\d{2}', all_text) is not None
        if _is_xosil:
            print("[Parser] X-OSIL 'HS DDDD DDDD DD' spaced HS code format detected — using dedicated parser")
            items = self._parse_xosil_format(all_text, direction, page_map)
            return self._pack_result(items, pages_data, direction, "xosil", all_text, page_map)

        # ── Sugatsune Kogyo (UK) hardware invoices ────────────────────────────
        # Layout: STOCK CODE / PRODUCT / DESCRIPTION / QTY / PRICE / UNIT / VALUE
        # with Country + 8–10 digit HS under each item (PyMuPDF vertical or OCR).
        if self._is_sugatsune_invoice(all_text):
            print("[Parser] Sugatsune invoice detected — using dedicated parser")
            items = self._parse_sugatsune_format(all_text.split("\n"), direction, page_map)
            items = self._finalize_parsed_items(items, all_text)
            return self._pack_result(items, pages_data, direction, "sugatsune", all_text, page_map)

        # ── Tintometer / Lovibond / DTK Water commercial invoices ────────────
        # STOCK + pack line + dotted HS (3822.90.0000) + description + UOM +
        # qty/price floats. OCR often uses European commas (154,06). Never AI —
        # remittance footers contain 8-digit bank accounts that look like HS.
        if self._is_tintometer_invoice(all_text):
            print("[Parser] Tintometer/Lovibond invoice detected — dedicated parser")
            items = self._parse_tintometer_format(
                all_text.split("\n"), direction, page_map
            )
            items = self._finalize_parsed_items(items, all_text)
            return self._pack_result(
                items, pages_data, direction, "tintometer", all_text, page_map,
                allow_ai=False,
            )

        # ── Yacht / shipyard package commercial invoice (Pendennis / YSCI…) ───
        # Package-grouped vertical table: Quantity → Item → Origin → HS → £Value
        # (optional Ply M3). Header often states a total that doesn't match the
        # listed packages — parser still extracts every printed line.
        if self._is_yacht_package_invoice(all_text):
            print("[Parser] Yacht package commercial invoice detected — dedicated parser")
            items = self._parse_yacht_package_format(
                all_text.split("\n"), direction, page_map
            )
            items = self._finalize_parsed_items(items, all_text)
            return self._pack_result(
                items, pages_data, direction, "yacht_package", all_text, page_map,
                allow_ai=False,
            )

        # ── NOC / scientific equipment packing list (HS CODE + Ex Licence) ─────
        # National Oceanography Centre / University of Plymouth research kits:
        # vertical columns Item/Barcode or BOX ID → Origin → Weight → Value → HS CODE.
        # Excel→PDF conversions of the same sheet land here too. Never AI — layout
        # is regular enough for regex and AI invents spare lines on long kits.
        if self._is_noc_scientific_packing_list(all_text):
            print("[Parser] NOC scientific packing list detected — dedicated parser (AI disabled)")
            items = self._parse_noc_scientific_format(
                all_text.split("\n"), direction, page_map
            )
            items = self._finalize_parsed_items(items, all_text)
            return self._pack_result(
                items, pages_data, direction, "noc_scientific", all_text, page_map,
                allow_ai=False,
            )

        # ── BAS (British Antarctic Survey) / BoL-grouped vertical commodity table ──
        # Never fall through to Gemini for this layout — AI invents lines (e.g. tampons).
        if self._should_use_bas_parser(all_text):
            print("[Parser] BAS / goods-description table detected — dedicated parser (AI disabled)")
            items = self._parse_bas_commercial_format(all_text.split("\n"), direction, page_map)
            items = self._finalize_parsed_items(items, all_text)
            fmt = (
                "bas_commercial"
                if self._is_bas_commercial_invoice(all_text)
                else "goods_description_commodity"
            )
            return self._pack_result(
                items, pages_data, direction, fmt, all_text, page_map, allow_ai=False
            )

        # ── ATI (Applied Technologies International) / "COC / HS Code / Unit of Measure" table ──
        # Invoices with "Description / HS Code / CofO", "COC", "Unit of Measure",
        # "Unit Weight", "Line Weight" column headers.  PyMuPDF extracts two column
        # types per page: wide blocks (width≈550) contain item data rows; narrow
        # blocks (width<200, x0≈103) contain the right-column description text.
        # Block-level fitz access is required, so we read the original PDF from
        # job metadata.
        _is_ati = (
            re.search(r'Description\s*/\s*HS Code\s*/\s*CofO', all_text) is not None
            and re.search(r'\bCOC\b', all_text) is not None
            and re.search(r'Unit of Measure|\bUoM\b', all_text) is not None
            and re.search(r'Unit Weight', all_text) is not None
            and re.search(r'Line Weight', all_text) is not None
        )
        if _is_ati:
            print("[Parser] ATI 'COC / HS Code / Unit of Measure' table format detected — using block parser")
            # Need original PDF for block-level parsing
            pdf_path = ""
            metadata_path = job_dir / "metadata.json"
            if metadata_path.exists():
                with open(metadata_path) as _mf:
                    _meta = json.load(_mf)
                pdf_path = _meta.get("pdf_path", "")
            if pdf_path and Path(pdf_path).exists():
                import fitz as _fitz_ati
                _ati_doc = _fitz_ati.open(pdf_path)
                items = self._parse_ati_format(_ati_doc, direction, page_map)
                _ati_doc.close()
                if items:
                    return self._pack_result(
                        items, pages_data, direction, "ati", all_text, page_map,
                        allow_ai=False,
                    )
                # If block parser returned nothing, fall through to LLM
                print("[Parser] ATI block parser found no items — falling back to LLM")

        # ── LLM path ──────────────────────────────────────────────────────────
        # Priority: 1) Google Gemini (free tier) → 2) OpenAI → 3) regex fallback

        def _llm_quality_ok(items_list, source_text: str = ""):
            """Return True only if the AI result looks trustworthy.
            Rejects results where none of the items have a commodity_code —
            that means the AI found items but couldn't identify any HS codes,
            which happens when it confuses price/value columns for HS codes and
            the sanity validator strips them all out.
            Also requires descriptions to be grounded in the source OCR text —
            invented products (e.g. 'Tampons', random Cisco SKUs) must not pass.
            """
            if not items_list:
                return False
            grounded = (
                self._filter_llm_items_to_source_text(items_list, source_text)
                if source_text
                else items_list
            )
            if len(grounded) < max(1, int(len(items_list) * 0.6)):
                print(
                    f"[Parser] Rejecting AI extract: only {len(grounded)}/{len(items_list)} "
                    "items grounded in invoice text"
                )
                return False
            items_list[:] = grounded
            codes = [it.get("commodity_code") for it in items_list if it.get("commodity_code")]
            if not codes:
                return False
            if len(codes) / len(items_list) < 0.3:
                return False
            # Reject when many codes are short digit strings (stock/part numbers)
            eight_digit = sum(
                1 for c in codes
                if len(re.sub(r'\D', '', str(c))) >= 8
            )
            return eight_digit / len(codes) >= 0.5

        # Regex-first for speed when layout looks tabular (skip 5–30s AI round-trip)
        _has_table_hints = (
            re.search(r'\bHS\s+Codes?\b', all_text, re.IGNORECASE)
            or re.search(r'\bcommodity\s+code\b', all_text, re.IGNORECASE)
            or self._looks_like_goods_description_commodity_table(all_text)
            or (
                re.search(r'\bstock\s+no', all_text, re.IGNORECASE)
                and re.search(r'\bunit\s+price\b', all_text, re.IGNORECASE)
            )
        )
        if _has_table_hints:
            if self._should_use_bas_parser(all_text):
                _rx_items = self._parse_bas_commercial_format(
                    all_text.split("\n"), direction, page_map
                )
                _rx_fmt = "bas_commercial"
            else:
                _rx_items, _rx_fmt = self._parse_line_items_proven(all_text, direction, page_map)
            _rx_items = self._finalize_parsed_items(_rx_items, all_text)
            if _llm_quality_ok(_rx_items, all_text):
                print(f"[Parser] Regex-first ({_rx_fmt}) — {len(_rx_items)} items, skipping AI unless coverage fails")
                return self._pack_result(
                    _rx_items, pages_data, direction, _rx_fmt or "regex_first", all_text, page_map
                )

        # BAS-style invoices must never use AI — it hallucinates plausible tariff lines.
        if self._should_use_bas_parser(all_text):
            print("[Parser] BAS-style layout — refusing AI, returning regex-only result")
            items, format_type = self._parse_line_items_proven(all_text, direction, page_map)
            items = self._finalize_parsed_items(items, all_text)
            return self._pack_result(
                items, pages_data, direction, format_type or "bas_commercial", all_text, page_map, allow_ai=False
            )

        # 1. Google Gemini Flash — free tier, 1,500 req/day, no credit card needed
        google_key = self._get_secret("GOOGLE_API_KEY")
        if google_key:
            # Cheap layout classify first: one tiny request → dedicated parser,
            # instead of extracting every line item with AI.
            try:
                _first_page = ""
                for _pg in pages_data.get("pages") or []:
                    if _pg.get("status") == "success" and (_pg.get("text") or "").strip():
                        _first_page = _pg.get("text") or ""
                        break
                if not _first_page:
                    _first_page = all_text[:6000]
                _hint = classify_layout_hint(_first_page, google_key)
                if (
                    _hint
                    and _hint.get("parser_id")
                    and float(_hint.get("confidence") or 0) >= 0.75
                ):
                    print(
                        f"[LayoutCache] Gemini hint → {_hint.get('parser_id')} "
                        f"(conf={_hint.get('confidence')}) — {_hint.get('reason', '')}"
                    )
                    self._layout_source = "gemini_hint"
                    _hint_packed = self._dispatch_dedicated_parser(
                        _hint["parser_id"],
                        all_text,
                        direction,
                        page_map,
                        pages_data,
                        job_dir,
                    )
                    if _hint_packed and _hint_packed.get("items"):
                        _hint_packed["layout_hint"] = _hint
                        return _hint_packed
                    self._layout_source = "detect"
            except Exception as _hint_err:
                print(f"[LayoutCache] classify skipped: {_hint_err}")

            try:
                from llm_extractor import extract_with_gemini
                llm_items, llm_meta = extract_with_gemini(all_text, google_key)
                if _llm_quality_ok(llm_items, all_text):
                    packed = self._pack_result(
                        llm_items, pages_data, direction, "llm_gemini", all_text, page_map, allow_ai=False
                    )
                    packed["metadata"] = llm_meta
                    return packed
                elif llm_items:
                    print(f"[Gemini extractor] returned {len(llm_items)} items but failed quality/grounding — falling back to regex")
            except Exception as _err:
                print(f"[Gemini extractor] failed, trying OpenAI: {_err}")
        # 2. OpenAI GPT-4o-mini — ~£0.001 per invoice
        openai_key = self._get_secret("OPENAI_API_KEY")
        if openai_key:
            try:
                from llm_extractor import extract_with_llm
                llm_items, llm_meta = extract_with_llm(all_text, openai_key)
                if _llm_quality_ok(llm_items, all_text):
                    packed = self._pack_result(
                        llm_items, pages_data, direction, "llm_gpt4o_mini", all_text, page_map, allow_ai=False
                    )
                    packed["metadata"] = llm_meta
                    return packed
                elif llm_items:
                    print(f"[OpenAI extractor] returned {len(llm_items)} items but failed quality/grounding — falling back to regex")
            except Exception as _err:
                print(f"[OpenAI extractor] failed, falling back to regex: {_err}")

        # ── Regex fallback ────────────────────────────────────────────────────
        # Parse items using the proven logic from pdf_extractor.py
        items, format_type = self._parse_line_items_proven(all_text, direction, page_map)

        # Post-process extracted items to remove invoice-level noise and
        # apply lightweight deduplication so different formats don't produce
        # spurious extra rows.
        items = self._finalize_parsed_items(items, all_text)

        # ── Last-resort AI retry ──────────────────────────────────────────────
        # If regex returned nothing but there is substantial OCR text, the format
        # is unrecognised. Retry AI — but still require grounding so we never
        # return invented products/commodity codes that are not on the invoice.
        if not items and len(all_text.strip()) > 800 and not self._should_use_bas_parser(all_text):
            print(f"[Parser] Regex returned 0 items on {len(all_text)} chars — trying AI last-resort")
            for _lr_key, _lr_extractor, _lr_label in [
                (self._get_secret("GOOGLE_API_KEY"), "extract_with_gemini", "llm_gemini_lastresort"),
                (self._get_secret("OPENAI_API_KEY"),  "extract_with_llm",    "llm_gpt4o_lastresort"),
            ]:
                if not _lr_key:
                    continue
                try:
                    from llm_extractor import extract_with_gemini, extract_with_llm
                    _fn = extract_with_gemini if "gemini" in _lr_label else extract_with_llm
                    _lr_items, _lr_meta = _fn(all_text, _lr_key)
                    _lr_items = self._filter_llm_items_to_source_text(_lr_items or [], all_text)
                    if _lr_items and _llm_quality_ok(_lr_items, all_text):
                        print(f"[Parser] Last-resort {_lr_label} recovered {len(_lr_items)} grounded items")
                        packed = self._pack_result(
                            _lr_items, pages_data, direction, _lr_label, all_text, page_map, allow_ai=False
                        )
                        packed["metadata"] = _lr_meta
                        return packed
                except Exception as _lr_err:
                    print(f"[Parser] Last-resort {_lr_label} failed: {_lr_err}")

        extra = None
        if not items and len(all_text.strip()) > 800:
            extra = (
                f"No line items could be extracted from this document "
                f"(format detected: {format_type}, OCR chars: {len(all_text)}). "
                "The invoice layout may be unrecognised. Configure a Gemini or OpenAI "
                "API key to enable AI extraction for unknown formats."
            )
        packed = self._pack_result(
            items, pages_data, direction, format_type, all_text, page_map, extra_warning=extra
        )
        if extra:
            packed["ocr_text_snippet"] = all_text[:2000]
        return packed

    def _coerce_parser_item(self, it: Dict) -> Dict:
        """Normalise LLM `value`/`unit` fields onto the regex item shape."""
        out = dict(it or {})
        if not out.get('total_value') and out.get('value') is not None:
            out['total_value'] = str(out['value'])
        if not out.get('unit_value') and out.get('unit_price') is not None:
            out['unit_value'] = str(out['unit_price'])
        if not out.get('uom') and out.get('unit'):
            out['uom'] = str(out['unit']).upper()
        if not out.get('hs_code') and out.get('commodity_code'):
            out['hs_code'] = out['commodity_code']
        if not out.get('country_of_origin') and out.get('country_origin'):
            out['country_of_origin'] = out['country_origin']
        qty = out.get('quantity')
        if isinstance(qty, float):
            out['quantity'] = str(int(qty)) if qty == int(qty) else str(qty)
        elif qty is not None:
            out['quantity'] = str(qty)
        return out

    def _try_ai_coverage_items(self, all_text: str) -> List[Dict]:
        """One-shot grounded AI extract used only to fill HS codes a layout parser missed."""
        for key_name, label in (("GOOGLE_API_KEY", "gemini"), ("OPENAI_API_KEY", "openai")):
            key = self._get_secret(key_name)
            if not key:
                continue
            try:
                from llm_extractor import extract_with_gemini, extract_with_llm
                fn = extract_with_gemini if label == "gemini" else extract_with_llm
                llm_items, _ = fn(all_text, key)
                grounded = self._filter_llm_items_to_source_text(llm_items or [], all_text)
                return [self._coerce_parser_item(it) for it in grounded]
            except Exception as err:
                print(f"[Coverage] AI {label} failed: {err}")
        return []

    def _pack_result(
        self,
        items: List[Dict],
        pages_data: Dict,
        direction: str,
        format_type: str,
        all_text: str,
        page_map: Dict,
        *,
        allow_ai: bool = True,
        extra_warning: Optional[str] = None,
    ) -> Dict:
        """Post-process, then refuse to silently drop HS codes still visible in the text."""
        try:
            from parse_coverage import (
                cn8 as _cn8,
                amount_gap,
                coverage_warnings,
                extract_cpc_code,
                harvest_amount_gap_rows,
                extract_invoice_number,
                harvest_hs_rows,
                invoice_total_hint,
                item_key,
                items_total,
                merge_overflow_items,
                parse_money,
            )
        except ImportError:
            items = self._postprocess_items(items or [], source_text=all_text or "")
            result = {
                "total_items": len(items),
                "items": items,
                "pages_analyzed": len(pages_data.get("pages", [])),
                "direction": direction,
                "format_type": format_type,
            }
            if extra_warning:
                result["parse_warning"] = extra_warning
            return result

        items = [self._coerce_parser_item(it) for it in (items or [])]
        items = merge_overflow_items(items)
        items = self._postprocess_items(items, source_text=all_text or "")
        pad_to_10 = (direction or "").lower() == "import"
        currency = "GBP" if re.search(r"\bGBP\b", all_text or "") else "USD"
        lines = (all_text or "").split("\n")

        def _pad(code: str) -> str:
            return self._pad_hs_code(code, pad_to_10)

        def _page(line_idx: int) -> int:
            char_pos = sum(len(lines[k]) + 1 for k in range(max(0, min(line_idx, len(lines)))))
            return self._page_at(page_map, char_pos, 1)

        doc_hs, parsed_hs, warnings = coverage_warnings(items, all_text)
        missing = doc_hs - parsed_hs
        if missing:
            print(f"[Coverage] {format_type} missed HS {sorted(missing)} — harvesting rows")
            harvested = harvest_hs_rows(
                lines,
                pad_hs=_pad,
                page_at=_page,
                existing_keys={item_key(it) for it in items},
                currency=currency,
                only_codes=missing,
            )
            items.extend(harvested)
            items = self._postprocess_items(items, source_text=all_text or "")
            doc_hs, parsed_hs, warnings = coverage_warnings(items, all_text)
            missing = doc_hs - parsed_hs

        # Lines do not add up to the invoice total: look for the printed amount that
        # makes up the difference (exactly one place in the document) and recover it.
        gap_amount = amount_gap(items, all_text)
        if gap_amount:
            recovered = harvest_amount_gap_rows(
                lines,
                gap_amount,
                pad_hs=_pad,
                page_at=_page,
                existing_keys={item_key(it) for it in items},
                currency=currency,
            )
            if recovered:
                print(f"[Coverage] {format_type} gap {gap_amount:.2f} matched a printed line — recovered it")
                for rw in recovered:
                    rw["item_number"] = str(len(items) + 1)
                    rw["line_number"] = rw["item_number"]
                    items.append(rw)
                items = self._postprocess_items(items, source_text=all_text or "")
                doc_hs, parsed_hs, warnings = coverage_warnings(items, all_text)
                missing = doc_hs - parsed_hs

        # Dedicated parsers own known layouts for speed, but must not strand
        # incomplete results: if HS codes or money totals are still short, let
        # grounded AI fill the gaps (unless this format explicitly forbids AI).
        total_gap = any("do not match invoice total" in (w or "") for w in warnings)
        need_ai = bool(missing) or total_gap or (not items and len((all_text or "").strip()) > 400)
        if need_ai and allow_ai and not self._should_use_bas_parser(all_text):
            reason = (
                f"missing HS {sorted(missing)}"
                if missing
                else ("line-total gap" if total_gap else "zero items")
            )
            print(f"[Coverage] {format_type} incomplete ({reason}) — trying AI merge")
            existing_totals = {
                f"{float(parse_money(str(it.get('total_value') or it.get('value') or '')) or 0):.2f}"
                for it in items
                if parse_money(str(it.get("total_value") or it.get("value") or ""))
            }
            existing_descs = {
                re.sub(r"\s+", " ", str(it.get("description") or "").lower())[:48]
                for it in items
                if it.get("description")
            }
            added = 0
            for it in self._try_ai_coverage_items(all_text):
                code = _cn8(it.get("commodity_code") or "")
                tot = parse_money(str(it.get("total_value") or it.get("value") or ""))
                tot_key = f"{tot:.2f}" if tot else ""
                desc_key = re.sub(r"\s+", " ", str(it.get("description") or "").lower())[:48]
                fills_missing_hs = bool(code and code in missing)
                fills_total_gap = bool(
                    total_gap
                    and tot_key
                    and tot_key not in existing_totals
                    and desc_key
                    and desc_key not in existing_descs
                )
                fills_empty = (not items) and bool(it.get("description"))
                if not (fills_missing_hs or fills_total_gap or fills_empty):
                    continue
                it["needs_review"] = True
                it.setdefault(
                    "review_notes",
                    "Added by AI coverage pass after the layout parser was incomplete",
                )
                items.append(it)
                if tot_key:
                    existing_totals.add(tot_key)
                if desc_key:
                    existing_descs.add(desc_key)
                added += 1
            if added:
                print(f"[Coverage] AI merge added {added} grounded line(s)")
            items = self._postprocess_items(items, source_text=all_text or "")
            doc_hs, parsed_hs, warnings = coverage_warnings(items, all_text)

        if extra_warning:
            warnings = [extra_warning] + list(warnings)

        inv_no = extract_invoice_number(all_text)
        inv_total = invoice_total_hint(all_text)
        meta: Dict = {}
        try:
            from pdf_extractor import extract_invoice_metadata
            meta = {
                k: v for k, v in (extract_invoice_metadata(all_text) or {}).items() if v
            }
        except Exception:
            meta = {}
        if inv_no:
            meta['invoice_number'] = inv_no
        meta['cpc_code'] = extract_cpc_code(all_text, direction)
        if inv_total and not meta.get('total_invoice_value'):
            meta['total_invoice_value'] = inv_total

        result = {
            "total_items": len(items),
            "items": items,
            "pages_analyzed": len(pages_data.get("pages", [])),
            "direction": direction,
            "format_type": format_type,
            "hs_in_document": sorted(doc_hs),
            "hs_parsed": sorted(parsed_hs),
            "line_total": items_total(items),
            "invoice_number": meta.get('invoice_number') or '',
            "metadata": meta,
        }
        if warnings:
            result["parse_warning"] = " ".join(warnings)
            print(f"[Coverage] {result['parse_warning']}")
        return self._attach_layout_cache(
            result,
            getattr(self, "_current_fingerprint", {}) or {},
            cache_hit=bool(getattr(self, "_layout_cache_hit", False)),
            source=str(getattr(self, "_layout_source", "detect") or "detect"),
        )

    def _get_secret(self, key_name: str) -> Optional[str]:
        """
        Return a secret value from (in priority order):
          1. Streamlit secrets  (st.secrets[key_name])
          2. Environment variable
        Returns None if not configured.
        """
        # Try Streamlit secrets first (works on Streamlit Cloud)
        try:
            import streamlit as st
            key = st.secrets.get(key_name, "")
            if key:
                return key
        except Exception:
            pass
        # Fall back to environment variable (local dev)
        return os.getenv(key_name) or None

    def _postprocess_items(self, items: List[Dict], source_text: str = "") -> List[Dict]:
        """Filter out obvious invoice-level rows (totals/terms/etc.) and dedupe.

        Strategy:
          - Remove items whose description looks like a footer/summary/terms
            (simple token-based blacklist).
          - Remove items that clearly look non-product (delegates to
            `_is_valid_item`).
          - Deduplicate by a stable key: `(commodity_code, quantity, total_value)`
            falling back to normalized description when HS missing.
        """
        if not items:
            return items

        banned_digits = self.bank_account_digit_blacklist(source_text)

        footer_tokens = [
            'total product', 'shipping cost', 'in total', 'terms & conditions',
            'signed by', 'date:', 'currency:', 'method of payment', 'payment term',
            'total invoice', 'invoice total', 'grand total', 'shipping cost',
            'freight charge', 'goods value',
        ]

        kept: List[Dict] = []
        seen_keys = set()

        for it in items:
            desc = (it.get('description') or '').strip()
            desc_l = desc.lower()

            # Drop obvious footer/summary lines
            if any(tok in desc_l for tok in footer_tokens):
                continue

            # Drop short/garbage descriptions
            if not desc or len(re.sub(r'\s+', '', desc)) < 3:
                continue

            # Use existing validator as a conservative guard
            if not self._is_valid_item(desc, it.get('stock_number', ''), it.get('quantity', ''), it.get('total_value', '')):
                continue

            # Build dedupe key — never key on HS/qty/value alone: yacht/package
            # invoices often have several different items in the same package
            # with the same qty+£value (e.g. three £2,500 wardrobe kits under
            # 94039100), and collapsing those under-reports the declaration.
            # Include description + line/item number; keep stock when present
            # so multi-page OCR exact duplicates still drop.
            cc = (it.get('commodity_code') or '').strip()
            qty = str(it.get('quantity') or '').strip()
            tv = str(it.get('total_value') or '').strip()
            sn = (it.get('stock_number') or '').strip()
            ln = str(it.get('line_number') or it.get('item_number') or '').strip()
            desc_key = re.sub(r'\s+', ' ', desc_l)[:60]
            key = (sn, cc, qty, tv, ln, desc_key)
            if key in seen_keys:
                continue
            seen_keys.add(key)

            self._sanitize_item_commodity_code(it, banned_digits=banned_digits)

            from countries import normalize_item_country_fields
            normalize_item_country_fields(it)

            kept.append(it)

        return kept

    @staticmethod
    def bank_account_digit_blacklist(text: str) -> set:
        """Extract 6–10 digit bank account / IBAN tail numbers from remittance text."""
        found = set()
        if not text:
            return found
        for match in re.finditer(
            r'account\s*(?:no\.?|number)?\s*[:#]?\s*(\d{6,10})\b',
            text,
            re.IGNORECASE,
        ):
            found.add(match.group(1))
        for match in re.finditer(
            r'\bIBAN\s*[:#]?\s*[A-Z]{2}\d{2}[A-Z0-9]*?(\d{8})\b',
            text,
            re.IGNORECASE,
        ):
            found.add(match.group(1))
        # Tintometer / HSBC remittance: "GBP: 40-42-18 32871957, USD: 40-12-76 74882967"
        for match in re.finditer(
            r'(?:GBP|USD|EUR)\s*[:;]?\s*(?:\d{2}-\d{2}-\d{2}\s+)?(\d{8})\b',
            text,
            re.IGNORECASE,
        ):
            found.add(match.group(1))
        for match in re.finditer(r'\b\d{2}-\d{2}-\d{2}\s+(\d{8})\b', text):
            found.add(match.group(1))
        return found

    def _sanitize_item_commodity_code(self, item: Dict, banned_digits=None) -> None:
        """Drop commodity codes that are stock numbers, bank accounts, or other non-tariff digits."""
        raw = (item.get('commodity_code') or '').strip()
        if not raw:
            return
        digits = re.sub(r'\D', '', raw)
        if not digits:
            item['commodity_code'] = ''
            return
        if banned_digits and digits in banned_digits:
            item['commodity_code'] = ''
            if 'hs_code' in item:
                item['hs_code'] = ''
            return
        stock = re.sub(r'\D', '', str(item.get('stock_number') or ''))
        if stock and digits == stock:
            item['commodity_code'] = ''
            return
        # Stock/part numbers are usually 5–7 digits; UK export HS is 8 (or 10 import)
        if len(digits) < 8:
            item['commodity_code'] = ''
            return
        if len(digits) > 10:
            digits = digits[:10]
        try:
            chapter = int(digits[:2])
            heading = int(digits[:4])
        except ValueError:
            item['commodity_code'] = ''
            return
        if chapter < 1 or (chapter > 97 and chapter != 99):
            item['commodity_code'] = ''
            return
        # Chapter 70 (glass) ends at heading 7020 — 7021… is never a tariff code
        # (common false positive: UK 8-digit bank account numbers like 70216529).
        if chapter == 70 and heading > 7020:
            item['commodity_code'] = ''
            return

        ctx = ' '.join(
            str(item.get(k) or '')
            for k in ('description', 'raw_text', 'stock_number')
        ).lower()
        if any(
            tok in ctx
            for tok in (
                'account number', 'iban', 'sort code', 'bank information',
                'bank name', 'bank address', 'bic:', 'please remit',
            )
        ):
            item['commodity_code'] = ''
            return

        item['commodity_code'] = digits[:8] if len(digits) >= 8 else digits
        if 'hs_code' in item:
            item['hs_code'] = item['commodity_code']
    
    @staticmethod
    def _is_tintometer_invoice(text: str) -> bool:
        """Tintometer / Lovibond / DTK Water export invoices with dotted HS codes."""
        if not text:
            return False
        lower = text.lower()
        brand = bool(re.search(r'tintometer|lovibond|\bdtk\s*water\b', text, re.I))
        dotted = bool(re.search(r'\b\d{4}\.\d{2}\.\d{4}\b', text))
        cols = (
            'commodity' in lower
            and (
                'product description' in lower
                or 'our product' in lower
                or 'pack line' in lower
            )
        )
        return brand and dotted and cols

    @staticmethod
    def _tintometer_money(token: str) -> str:
        """Normalise ``154,06`` / ``154.06`` to a decimal string."""
        t = (token or '').replace('£', '').replace('$', '').strip()
        if re.match(r'^\d+,\d{2}$', t) or re.match(r'^\d{1,3}(?:\.\d{3})+,\d{2}$', t):
            return t.replace('.', '').replace(',', '.')
        return t.replace(',', '')

    def _parse_tintometer_format(
        self, lines: List[str], direction: str, page_map: Dict
    ) -> List[Dict]:
        """Parse Tintometer/Lovibond rows::

            STOCK  PACK_LINE  3822.90.0000  Description…  EA  1.00  154.06  0.00  154.06  ROW
        """
        pad_to_10 = direction.lower() == "import"
        row_re = re.compile(
            r'^(?P<stock>\d{5,7})\s+(?P<pack>\d{1,3})\s+'
            r'(?P<hs>\d{4}\.\d{2}\.\d{4})\s+'
            r'(?P<desc>.+?)\s+'
            r'(?P<uom>EA|PK|BAG|SET|PCS|BOX|PACK)\s+'
            r'(?P<qty>\d+[.,]\d{2})\s+'
            r'(?P<unit>\d+[.,]\d{2})\s+'
            r'(?P<tax>\d+[.,]\d{2,4})\s+'
            r'(?P<total>\d+[.,]\d{2})'
            # OCR often appends "AS ROW |" / "ROW i" / stamps after the total
            r'(?:\s+(?P<vat>[A-Z]{2,5}))?'
            r'(?:\s.*)?$',
            re.IGNORECASE,
        )
        coo_re = re.compile(
            r'Country\s+of\s+Origin\s*:\s*([A-Z0-9]{2})\b', re.IGNORECASE
        )
        wt_re = re.compile(
            r'Total\s+Net\s+Weight\s+(\d+(?:[.,]\d+)?)', re.IGNORECASE
        )

        stripped = [
            ln.strip()
            for ln in lines
            if (ln or '').strip()
            and not re.match(r'^---\s*PAGE\s+\d+\s*---$', ln or '', re.I)
        ]
        items: List[Dict] = []
        seen = set()
        for i, line in enumerate(stripped):
            m = row_re.match(line)
            if not m:
                continue
            stock = m.group('stock')
            pack = m.group('pack')
            hs_digits = re.sub(r'\D', '', m.group('hs'))
            if hs_digits.startswith('1') and len(hs_digits) < 8:
                continue
            description = re.sub(r'\s+', ' ', m.group('desc')).strip()
            # Drop trailing OCR junk glued to description
            description = re.sub(r'\s+[|/\\]+$', '', description).strip()
            # Soften OCR angle-bracket noise in specs: 0.4(<0.5) → 0.4(~0.5)
            description = description.replace('<', '~').replace('>', '~')

            qty_s = self._tintometer_money(m.group('qty'))
            unit_s = self._tintometer_money(m.group('unit'))
            total_s = self._tintometer_money(m.group('total'))
            if not description or not self._is_valid_item(
                description, stock, qty_s, total_s
            ):
                continue
            try:
                qty_f = float(qty_s)
                qty = str(int(qty_f)) if qty_f == int(qty_f) else qty_s
            except ValueError:
                qty = qty_s
            try:
                unit_f = float(unit_s)
                total_f = float(total_s)
            except ValueError:
                unit_f, total_f = 0.0, 0.0
            # OCR sometimes zeros the unit price but keeps line total (qty × list)
            if total_f > 0 and unit_f <= 0 and qty_f > 0:
                unit_s = f"{total_f / qty_f:.2f}"
            elif total_f <= 0 and unit_f > 0 and qty_f > 0:
                total_s = f"{unit_f * qty_f:.2f}"
                total_f = float(total_s)

            # Look ahead a few lines for COO / weight (printed under each row)
            origin = ''
            net_weight = ''
            for j in range(i + 1, min(i + 6, len(stripped))):
                nxt = stripped[j]
                if row_re.match(nxt):
                    break
                cm = coo_re.search(nxt)
                if cm and not origin:
                    origin = cm.group(1).upper()
                    if origin in ('G8', 'G6', 'C8'):  # OCR of GB / CN
                        origin = 'GB' if origin.startswith('G') else 'CN'
                wm = wt_re.search(nxt)
                if wm and not net_weight:
                    net_weight = self._tintometer_money(wm.group(1))

            hs = self._pad_hs_code(hs_digits, pad_to_10)
            key = (stock, pack, hs, qty, total_s)
            if key in seen:
                continue
            seen.add(key)

            line_pos = sum(len(raw) + 1 for raw in lines[: min(i, len(lines) - 1)])
            items.append({
                "item_number": str(len(items) + 1),
                "line_number": pack,
                "stock_number": stock,
                "description": description,
                "quantity": qty,
                "uom": m.group('uom').upper(),
                "unit_value": unit_s,
                "total_value": total_s if total_f > 0 else total_s,
                "currency": "GBP",
                "vat_code": (m.group('vat') or '').upper(),
                "commodity_code": hs,
                "country_of_origin": origin,
                "net_weight": net_weight,
                "hs_code": hs,
                "pages": [self._page_at(page_map, line_pos, 1)],
                "confidence": 0.9,
                "needs_review": False,
                "raw_text": line[:200],
            })
        return items

    @staticmethod
    def _is_yacht_package_invoice(text: str) -> bool:
        """Package-grouped yacht/shipyard customs invoice (vertical qty/item/HS/£)."""
        if not text:
            return False
        lower = text.lower()
        has_package = bool(re.search(r'\bPackage:\s*\n?\s*\d+', text, re.IGNORECASE))
        has_hs_header = bool(re.search(r'\bHS\s*Code\b', text, re.IGNORECASE))
        has_qty_item = (
            'quantity' in lower and 'item' in lower
            and ('country of' in lower or 'origin' in lower)
        )
        yachtish = bool(re.search(
            r'Commercial Invoice for Shipping|Invoice for Customs Purposes Only|'
            r'M/Y\s+|Pendennis|YSCI\d+|Blue water shipping|shipyard',
            text, re.IGNORECASE,
        ))
        return has_package and has_hs_header and has_qty_item and yachtish

    @staticmethod
    def _is_noc_scientific_packing_list(text: str) -> bool:
        """NOC / research-vessel customs invoice or Excel→PDF shipping list.

        Distinctive headers: ``HS CODE`` + ``Ex Licence`` with either Item/Barcode
        (Laura Bassi style) or ``BOX ID`` (scientist kit packing list).
        """
        if not text:
            return False
        if not re.search(r'\bHS\s*CODE\b', text, re.IGNORECASE):
            return False
        if not re.search(r'\bEx\s*Licence\b', text, re.IGNORECASE):
            return False
        has_item_barcode = (
            re.search(r'\bBarcode\b', text, re.IGNORECASE) is not None
            and re.search(r'\bItem\b', text, re.IGNORECASE) is not None
        )
        has_box_id = re.search(r'\bBOX\s*ID\b', text, re.IGNORECASE) is not None
        has_noc = bool(re.search(
            r'National Oceanography|noc\.ac\.uk|Temporary Export.*Scientific|'
            r'Scientific Equipment|RV\s+LAURA|LAURA BASSI',
            text, re.IGNORECASE | re.DOTALL,
        ))
        return has_item_barcode or has_box_id or has_noc

    @staticmethod
    def _looks_like_goods_description_commodity_table(text: str) -> bool:
        """Vertical/inline table: GOODS DESCRIPTION + COMMODITY + QTY + VALUE."""
        lower = (text or "").lower()
        return (
            "goods description" in lower
            and "commodity" in lower
            and ("value (gbp)" in lower or "value (eur)" in lower or "value (usd)" in lower or "value" in lower)
            and ("qty" in lower or "quantity" in lower)
        )

    @staticmethod
    def _count_bas_style_rows(text: str) -> int:
        """Count description → commodity → qty → value row sequences (BAS layout)."""
        lines = [ln.strip() for ln in (text or "").split("\n") if ln.strip()]
        if not lines:
            return 0
        inline_re = re.compile(r"^(.+?)\s+(\d{6,10})\s+(\d+)\s+([\d,.]+)\s*$")
        skip_prefixes = ("bol:", "dims", "weight", "--- page")
        count = 0
        for i, line in enumerate(lines):
            if any(line.lower().startswith(p) for p in skip_prefixes):
                continue
            if inline_re.match(line) and "goods description" not in line.lower():
                count += 1
                continue
            if i + 3 < len(lines):
                commodity, qty, value = lines[i + 1], lines[i + 2], lines[i + 3]
                if (
                    re.fullmatch(r"\d{6,10}", commodity)
                    and re.fullmatch(r"\d+", qty)
                    and re.fullmatch(r"[\d,.]+", value)
                    and len(line) > 2
                    and "goods description" not in line.lower()
                ):
                    count += 1
        return count

    @classmethod
    def _should_use_bas_parser(cls, text: str) -> bool:
        """True when invoice layout matches BAS / goods-description tables."""
        return (
            cls._is_bas_commercial_invoice(text)
            or cls._looks_like_goods_description_commodity_table(text)
            or cls._count_bas_style_rows(text) >= 15
        )

    @staticmethod
    def _is_bas_commercial_invoice(text: str) -> bool:
        """British Antarctic Survey commercial invoices (BoL-grouped vertical table)."""
        lower = (text or "").lower()
        return (
            "bas.ac.uk" in lower
            or "british antarctic" in lower
            or (
                "goods description" in lower
                and "bol:" in lower
                and ("rrs sir david" in lower or "harwich" in lower or "sda" in lower)
            )
        )

    @staticmethod
    def _filter_llm_items_to_source_text(items: List[Dict], source_text: str) -> List[Dict]:
        """Drop AI rows whose description/SKU is not present in the invoice OCR text.

        Prevents hallucination like inventing 'Tampons'/96190075 or Cisco SKUs that
        never appeared on the document. Commodity codes may be normalised (8 vs 10
        digit), so we ground primarily on description tokens and optional model IDs.
        """
        if not items:
            return []
        hay = re.sub(r"\s+", " ", (source_text or "")).lower()
        hay_compact = re.sub(r"[^a-z0-9]+", "", hay)
        kept: List[Dict] = []
        for it in items:
            desc = str(it.get("description") or "").strip()
            if len(desc) < 3:
                continue
            desc_l = desc.lower()
            # Strip parser annotations like "[Pkg 3] Desktop" before grounding
            desc_l = re.sub(r'^\[pkg\s*\d+\]\s*', '', desc_l).strip()
            # Prefer a distinctive substring of the description
            probe = desc_l
            for piece in re.split(r"[,;/\(\)\[\]]+", desc_l):
                piece = piece.strip()
                if len(piece) >= 8:
                    probe = piece
                    break
            # Short product names (Desktop, Hinges…) — accept whole cleaned desc
            if len(probe) < 8 and len(desc_l) >= 3:
                probe = desc_l
            probe_compact = re.sub(r"[^a-z0-9]+", "", probe)
            sku_match = re.search(r"\b([A-Z0-9][A-Z0-9._-]{4,})\b", desc)
            sku_ok = False
            if sku_match:
                sku = sku_match.group(1).lower()
                sku_ok = sku in hay or re.sub(r"[^a-z0-9]+", "", sku) in hay_compact
            desc_ok = (
                probe in hay
                or probe_compact in hay_compact
                or (len(probe) >= 12 and any(
                    probe[i : i + 12] in hay for i in range(0, max(1, len(probe) - 11), 4)
                ))
            )
            if desc_ok or sku_ok:
                code = re.sub(r"\D", "", str(it.get("commodity_code") or ""))
                if code and len(code) >= 6 and code not in hay_compact and code[:8] not in hay_compact:
                    # Keep description (it's on the invoice) but clear invented HS code
                    it = dict(it)
                    it["commodity_code"] = ""
                    it["needs_review"] = True
                kept.append(it)
            else:
                print(f"[Parser] Dropping ungrounded AI item: {desc[:80]!r}")
        return kept

    def _finalize_parsed_items(self, items: List[Dict], source_text: str) -> List[Dict]:
        """Post-process and drop any row whose description is not on the invoice."""
        items = self._postprocess_items(items)
        if source_text:
            items = self._filter_llm_items_to_source_text(items, source_text)
        return items

    def _parse_line_items_proven(self, text: str, direction: str, page_map: Dict) -> List[Dict]:
        """Use the proven parsing logic with enhanced table detection"""
        items = []
        lines = text.split('\n')
        self._last_table_format = None

        if self._should_use_bas_parser(text):
            items = self._parse_bas_commercial_format(lines, direction, page_map)
            return items, "bas_commercial"

        if self._is_sugatsune_invoice(text):
            items = self._parse_sugatsune_format(lines, direction, page_map)
            return items, "sugatsune"
        
        # First, try to detect if this is a tabular invoice format
        # Look for "HS Codes" column header (might be on its own line in vertical format)
        has_table_format = False
        table_start_idx = -1
        
        for i, line in enumerate(lines):
            # Look for HS/Commodity Code header variants - check broader patterns
            if any(phrase in line for phrase in ['HS Codes', 'HS Code', 'Commodity Code', 'Commodity', '| Code |', 'Product Description']):
                # Check if nearby lines (within 10 lines before) have other table headers
                context_start = max(0, i - 10)
                context_lines = ' '.join(lines[context_start:i+1]).lower()
                if any(keyword in context_lines for keyword in ['item', 'stock', 'product', 'description', 'unit', 'quantity', 'amount', 'line', 'qty', 'pack']):
                    has_table_format = True
                    table_start_idx = i
                    break

        # If we detected table format, use table parsing
        if has_table_format:
            items = self._parse_tabular_format(lines, table_start_idx, direction, page_map)
            # Determine sub-format (vertical vs horizontal) for reporting
            fmt = self._last_table_format or "table"
            return items, fmt
        
        # Otherwise, use the original pattern-based parsing
        return self._parse_pattern_format(lines, direction, page_map), "pattern"
    
    def _parse_tabular_format(self, lines: List[str], table_start: int, direction: str, page_map: Dict) -> List[Dict]:
        """Parse invoices with tabular format - handles both vertical and horizontal layouts"""
        items = []
        pad_to_10 = (direction.lower() == "import")
        
        # Detect if table is vertical (fields on separate lines) or horizontal (all on one row)
        # Check a few lines after header
        is_vertical = False
        for i in range(table_start + 1, min(table_start + 20, len(lines))):
            line = lines[i].strip()
            # Vertical format: line with just a digit "1", followed by lines with just text
            if line.isdigit() and int(line) == 1:
                # Check if next lines are individual fields (not all data on one row)
                if i + 3 < len(lines):
                    # In vertical, next lines should have short individual values
                    # In horizontal, next line would have all data with multiple numbers and HS code at end
                    next_line = lines[i + 1].strip()
                    # If next line doesn't end with 8-digit HS code, likely vertical
                    if not re.search(r'\d{8}\s*$', next_line):
                        is_vertical = True
                break
        
        if is_vertical:
            self._last_table_format = "vertical_table"
            return self._parse_vertical_table(lines, table_start, direction, page_map)
        else:
            self._last_table_format = "horizontal_table"
            return self._parse_horizontal_table(lines, table_start, direction, page_map)
    
    def _parse_vertical_table(self, lines: List[str], table_start: int, direction: str, page_map: Dict) -> List[Dict]:
        """Parse vertical table format where each field is on a separate line"""
        items = []
        pad_to_10 = (direction.lower() == "import")
        seen_descriptions = set()  # Track descriptions to avoid duplicates
        
        # Find where data starts (first line with just a digit after headers)
        data_start = table_start + 1
        for i in range(table_start + 1, len(lines)):
            if lines[i].strip().isdigit() and int(lines[i].strip()) == 1:
                data_start = i
                break
        
        # Detect the stride by finding distance between item numbers.
        # Require the candidate "2" to be followed by a stock number — otherwise a
        # quantity of 2 on item 1 (common on short IKF packing lists) is mistaken
        # for item #2 and stride collapses to ~4, which skips the IKF/CofO path.
        stride = 10  # Default
        for i in range(data_start + 1, min(data_start + 30, len(lines))):
            if lines[i].strip() != '2':
                continue
            if i + 1 < len(lines) and self._is_ikf_stock_number(lines[i + 1]):
                stride = i - data_start
                break

        # Detect sub-format: IKF-style (description+UOM+CofO inline; variable stride)
        # vs ATI-style (stride 10, country ISO at position 2, descriptions elsewhere)
        # vs RS-style (stride 11, inline description, country after description)
        is_ikf_format = False
        is_rs_format = False

        # IKF: "HS Codes" header + 8-digit code immediately before "CofO" in first item.
        # Do not gate on stride — short invoices with qty=2 previously failed that gate.
        scan_end = min(data_start + max(stride, 14) + 4, len(lines))
        for j in range(data_start + 1, scan_end):
            if lines[j].strip() != 'CofO' or j == 0:
                continue
            if re.match(r'^\d{8}$', lines[j - 1].strip()):
                is_ikf_format = True
                break

        if not is_ikf_format and stride == 11:
            # RS format: i+2 should be a description (not a 2-letter country code)
            if data_start + 2 < len(lines):
                field_i2 = lines[data_start + 2].strip()
                if not re.match(r'^[A-Z]{2}$', field_i2) and len(field_i2) > 3:
                    is_rs_format = True

        if is_ikf_format:
            self._last_table_format = "vertical_table_ikf"
            return self._parse_vertical_table_ikf(lines, data_start, stride, direction, page_map, pad_to_10)

        if is_rs_format:
            self._last_table_format = "vertical_table_rs"
            return self._parse_vertical_table_rs(lines, data_start, stride, direction, page_map, pad_to_10)
        
        # ATI format: item#, stock, country, hs_code, coc, qty, unit_price, amount, unit_wt, line_wt (10 lines)
        i = data_start
        current_page = 1  # Track which page we're on
        while i < len(lines):
            line = lines[i].strip()

            # Track page separators injected by parse_job_items
            m_page = re.match(r'^---\s*PAGE\s*(\d+)\s*---', line)
            if m_page:
                current_page = int(m_page.group(1))
                i += 1
                continue

            # Check if this is an item number (starts a new item)
            if not line.isdigit():
                i += 1
                continue
            
            item_num = line
            
            # Need at least stride-1 more lines for item data
            if i + stride - 1 >= len(lines):
                break
            
            # Extract fields based on ATI format:
            # i+0: item number, i+1: stock, i+2: country, i+3: hs_code, i+4: coc
            # i+5: quantity, i+6: unit_price, i+7: amount, i+8: unit_weight, i+9: line_weight
            
            # Handle stock numbers that wrap to multiple lines
            # Valid country codes are 2-letter ISO codes (CN, UK, DE, US, etc.)
            valid_countries = {'CN', 'UK', 'GB', 'DE', 'US', 'JP', 'KR', 'TW', 'IT', 'FR', 'ES', 
                              'NL', 'BE', 'PL', 'SE', 'CZ', 'AT', 'DK', 'HU', 'IN', 'MX', 'CA',
                              'AU', 'SG', 'HK', 'MY', 'TH', 'VN', 'CH', 'IE', 'PT', 'NO', 'FI'}
            
            # Scan from i+1 to find the country code (stock may wrap to multiple lines)
            stock_parts = []
            offset = 0
            country_pos = -1
            for j in range(i + 1, min(i + 6, len(lines))):  # Stock can be up to 4 lines
                field = lines[j].strip().upper()
                if field in valid_countries:
                    country_pos = j
                    break
                stock_parts.append(lines[j].strip())
            
            if country_pos == -1:
                # No valid country found — try alternate simple vertical layout
                # where fields follow as: desc (possibly multi-line), hs_code, unit_price, qty, unit, total
                alt_ok = False
                desc_alt = ''
                hs_code_alt = ''
                unit_value_alt = ''
                quantity_alt = ''
                total_value_alt = ''

                # Search ahead for an HS-code-like line and treat preceding lines as description
                for j in range(i + 1, min(i + 8, len(lines))):
                    if re.match(r'^\d{6,10}$', lines[j].strip()):
                        hs_code_alt = lines[j].strip()
                        desc_alt = ' '.join(ln.strip() for ln in lines[i+1:j]).strip()
                        # unit price likely at j+1, qty at j+2, total maybe at j+4
                        unit_value_alt = self._parse_monetary_value(lines[j+1].strip()) if j+1 < len(lines) else ''
                        qty_raw_alt = lines[j+2].strip() if j+2 < len(lines) else ''
                        try:
                            quantity_alt = str(int(float(qty_raw_alt.replace(',', '')))) if qty_raw_alt else ''
                        except Exception:
                            quantity_alt = qty_raw_alt
                        total_value_alt = self._parse_monetary_value(lines[j+4].strip()) if j+4 < len(lines) else ''

                        # Basic validation of HS and quantity
                        if re.match(r'^\d{6,10}$', hs_code_alt):
                            try:
                                qv = float(quantity_alt.replace(',', '.')) if quantity_alt else 0
                                if 0 < qv <= 100000:
                                    alt_ok = True
                            except Exception:
                                alt_ok = False
                        break

                if alt_ok:
                    hs_code = hs_code_alt
                    stock_no = ''
                    country = ''
                    coc = ''
                    quantity = quantity_alt
                    unit_value = unit_value_alt
                    total_value = total_value_alt
                    description = desc_alt
                    coo = ''

                    # Basic sanity checks: non-empty description and valid item
                    if not description or len(description.strip()) < 4:
                        i += stride
                        continue

                    # Filter out obvious footer/summary lines used as items
                    footer_tokens = ['total product', 'shipping cost', 'in total', 'terms & conditions', 'signed by', 'date:']
                    if any(tok in description.lower() for tok in footer_tokens):
                        i += stride
                        continue

                    # Pad HS code
                    hs_code = self._pad_hs_code(hs_code, pad_to_10)

                    confidence = 0.5
                    if quantity and quantity != '1':
                        confidence += 0.1
                    if total_value:
                        confidence += 0.1

                    # Validate item using existing comprehensive checks
                    if not self._is_valid_item(description, stock_no, quantity, total_value):
                        i += stride
                        continue

                    items.append({
                        "stock_number": stock_no,
                        "description": description,
                        "quantity": quantity,
                        "uom": "EA",
                        "unit_value": unit_value,
                        "total_value": total_value,
                        "currency": "GBP",
                        "commodity_code": hs_code,
                        "country_of_origin": coo,
                        "unit_weight": "",
                        "net_weight": "",
                        "pages": [current_page],
                        "_page": current_page,
                        "confidence": round(confidence, 2),
                        "needs_review": confidence < 0.7,
                        "raw_text": f"{item_num} {description} {hs_code}"
                    })
                    i += stride
                    continue
                else:
                    # Alternate layout not detected; skip this candidate
                    i += stride
                    continue
            
            offset = country_pos - (i + 2)  # How many extra lines for stock
            # If country is at position i+1, there's no stock number
            if country_pos == i + 1:
                stock_no = ""
            else:
                stock_no = ' '.join(stock_parts) if stock_parts else ""
            
            country = lines[country_pos].strip().upper()
            hs_code = lines[country_pos + 1].strip()
            coc = lines[country_pos + 2].strip()  # Certificate of Conformity
            
            # Parse quantity - always integer, commas are thousands separators (1,000 = 1000)
            quantity_raw = lines[country_pos + 3].strip().replace(',', '')
            try:
                quantity = str(int(float(quantity_raw)))  # Convert to int, handles "1.0" -> "1"
            except ValueError:
                quantity = quantity_raw
            
            # Parse monetary values - handle both European (comma=decimal) and UK (comma=thousands) formats
            unit_value = self._parse_monetary_value(lines[country_pos + 4].strip())
            total_value = self._parse_monetary_value(lines[country_pos + 5].strip())
            
            # Weights use dot as decimal
            unit_weight = lines[country_pos + 6].strip().replace(',', '.')
            net_weight = lines[country_pos + 7].strip().replace(',', '.')
            
            # Use stock number as description (descriptions are in separate section)
            description = stock_no
            
            # Country of origin from the country field
            coo = self._country_to_iso(country)
            
            # Check for footer markers
            item_text = (stock_no + ' ' + hs_code).lower()
            if any(marker in item_text for marker in ['bank details:', 'please remit to:', 'total invoice value:', 'grand total:', 'payment terms', 'account number', 'product information']):
                break
            
            # VALIDATION 1: HS code must be 6-10 digits
            if not re.match(r'^\d{6,10}$', hs_code):
                i += stride + offset
                continue
            
            # VALIDATION 2: Quantity should be numeric and reasonable
            try:
                qty_val = float(quantity.replace(',', '.'))
                if qty_val <= 0 or qty_val > 100000:
                    i += stride + offset
                    continue
            except ValueError:
                i += stride + offset
                continue
            
            # Pad HS code to proper length
            hs_code = self._pad_hs_code(hs_code, pad_to_10)
            
            # Calculate confidence
            confidence = 0.6  # Base for structured format
            if quantity and quantity != "1":
                confidence += 0.1
            if total_value:
                confidence += 0.1
            if coo:
                confidence += 0.1
            if net_weight:
                confidence += 0.1
            
            items.append({
                "stock_number": stock_no,
                "description": description,
                "quantity": quantity,
                "uom": "EA",  # Default, could parse from COC field
                "unit_value": unit_value,
                "total_value": total_value,
                "currency": "GBP",
                "commodity_code": hs_code,
                "country_of_origin": coo,
                "unit_weight": unit_weight,
                "net_weight": net_weight,
                "pages": [current_page],
                "_page": current_page,
                "confidence": round(confidence, 2),
                "needs_review": confidence < 0.7,
                "raw_text": f"{item_num} {stock_no}"
            })
            
            # Move to next item (add offset if stock wrapped to extra line)
            i += stride + offset
        
        # Match descriptions from PRODUCT INFORMATION LIST sections
        items = self._match_product_info_descriptions(lines, items)
        
        return items
    
    def _is_ikf_stock_number(self, line: str) -> bool:
        s = (line or '').strip()
        if not s or len(s) < 3 or ' ' in s:
            return False
        # Short codes ("BS23") are valid stock numbers when they carry a digit;
        # plain short words ("Set", "Kit") in descriptions are not.
        if len(s) < 5 and not re.search(r'\d', s):
            return False
        return bool(re.match(r'^[A-Za-z0-9][A-Za-z0-9\-]*$', s))

    def _is_ikf_uom_line(self, line: str) -> bool:
        return (line or '').strip().upper() in _IKF_UOM_TOKENS

    def _is_ikf_quantity_line(self, line: str) -> bool:
        s = (line or '').strip().replace(' ', '').replace(',', '.')
        if not s or not re.match(r'^[\d.]+$', s):
            return False
        try:
            v = float(s)
            return 0 < v <= 100000
        except ValueError:
            return False

    def _is_ikf_junk_line(self, line: str) -> bool:
        low = (line or '').strip().lower()
        if not low:
            return True
        if low == 'cofo':
            return True
        if re.match(r'^page\s+\d+\s+of\s+\d+', low):
            return True
        if low.startswith('--- page'):
            return True
        if low == 'invoice' or 'product information' in low:
            return True
        return any(m in low for m in _IKF_FOOTER_MARKERS)

    def _find_ikf_hs_index(self, lines: List[str], start: int, limit: int = 14) -> int:
        """HS code is the 8-digit line immediately before 'CofO' in IKF layout."""
        end = min(start + limit, len(lines))
        for j in range(start, end):
            if lines[j].strip() != 'CofO' or j <= start:
                continue
            prev = lines[j - 1].strip()
            if re.match(r'^\d{8}$', prev):
                return j - 1
        # Fallback: last 8-digit line in window before first CofO
        last_eight = -1
        for j in range(start, end):
            if lines[j].strip() == 'CofO':
                return last_eight
            if re.match(r'^\d{8}$', lines[j].strip()):
                last_eight = j
        return last_eight

    def _parse_ikf_country_after_hs(
        self, lines: List[str], hs_idx: int, item_num_int: int
    ) -> Tuple[str, int]:
        """Return (ISO country, index after country block)."""
        j = hs_idx + 1
        while j < len(lines):
            token = lines[j].strip()
            if token == 'CofO' and j + 1 < len(lines):
                country_line = lines[j + 1].strip()
                # Next item number often appears where country would be (e.g. item 39 → "40")
                if country_line.isdigit():
                    if int(country_line) == item_num_int + 1:
                        return '', j + 1
                    return '', j + 2
                return normalize_country_iso(country_line), j + 2
            if token.isdigit() and int(token) == item_num_int + 1:
                break
            if self._is_ikf_junk_line(token):
                return '', j + 1
            j += 1
        return '', j

    def _find_next_ikf_item_index(
        self, lines: List[str], start: int, expected_num: int
    ) -> int:
        target = str(expected_num)
        for j in range(start, len(lines)):
            if lines[j].strip() != target:
                continue
            if j + 1 < len(lines) and self._is_ikf_stock_number(lines[j + 1]):
                return j
        return start

    def _parse_vertical_table_ikf(self, lines: List[str], data_start: int, stride: int,
                                   direction: str, page_map: Dict, pad_to_10: bool) -> List[Dict]:
        """Parse IKF/RS Components vertical format (variable stride).

        Typical layout: item#, stock, description[, description…], UOM, qty, unit price,
        amount, unit weight, line weight, HS code, CofO, country name.
        """
        items = []
        i = data_start
        current_page = 1

        while i < len(lines):
            line = lines[i].strip()

            m_page = re.match(r'^---\s*PAGE\s*(\d+)\s*---', line)
            if m_page:
                current_page = int(m_page.group(1))
                i += 1
                continue

            if line == 'CofO':
                i += 2
                continue

            if self._is_ikf_junk_line(line):
                i += 1
                continue

            if not line.isdigit() or int(line) > 9999:
                i += 1
                continue

            item_num = line
            try:
                item_num_int = int(item_num)
                expected_next = item_num_int + 1
            except ValueError:
                i += 1
                continue

            if i + 6 >= len(lines):
                break

            stock_no = lines[i + 1].strip()
            if not self._is_ikf_stock_number(stock_no):
                i += 1
                continue

            j = i + 2
            desc_parts: List[str] = []
            while j < len(lines):
                token = lines[j].strip()
                if self._is_ikf_junk_line(token):
                    break
                if token == 'CofO':
                    break
                if (
                    token.isdigit()
                    and int(token) == expected_next
                    and j + 1 < len(lines)
                    and self._is_ikf_stock_number(lines[j + 1])
                ):
                    break
                if self._is_ikf_uom_line(token) and j + 1 < len(lines) and self._is_ikf_quantity_line(lines[j + 1]):
                    break
                desc_parts.append(token)
                j += 1

            if j >= len(lines) or not self._is_ikf_uom_line(lines[j]):
                i += 1
                continue

            uom = lines[j].strip()
            quantity_raw = lines[j + 1].strip()
            try:
                quantity = str(int(float(quantity_raw.replace(' ', '').replace(',', '.'))))
            except ValueError:
                quantity = quantity_raw.replace(' ', '')

            if j + 6 >= len(lines):
                break

            unit_value = self._parse_monetary_value(lines[j + 2].strip())
            total_value = self._parse_monetary_value(lines[j + 3].strip())
            unit_weight = lines[j + 4].strip().replace(',', '.')
            net_weight = lines[j + 5].strip().replace(',', '.')

            hs_idx = self._find_ikf_hs_index(lines, j + 6)
            if hs_idx < 0:
                i += 1
                continue

            hs_code = lines[hs_idx].strip()
            country_iso, after_country = self._parse_ikf_country_after_hs(
                lines, hs_idx, item_num_int
            )

            combined_text = (stock_no + ' ' + ' '.join(desc_parts) + ' ' + hs_code).lower()
            if any(m in combined_text for m in _IKF_FOOTER_MARKERS):
                break

            try:
                qty_val = float(quantity.replace(',', '.'))
                if qty_val <= 0 or qty_val > 100000:
                    i = after_country
                    continue
            except ValueError:
                i = after_country
                continue

            description = ' '.join(desc_parts).strip()
            hs_code = self._pad_hs_code(hs_code, pad_to_10)

            confidence = 0.7
            if total_value:
                confidence += 0.1
            if country_iso:
                confidence += 0.1
            if net_weight:
                confidence += 0.1

            items.append({
                "item_number": item_num,
                "stock_number": stock_no,
                "description": description,
                "quantity": quantity,
                "uom": uom if uom else "EA",
                "unit_value": unit_value,
                "total_value": total_value,
                "currency": "GBP",
                "commodity_code": hs_code,
                "country_of_origin": country_iso,
                "unit_weight": unit_weight,
                "net_weight": net_weight,
                "pages": [current_page],
                "_page": current_page,
                "confidence": round(min(confidence, 1.0), 2),
                "needs_review": False,
                "raw_text": f"{item_num} {stock_no} {description}"
            })

            next_i = self._find_next_ikf_item_index(lines, after_country, expected_next)
            i = next_i if next_i > i else after_country + 1

        return items

    def _parse_vertical_table_rs(self, lines: List[str], data_start: int, stride: int,
                                   direction: str, page_map: Dict, pad_to_10: bool) -> List[Dict]:
        """Parse RS Components vertical format with inline descriptions.
        
        Layout per item (stride typically 11):
          +0: item number
          +1: stock number
          +2: description (inline, not in separate section)
          +3: country_of_origin (2-letter code)
          +4: HS code (8 digits)
          +5: UOM/quantity combo (e.g. "1 OF 1", "1 BAG OF 5")
          +6: quantity (numeric)
          +7: unit price
          +8: amount (total value)
          +9: unit weight
          +10: line weight (net weight)
        """
        items = []
        i = data_start
        current_page = 1
        
        while i < len(lines):
            line = lines[i].strip()
            
            # Track page separators
            m_page = re.match(r'^---\s*PAGE\s*(\d+)\s*---', line)
            if m_page:
                current_page = int(m_page.group(1))
                i += 1
                continue
            
            # Skip non-item-number lines
            if not line.isdigit():
                i += 1
                continue
            
            # Verify this is a real item by checking if next line is a stock number
            # Stock numbers are digit strings (6+ digits) or alphanumeric codes like YT-2039
            stock_candidate = lines[i + 1].strip() if i + 1 < len(lines) else ''
            if not stock_candidate or len(stock_candidate) < 5 or ' ' in stock_candidate:
                i += 1
                continue
            if not re.match(r'^[A-Za-z0-9][A-Za-z0-9\-]*$', stock_candidate):
                i += 1
                continue
            
            item_num = line
            
            # Need at least stride-1 more lines for item data
            if i + stride - 1 >= len(lines):
                break
            
            # Extract fields for RS format (item, stock, description, country, hs_code, ...)
            stock_no = lines[i + 1].strip()
            description = lines[i + 2].strip()
            country_code = lines[i + 3].strip().upper()
            hs_code_raw = lines[i + 4].strip()
            
            # Extract leading digits only (HS code may be followed by UOM on same line)
            # Examples: "40082110", "40082110 1 MREEL OF 10", "85176200"
            hs_match = re.match(r'^(\d{6,10})', hs_code_raw)
            if not hs_match:
                i += stride
                continue
            
            hs_code = hs_match.group(1)
            
            # Reject codes starting with "1"
            if hs_code.startswith('1'):
                i += stride
                continue
            
            # Detect if HS code and UOM are on the same line (shifts quantity position down by 1)
            # Pattern: "40082110 1 MREEL OF 10" or "85176200" 
            hs_has_uom = len(hs_code_raw) > len(hs_code) + 1  # Has text after HS code
            qty_offset = 5 if hs_has_uom else 6  # Adjust based on whether UOM is on HS line
            
            # Parse quantity from line i+qty_offset
            quantity_raw = lines[i + qty_offset].strip().replace(',', '')
            try:
                quantity = str(int(float(quantity_raw)))
            except ValueError:
                i += stride
                continue
            
            # Validate quantity
            try:
                qty_val = float(quantity)
                if qty_val <= 0 or qty_val > 100000:
                    i += stride
                    continue
            except ValueError:
                i += stride
                continue
            
            # Adjust remaining field offsets based on whether UOM was on HS line
            # If UOM is on HS line, quantity moves up by 1, so all other fields shift up
            offset_adjust = qty_offset - 6  # Will be -1 if HS has UOM, 0 otherwise
            
            # Parse monetary values (unit price, total value)
            unit_price_idx = i + 7 + offset_adjust
            total_value_idx = i + 8 + offset_adjust
            unit_weight_idx = i + 9 + offset_adjust
            net_weight_idx = i + 10 + offset_adjust
            
            unit_value = self._parse_monetary_value(lines[unit_price_idx].strip()) if unit_price_idx < len(lines) else ''
            total_value = self._parse_monetary_value(lines[total_value_idx].strip()) if total_value_idx < len(lines) else ''
            
            # Weights
            unit_weight = lines[unit_weight_idx].strip().replace(',', '.') if unit_weight_idx < len(lines) else ''
            net_weight = lines[net_weight_idx].strip().replace(',', '.') if net_weight_idx < len(lines) else ''
            
            # For RS structured format, only check for footer/header lines.
            # HS code, stock number, and quantity are already structurally validated above.
            if not description or len(description.strip()) < 2:
                i += stride
                continue
            combined_text = (stock_no + ' ' + description + ' ' + hs_code).lower()
            if any(m in combined_text for m in ['bank details:', 'please remit', 'total invoice',
                                                 'grand total', 'payment terms', 'account number']):
                break
            
            # Pad HS code to proper length
            hs_code = self._pad_hs_code(hs_code, pad_to_10)
            
            # Calculate confidence
            confidence = 0.8  # Tabular format with inline description is reliable
            if quantity and quantity != "1":
                confidence += 0.05
            if total_value:
                confidence += 0.05
            if country_code and len(country_code) == 2:
                confidence += 0.05
            
            items.append({
                "item_number": item_num,
                "stock_number": stock_no,
                "description": description,
                "quantity": quantity,
                "uom": "EA",  # UOM is embedded in line i+5 but we use EA as default
                "unit_value": unit_value,
                "total_value": total_value,
                "currency": "GBP",
                "commodity_code": hs_code,
                "country_of_origin": country_code,
                "unit_weight": unit_weight,
                "net_weight": net_weight,
                "pages": [current_page],
                "_page": current_page,
                "confidence": round(min(confidence, 1.0), 2),
                "needs_review": False,
                "raw_text": f"{item_num} {stock_no} {description}"
            })
            
            # Find next item dynamically (stride may vary due to line breaks)
            # Search for the next item number (should be item_num + 1)
            next_item_num = str(int(item_num) + 1)
            found_next = False
            
            # Search within expected range (stride +/- 2 lines for variations)
            search_max = i + stride + 3
            for j in range(i + 1, min(search_max, len(lines))):
                if lines[j].strip() == next_item_num:
                    # Verify this is a real item: next line must be a valid stock number
                    nxt = lines[j + 1].strip() if j + 1 < len(lines) else ''
                    if nxt and len(nxt) >= 5 and ' ' not in nxt and re.match(r'^[A-Za-z0-9][A-Za-z0-9\-]*$', nxt):
                        i = j
                        found_next = True
                        break
            
            if not found_next:
                # If exact next item not found, check if we should continue
                # by looking for any item number > current with valid stock number
                for j in range(i + 1, min(i + stride + 5, len(lines))):
                    test_line = lines[j].strip()
                    if test_line.isdigit():
                        try:
                            test_num = int(test_line)
                            if 1 <= test_num <= 99 and test_num > int(item_num):
                                # Verify this is a real item: next line must be a valid stock number
                                nxt2 = lines[j + 1].strip() if j + 1 < len(lines) else ''
                                if nxt2 and len(nxt2) >= 5 and ' ' not in nxt2 and re.match(r'^[A-Za-z0-9][A-Za-z0-9\-]*$', nxt2):
                                    i = j
                                    found_next = True
                                    break
                        except (ValueError, TypeError):
                            pass
                
                if not found_next:
                    i += stride
        
        return items

    def _match_product_info_descriptions(self, lines: List[str], items: List[Dict]) -> List[Dict]:
        """
        Match descriptions from the Product Information section to line items.

        ATI invoices list descriptions GROUPED BY PRODUCT TYPE, not in item order,
        so positional matching is incorrect.  This method uses stock-number fragment
        scoring as the primary strategy:

          1. For every item that has a stock number, score every description by how
             many tokens from the stock number appear inside the description text.
             Assign the best-scoring description (above a confidence threshold) and
             mark it as used.

          2. Remaining items (no stock number, or no confident token match) receive
             the leftover descriptions in document order — a reasonable fallback for
             items whose descriptions can't be disambiguated by stock code alone.

          3. Any item still without a description falls back to its stock number.

        This approach is robust to re-ordering in the Product Info section and does
        not require a hardcoded list of brand names.
        """
        all_descs = self._collect_all_descriptions(lines)  # List[(page_num, text)]
        if not all_descs:
            for item in items:
                stock = (item.get('stock_number') or '').strip()
                item['description'] = stock
            return items

        # --- Rebalance: fix page-overflow descriptions ---------------------------
        # When a description from page N-1 overflows into the Product Information
        # section printed on page N, the description count per page won't match
        # the item count.  Detect this and reassign overflow descriptions by
        # scoring them against items on the short page.
        from collections import Counter as _Ctr
        _desc_pg_cnt: Dict[int, int] = dict(_Ctr(pg for pg, _ in all_descs))
        _item_pg_cnt: Dict[int, int] = dict(_Ctr(it.get('_page', 1) for it in items))

        all_pages = sorted(set(list(_desc_pg_cnt.keys()) + list(_item_pg_cnt.keys())))
        for pg in all_pages:
            excess = _desc_pg_cnt.get(pg, 0) - _item_pg_cnt.get(pg, 0)
            if excess <= 0:
                continue
            # Check if the previous page is short on descriptions
            prev_pg = pg - 1
            if prev_pg not in _item_pg_cnt:
                continue
            shortage = _item_pg_cnt.get(prev_pg, 0) - _desc_pg_cnt.get(prev_pg, 0)
            if shortage <= 0:
                continue

            moves_needed = min(excess, shortage)
            prev_items = [it for it in items if it.get('_page') == prev_pg]

            # Score each description on this page against items on the previous page
            candidates: List[tuple] = []
            for di, (d_pg, desc) in enumerate(all_descs):
                if d_pg != pg:
                    continue
                best_sc = 0.0
                for it in prev_items:
                    stock = (it.get('stock_number') or '').strip()
                    if not stock:
                        continue
                    sc = self._stock_desc_score(stock, desc)
                    if sc > best_sc:
                        best_sc = sc
                if best_sc > 0:
                    candidates.append((best_sc, di))

            candidates.sort(reverse=True)
            for _, di in candidates[:moves_needed]:
                # Reassign this description to the previous page
                all_descs[di] = (prev_pg, all_descs[di][1])
                _desc_pg_cnt[pg] -= 1
                _desc_pg_cnt[prev_pg] = _desc_pg_cnt.get(prev_pg, 0) + 1

        used = [False] * len(all_descs)

        # --- Pass 1: score-based matching via stock number token overlap ----------
        # Phase A: same-page matches first (preserves per-page description counts)
        for item in items:
            stock = (item.get('stock_number') or '').strip()
            if not stock:
                continue
            item_page = item.get('_page', 1)

            best_idx = -1
            best_score = 0.25  # minimum confidence to accept a match

            for di, (pg, desc) in enumerate(all_descs):
                if used[di] or pg != item_page:
                    continue
                score = self._stock_desc_score(stock, desc)
                if score > best_score:
                    best_score = score
                    best_idx = di

            if best_idx >= 0:
                used[best_idx] = True
                item['description'] = f"{stock} - {all_descs[best_idx][1]}"
                item['_desc_matched'] = True

        # Phase B: cross-page matches for items still unmatched (higher threshold)
        for item in items:
            if item.get('_desc_matched'):
                continue
            stock = (item.get('stock_number') or '').strip()
            if not stock:
                continue

            best_idx = -1
            best_score = 0.49  # higher bar for cross-page to avoid false positives

            for di, (pg, desc) in enumerate(all_descs):
                if used[di]:
                    continue
                score = self._stock_desc_score(stock, desc)
                if score > best_score:
                    best_score = score
                    best_idx = di

            if best_idx >= 0:
                used[best_idx] = True
                item['description'] = f"{stock} - {all_descs[best_idx][1]}"
                item['_desc_matched'] = True

        # --- Pass 2: per-page positional fallback for remaining items ----------
        # Items whose stock codes didn't score-match any description receive
        # leftover descriptions from the SAME PAGE in document order.  Per-page
        # alignment is much better than global because descriptions on each page
        # roughly follow the item order on that page (despite product-type
        # grouping that shuffles some entries).
        remaining_by_page: Dict[int, List[tuple]] = {}
        for i, (pg, d) in enumerate(all_descs):
            if not used[i]:
                remaining_by_page.setdefault(pg, []).append((pg, d))

        unmatched_by_page: Dict[int, List[Dict]] = {}
        for item in items:
            if not item.get('_desc_matched'):
                pg = item.get('_page', 1)
                unmatched_by_page.setdefault(pg, []).append(item)

        for pg in sorted(set(list(remaining_by_page.keys()) + list(unmatched_by_page.keys()))):
            pg_items = unmatched_by_page.get(pg, [])
            pg_descs = remaining_by_page.get(pg, [])
            for item, (_, desc) in zip(pg_items, pg_descs):
                stock = (item.get('stock_number') or '').strip()
                if stock:
                    item['description'] = f"{stock} - {desc}"
                else:
                    item['description'] = desc

        # --- Pass 3: same-page HS-heading description swap -----------------------
        # Before majority correction, detect items whose description doesn't fit
        # their HS heading group and swap with a better-fitting description from
        # an item *on the same page* in a different heading.
        #
        # PAGE RESTRICTION is critical — items on different pages have unrelated
        # descriptions, and cross-page swaps cause regressions.
        #
        # This MUST run before stock-prefix majority correction (Pass 4), because
        # majority correction can overwrite the very description we need to
        # rescue.  E.g. "Hexagon key L-wrench" positionally assigned to a
        # "631415" socket item would be overwritten to "1/4 Socket" by majority
        # vote before we can swap it to the correct HS 8205 item.

        import re as _hs_re

        def _kw_set(text: str) -> set:
            """Extract meaningful lowercase keywords (≥3 chars)."""
            ignore = {'for', 'the', 'and', 'with', 'set', 'type', 'din',
                       'parts', 'series', 'metal', 'diameter', 'overall',
                       'drill', 'bit', 'from', 'that', 'this', 'not'}
            words = _hs_re.findall(r'[a-z]{3,}', text.lower())
            return {w for w in words if w not in ignore}

        def _desc_text(item: Dict) -> str:
            """Return just the description part after 'stock - '."""
            d = item.get('description', '')
            return d.split(' - ', 1)[1] if ' - ' in d else d

        from collections import defaultdict as _dd4

        # Group items by (page, HS heading) so swaps stay within the same page
        page_heading_groups: Dict[tuple, List[int]] = _dd4(list)
        for idx, item in enumerate(items):
            hs = (item.get('commodity_code') or '')[:4]
            pg = item.get('_page', 1)
            if hs:
                page_heading_groups[(pg, hs)].append(idx)

        # Also build a per-page index of ALL items for swap candidate search
        page_items_idx: Dict[int, List[int]] = _dd4(list)
        for idx, item in enumerate(items):
            page_items_idx[item.get('_page', 1)].append(idx)

        swapped: set = set()

        # Process SMALLEST heading groups first — smaller groups are more
        # focused and their swap candidates are more likely to be correct.
        # Large groups (e.g. heading 8204 with 12 socket items) have diverse
        # sibling keywords that can steal descriptions from smaller groups.
        sorted_groups = sorted(page_heading_groups.items(),
                               key=lambda kv: len(kv[1]))

        for (pg, hs), indices in sorted_groups:
            if len(indices) < 2:
                continue

            for idx in indices:
                if idx in swapped:
                    continue
                my_kws = _kw_set(_desc_text(items[idx]))
                # Keywords from OTHER items in the same heading+page group
                sibling_kws = set()
                for other in indices:
                    if other != idx:
                        sibling_kws |= _kw_set(_desc_text(items[other]))
                overlap = len(my_kws & sibling_kws)
                if overlap > 0:
                    continue  # description shares keywords with siblings → OK

                # This item has ZERO keyword overlap with same-heading siblings.
                best_swap = -1
                best_gain = 0
                for oidx in page_items_idx.get(pg, []):
                    if oidx in swapped or oidx in indices:
                        continue
                    other_dtxt_kws = _kw_set(_desc_text(items[oidx]))
                    gain = len(other_dtxt_kws & sibling_kws)
                    if gain < 2:
                        continue

                    # Bidirectional check: only swap if the candidate's
                    # description is ALSO misplaced in its own heading group
                    # (zero overlap with its own siblings).  This prevents
                    # stealing correctly-placed descriptions.
                    o_hs = (items[oidx].get('commodity_code') or '')[:4]
                    o_pg = items[oidx].get('_page', 1)
                    o_group = page_heading_groups.get((o_pg, o_hs), [])
                    if len(o_group) >= 2:
                        o_sibling_kws = set()
                        for sib in o_group:
                            if sib != oidx:
                                o_sibling_kws |= _kw_set(_desc_text(items[sib]))
                        if len(other_dtxt_kws & o_sibling_kws) > 0:
                            continue  # candidate fits its own group → don't steal

                    if gain > best_gain:
                        best_gain = gain
                        best_swap = oidx

                if best_swap >= 0:
                    my_dtxt = _desc_text(items[idx])
                    their_dtxt = _desc_text(items[best_swap])
                    my_stock = (items[idx].get('stock_number') or '').strip()
                    their_stock = (items[best_swap].get('stock_number') or '').strip()
                    items[idx]['description'] = (
                        f"{my_stock} - {their_dtxt}" if my_stock else their_dtxt)
                    items[best_swap]['description'] = (
                        f"{their_stock} - {my_dtxt}" if their_stock else my_dtxt)
                    swapped.add(idx)
                    swapped.add(best_swap)

        # --- Pass 4: stock-prefix majority correction ----------------------------
        # Items sharing the same stock code base (e.g. "631020 12", "631020 13",
        # "631020 14" all share base "631020") almost certainly have identical
        # descriptions.  Use majority vote within each prefix group to correct
        # positional mis-assignments caused by the PDF's two-column extraction.
        from collections import Counter, defaultdict as _dd
        prefix_groups: Dict[str, List[Dict]] = _dd(list)
        for item in items:
            stock = (item.get('stock_number') or '').strip()
            if not stock:
                continue
            # Base = first space-delimited token (e.g. "631020" from "631020 12")
            base = stock.split()[0] if ' ' in stock else stock
            if len(base) >= 4:
                prefix_groups[base].append(item)

        # Build a quick set of pool description texts for orphan-guard below.
        _pool_desc_set: Dict[str, int] = {}
        for _, dtxt in all_descs:
            _pool_desc_set[dtxt] = _pool_desc_set.get(dtxt, 0) + 1

        for base, group in prefix_groups.items():
            if len(group) < 3:
                continue
            # Extract the description part (after "stock - ")
            desc_parts = []
            for it in group:
                d = it.get('description', '')
                desc_parts.append(d.split(' - ', 1)[1] if ' - ' in d else d)
            counts = Counter(desc_parts)
            majority, cnt = counts.most_common(1)[0]
            # Need strict majority (>50%)
            if cnt > len(group) // 2:
                for it in group:
                    d = it.get('description', '')
                    cur = d.split(' - ', 1)[1] if ' - ' in d else d
                    if cur != majority:
                        # Guard: don't overwrite if the current description
                        # exists in the pool and would become an orphan
                        # (i.e. no other item would carry it after overwrite).
                        if cur in _pool_desc_set:
                            # Count how many OTHER items carry this description
                            other_cnt = sum(
                                1 for ot in items
                                if ot is not it and (
                                    (ot.get('description', '').split(' - ', 1)[1]
                                     if ' - ' in ot.get('description', '')
                                     else ot.get('description', ''))
                                    == cur
                                )
                            )
                            if other_cnt == 0:
                                # This item is the only holder of a valid pool
                                # description — keep it to avoid orphaning.
                                continue
                        s = (it.get('stock_number') or '').strip()
                        it['description'] = f"{s} - {majority}" if s else majority

        # --- Pass 5: pool reconciliation ----------------------------------------
        # Majority correction can over-assign popular descriptions.  If a
        # description text appears N times in the original pool but more than N
        # items now carry it, the extras must be wrong.  Reassign the excess
        # items using any "orphaned" descriptions (pool entries that no item
        # currently holds).
        pool_counts: Dict[str, int] = {}
        for _, dtxt in all_descs:
            pool_counts[dtxt] = pool_counts.get(dtxt, 0) + 1

        def _item_desc(it: Dict) -> str:
            d = it.get('description', '')
            return d.split(' - ', 1)[1] if ' - ' in d else d

        item_counts: Dict[str, int] = {}
        for it in items:
            dt = _item_desc(it)
            item_counts[dt] = item_counts.get(dt, 0) + 1

        # Collect orphaned descriptions (in pool but zero items have them)
        orphaned: List[str] = []
        seen_pool: Dict[str, int] = {}
        for _, dtxt in all_descs:
            seen_pool[dtxt] = seen_pool.get(dtxt, 0) + 1
            if item_counts.get(dtxt, 0) == 0:
                # Add one copy per missing assignment
                if seen_pool[dtxt] <= (pool_counts[dtxt] - item_counts.get(dtxt, 0)):
                    orphaned.append(dtxt)
        # Deduplicate: only keep as many copies as needed
        orphaned_counts: Dict[str, int] = {}
        for d in orphaned:
            orphaned_counts[d] = orphaned_counts.get(d, 0) + 1
        orphaned_unique: List[str] = []
        for d in orphaned:
            need = pool_counts.get(d, 0) - item_counts.get(d, 0)
            already = sum(1 for x in orphaned_unique if x == d)
            if need > 0 and already < need:
                orphaned_unique.append(d)
        orphaned = orphaned_unique

        if orphaned:
            # Find over-assigned descriptions
            over_assigned: Dict[str, int] = {}
            for dt, ic in item_counts.items():
                pc = pool_counts.get(dt, 0)
                if ic > pc:
                    over_assigned[dt] = ic - pc

            # Build ALL (orphan, excess-item) pairs with scores, then assign
            # globally in best-match-first order so that substring-recoverable
            # truncations are resolved before weaker matches.
            all_pairs: List[tuple] = []
            for oi, orph_desc in enumerate(orphaned):
                ol = orph_desc.lower()
                for idx, it in enumerate(items):
                    dt = _item_desc(it)
                    if dt not in over_assigned or over_assigned.get(dt, 0) <= 0:
                        continue
                    stock = (it.get('stock_number') or '').strip()
                    score = self._stock_desc_score(stock, orph_desc) if stock else 0.0
                    cur_score = self._stock_desc_score(stock, dt) if stock else 0.0
                    # Text-similarity: check BOTH directions (truncation can
                    # go either way depending on where the " - " split cut).
                    dl = dt.lower()
                    text_bonus = 0.0
                    if len(dt) >= 3 and dl in ol:
                        text_bonus = 1.0          # orphan contains current desc
                    elif len(orph_desc) >= 3 and ol in dl:
                        text_bonus = 1.0          # current desc contains orphan
                    advantage = text_bonus + score - cur_score
                    all_pairs.append((advantage, -cur_score, oi, idx, it))

            all_pairs.sort(reverse=True)
            assigned_orphans: set = set()
            _oa_remaining = dict(over_assigned)  # mutable copy

            for advantage, _, oi, idx, it in all_pairs:
                if oi in assigned_orphans:
                    continue
                dt = _item_desc(it)
                if _oa_remaining.get(dt, 0) <= 0:
                    continue
                # Assign orphan to this item
                old_desc = dt
                stock = (it.get('stock_number') or '').strip()
                it['description'] = (
                    f"{stock} - {orphaned[oi]}" if stock else orphaned[oi])
                _oa_remaining[old_desc] -= 1
                assigned_orphans.add(oi)

        # --- Ensure every item has at least a description (stock number fallback) -
        for item in items:
            if not item.get('description'):
                item['description'] = (item.get('stock_number') or '').strip()
            item.pop('_desc_matched', None)  # clean up internal flag

        return items

    # ------------------------------------------------------------------
    def _collect_all_descriptions(self, lines: List[str]) -> List[tuple]:
        """
        Walk every page section in document order and return the individual
        product descriptions found in the Product Information area.

        Returns a list of (page_num, description_text) tuples so that callers
        can do per-page positional matching.
        """
        all_descriptions: List[tuple] = []

        # Page boundaries: either explicit "Page N of M" lines (from raw pages.json)
        # or the injected "--- PAGE N ---" separators (from parse_job_items).
        page_breaks = [
            i for i, ln in enumerate(lines)
            if re.match(r'^Page \d+ of \d+$', ln.strip())
            or re.match(r'^---\s*PAGE\s*\d+\s*---', ln.strip())
        ]

        for page_idx in range(len(page_breaks)):
            page_start = page_breaks[page_idx]
            page_end = (page_breaks[page_idx + 1]
                        if page_idx + 1 < len(page_breaks) else len(lines))
            page_lines = lines[page_start:page_end]

            # Determine page number from the boundary line
            boundary = page_lines[0].strip()
            m = re.search(r'(\d+)', boundary)
            page_num = int(m.group(1)) if m else (page_idx + 1)

            desc_start = self._find_desc_section_start(page_lines)
            if desc_start is None:
                continue

            # Filter obvious footer / totals lines before splitting
            raw: List[str] = []
            for ln in page_lines[desc_start:]:
                s = ln.strip()
                if not s:
                    continue
                if any(tok in s for tok in
                       ['Invoice Total', 'Bank:', 'Sort code:', 'IBAN:', 'BIC:']):
                    continue
                if re.match(r'^Page \d+ of \d+$', s):
                    continue
                # Skip page-separator markers injected by parse_job_items
                if re.match(r'^---\s*PAGE', s):
                    continue
                # Skip bare currency codes and invoice-total amounts
                if s in ('GBP', 'USD', 'EUR') or re.match(r'^[\d,]+\.\d{2}$', s):
                    continue
                raw.append(ln)   # keep original (trailing spaces matter for wrapping)

            for desc_text in self._split_desc_lines(raw):
                all_descriptions.append((page_num, desc_text))

        return all_descriptions

    def _find_desc_section_start(self, page_lines: List[str]) -> Optional[int]:
        """
        Return the line index (within page_lines) where the description section
        begins, or None if no description section is detected on this page.
        """
        # Explicit header used on the first page of ATI invoices
        for i, line in enumerate(page_lines):
            if 'PRODUCT INFORMATION LIST' in line:
                return i + 1

        # Fallback: find the last line that looks like item-table data, then
        # descriptions start immediately after it.
        valid_countries = {
            'CN', 'UK', 'GB', 'DE', 'US', 'JP', 'KR', 'TW', 'IT', 'FR',
            'ES', 'NL', 'BE', 'PL', 'SE', 'AU', 'SG', 'HK', 'IN', 'MY',
            'TH', 'VN', 'CH', 'IE', 'PT', 'NO', 'FI', 'DK', 'AT', 'HU',
        }
        last_item_line = 0
        for i, line in enumerate(page_lines[1:], 1):
            s = line.strip()
            if not s:
                continue
            if (re.match(r'^\d+(\.\d+)?$', s)
                    or re.match(r'^\d{1,3}(,\d{3})*(\.\d+)?$', s)
                    or s.upper() in valid_countries
                    or re.match(r'^\d+\s+OF\s+\d+$', s, re.IGNORECASE)
                    or re.match(r'^\d{6,10}$', s)
                    or 'Invoice Total' in line
                    or 'IBAN:' in line):
                last_item_line = i

        return last_item_line + 1 if last_item_line > 10 else None

    def _line_is_complete(self, raw_line: str) -> bool:
        """
        Return True when *raw_line* ends a description (the next line is NOT a
        wrapped continuation of it).

        Rules:
          1. No trailing space → the line is naturally complete.
          2. Trailing space + last visible token is all-uppercase, all-digits,
             or ends with only uppercase letters (e.g. "PRESSURE", "32MTR",
             "M/24") → continuation (PDF wrapped a mid-sentence line).
          3. Trailing space + last token is a connector word or bare symbol → continuation.
          4. Otherwise (last token is mixed/lowercase, e.g. "Core", "Sick",
             "Ink", "drive", or "=") → complete (natural end of description).
        """
        stripped = raw_line.rstrip() if raw_line else ''
        if not stripped:
            return True

        # Trailing hyphen (word break across lines, e.g. "to 3-" + "Pin") → continuation
        if stripped.endswith('-'):
            return False

        if raw_line == stripped:
            return True  # no trailing space → complete

        last_tok = stripped.rsplit(None, 1)
        if not last_tok:
            return True
        tok = last_tok[-1]

        # All-uppercase / all-digit / ends-with-uppercase-only token → continuation
        if re.match(r'^[A-Z0-9][A-Z0-9/\-]*$', tok):
            return False

        # Token ending with comma means we're mid-list (e.g. "LOCKING,", "Diameter,") → continuation
        if tok.endswith(','):
            return False

        # Common connector words that appear mid-sentence → continuation
        if tok.lower() in {'x', 'of', 'for', 'and', 'or', 'with',
                            'to', 'a', 'the', 'in', 'on', 'as', 'at'}:
            return False

        # Any other token (mixed case, lowercase, symbol like "=") → complete
        return True

    def _split_desc_lines(self, lines: List[str]) -> List[str]:
        """
        Split a flat list of raw text lines into individual product descriptions.

        Key insight: PDF text extraction preserves trailing whitespace on lines
        that are *wrapped* (i.e. continue onto the next line in the original).
        A line with NO trailing space is a natural end-of-sentence/paragraph.

        Rule:
          • If _line_is_complete(previous line) is False, the current line is a
            continuation → same description.
          • Otherwise the current line starts a new description — UNLESS it
            matches known mid-sentence continuation patterns (generic technical
            spec words that never open a description).
          • Additional split trigger: if the current line's first token is the
            same as the first token of the current description (same product
            code repeated), force a new description regardless of trailing space.
        """
        # Generic continuation-phrase patterns (not invoice-specific brand names).
        # These words/phrases genuinely never begin a stand-alone product description.
        CONTINUATION = re.compile(
            r'^(model\b|measuring\b|case\b|nominal\b|scale\b|range\b|connection\b|'
            r'location\b|accuracy\b|class\b|filling\b|window\b|dial\b|standard\b|'
            r'color\b|manufacturer\b|mark\b|safety\b|capillaries\b|thermometers\b|'
            r'for type\b|degree\b|lenght\b|celsius\b|stainless\b|engraved\b|'
            r'sequential\b|aluminium\b|ethernet\b|faceplate\b|modular\b|contact\b|'
            r'blocks\b|round\b|oper\b|lamps\b|travel\b|nitrite\b|thio\b|tfe\b|'
            r'ink ribbon\b|strips\b|asy\b|euro\b|type\s*\)|'
            r'bit\b|overall\b|diameter\b|connectors\b)',
            re.IGNORECASE,
        )

        descriptions: List[str] = []
        current: List[str] = []

        for raw_line in lines:
            s = raw_line.strip()
            if not s:
                continue

            is_new = False
            if current:
                prev_raw = current[-1]

                # If the previous line is "complete" (no mid-sentence wrap),
                # the current line may start a new description.
                if self._line_is_complete(prev_raw):
                    if re.match(r'^[A-Z0-9(]', s) and not CONTINUATION.match(s):
                        is_new = True
                    # Multi-word line starting with lowercase is very likely a
                    # NEW description, not a continuation.  Single lowercase
                    # words ("coated", "point") are true continuations, but
                    # phrases like "wobble fixed extension bar 1/4 dr" clearly
                    # standalone.  Only apply when the previous line has NO
                    # trailing whitespace (unambiguously complete); trailing
                    # space means the PDF indicated wrapping.
                    elif (len(s.split()) >= 4
                          and not CONTINUATION.match(s)
                          and prev_raw == prev_raw.rstrip()):
                        is_new = True

                # Extra trigger: same first token as the description's opening
                # line means a new description starts (e.g. "6491X 16mm…" then
                # "6491X 25mm…" — two different products with the same prefix).
                if not is_new and current:
                    desc_first = current[0].strip().split()[0] if current[0].strip() else ''
                    this_first = s.split()[0] if s else ''
                    if (desc_first and this_first == desc_first
                            and len(desc_first) >= 3
                            and re.match(r'^[A-Z0-9(]', s)
                            and not CONTINUATION.match(s)):
                        is_new = True

            if is_new:
                desc = ' '.join(ln.strip() for ln in current).strip()
                if len(desc) > 3:
                    descriptions.append(desc)
                current = []

            current.append(raw_line)

        if current:
            desc = ' '.join(ln.strip() for ln in current).strip()
            if len(desc) > 3:
                descriptions.append(desc)

        return descriptions

    def _stock_desc_score(self, stock: str, desc: str) -> float:
        """
        Return a confidence score [0, 1] for how well *stock* matches *desc*.

        Strategy:
          • Exact stock number found inside description → 1.0 (certain match).
          • Tokenise the stock number on delimiter characters AND on alpha↔digit
            boundaries.  Track which tokens came from delimiter-splitting (standalone
            tokens like "250" in "706145 250") versus from alpha↔digit splitting
            (sub-parts like "410" from "410A").
          • Pure-alphabetic tokens (≥3 chars) and pure-numeric tokens (≥3 digit
            chars) both contribute to the score.
          • Delimiter-split 3-digit numbers use a STRICT boundary so that "250"
            doesn't falsely match "250V" or "100" doesn't match "0-100 DEGREE"
          • Alpha-digit-split 3-digit numbers use a LOOSE boundary so that "410"
            (from "410A") correctly matches "410A Series" in a description.
          • Long numbers (≥4 digit chars) use simple substring matching.
        """
        if not stock or not desc:
            return 0.0

        desc_up = desc.upper()

        # Exact inclusion → perfect score
        if stock.upper() in desc_up:
            return 1.0

        # Build two token sets, tracking source:
        #   delim_toks  – tokens from splitting on whitespace / - / \ , 
        #   adi_toks    – sub-tokens created by alpha↔digit boundary splitting
        delim_toks: set = set()
        adi_toks: set = set()
        for part in re.split(r'[\s\-/\\,]', stock):
            if part:
                delim_toks.add(part)
                subs = re.split(r'(?<=[A-Za-z])(?=\d)|(?<=\d)(?=[A-Za-z])', part)
                for sub in subs:
                    if sub and sub != part:
                        adi_toks.add(sub)

        all_toks = delim_toks | adi_toks

        # Classify tokens for scoring
        alpha_toks = [t for t in all_toks if re.match(r'^[A-Za-z]{3,}$', t)]

        num_long   = [t for t in all_toks
                      if re.match(r'^\d[\d.]*$', t)
                      and sum(c.isdigit() for c in t) >= 4]

        # 3-digit numerics from delimiter split: USE STRICT BOUNDARY
        #   "250" should not match "250V", "100" should not match "0-100 DEGREE"
        num_short_strict = [t for t in delim_toks
                            if re.match(r'^\d[\d.]*$', t)
                            and sum(c.isdigit() for c in t) == 3]

        # 3-digit numerics from alpha-digit split: USE LOOSE BOUNDARY
        #   "410" (from "410A") should still match "410A Series" in a description
        num_short_loose  = [t for t in adi_toks - delim_toks
                            if re.match(r'^\d[\d.]*$', t)
                            and sum(c.isdigit() for c in t) == 3]

        total = (len(alpha_toks) + len(num_long)
                 + len(num_short_strict) + len(num_short_loose))
        if total == 0:
            return 0.0

        hits = 0
        for t in alpha_toks:
            if t.upper() in desc_up:
                hits += 1
        for t in num_long:
            if t in desc:
                hits += 1
        for t in num_short_strict:
            # Strict: not preceded by digit/minus, not followed by alphanumeric
            # Prevents "250" matching "250V" and "100" matching "0-100 DEGREE"
            if re.search(r'(?<![0-9\-])' + re.escape(t) + r'(?![a-zA-Z0-9])', desc):
                hits += 1
        for t in num_short_loose:
            # Loose: only require no adjacent digits
            # Allows "410" (from "410A") to match "BETA 410A Series"
            if re.search(r'(?<!\d)' + re.escape(t) + r'(?!\d)', desc):
                hits += 1

        return hits / total
    
    def _is_valid_item(self, description: str, stock_no: str = "", quantity: str = "", total_value: str = "") -> bool:
        """
        Comprehensive validation to determine if extracted data represents a real item.
        Returns True only if this looks like a genuine product line item.
        """
        
        # Rule 1: Must have a description
        if not description or len(description.strip()) < 3:
            return False
        
        desc_lower = description.lower()
        
        # Rule 2: HARD REJECT - Description IS just a count indicator "(X items)"
        # Use a full-string match so that valid product descriptions like
        # "I-SOF1001173 (3 items)" or "HLCN-M8-A4 (9 items)" are not rejected —
        # the "(N items)" there indicates a multi-pack qty, not a summary row.
        if re.match(r'^\s*\(\d+\s+items?\)\s*$', description, re.IGNORECASE):
            return False
        
        # Rule 3: HARD REJECT - Contains summary/header keywords
        reject_keywords = [
            'rohs compliant',
            'net weight:',
            'shipping marks',
            'container number',
            'no. and kind',
            'bank details',
            'goods value',
            'freight',
            'invoice total',
            'case number',
            'rumber and wo',  # OCR for "Number and Wo"
            'paressens',  # OCR artifacts from packing lists
        ]
        
        if any(keyword in desc_lower for keyword in reject_keywords):
            return False
        
        # Rule 4: HARD REJECT - Table column headers
        header_patterns = [
            r'description.*quantity',
            r'quantity.*unit\s*price',
            r'unit\s*price.*amount',
            r'item.*description.*qty',
            r'^tem\s+description',  # OCR error for "Item Description"
        ]
        
        if any(re.search(pattern, desc_lower) for pattern in header_patterns):
            return False
        
        # Rule 5: HARD REJECT - Starts with asterisks/special chars
        if re.match(r'^[\*\-=]{2,}', description.strip()):
            return False
        
        # Rule 6: Check stock number for keywords (summaries often have text in stock field)
        if stock_no:
            stock_reject = ['rohs', 'compliant', 'net weight', 'shipping', 'marks', 'container', 'tem description']
            if any(word in stock_no.lower() for word in stock_reject):
                return False
        
        # Rule 7: Description must have actual letters (not all symbols/numbers)
        letter_count = len(re.findall(r'[a-zA-Z]', description))
        if letter_count < 3:
            return False
        
        # Rule 8: Description shouldn't be mostly punctuation
        punct_count = len(re.findall(r'[^\w\s]', description))
        if punct_count > len(description) * 0.4:  # More than 40% punctuation
            return False
        
        # Rule 9: If quantity provided, must be reasonable (accept European 1,00)
        if quantity:
            try:
                q_raw = str(quantity).strip()
                if re.match(r'^\d+,\d{1,4}$', q_raw):
                    q_raw = q_raw.replace(',', '.')
                else:
                    q_raw = q_raw.replace(',', '')
                qty = float(q_raw)
                if qty <= 0 or qty > 100000:
                    return False
            except (ValueError, TypeError):
                return False
        
        # Rule 10: Description shouldn't be all caps abbreviations (likely headers)
        # BUT: Accept technical specifications with mixed alphanumeric (e.g., "5MM", "240V", "RELAY24VDC")
        # Example REJECT: "ITEM QTY UOM PRICE"
        # Example ACCEPT: "8A DPCO 5MM RT RELAY24VDC" (technical spec)
        # Example ACCEPT: "HAND PAD 7447 PRO 20 PADS" (has numeric product tokens)
        # Example ACCEPT: "NYLON-INSULATED TWIN CORD" (has hyphenated compound word)
        words = description.split()
        if len(words) >= 3:
            # Extract only pure alphabetic words
            alpha_words = [w for w in words if w.isalpha()]
            # Check if there are any alphanumeric techspec words (contain both letters and digits)
            has_techspec = any(any(c.isdigit() for c in w) and any(c.isalpha() for c in w) for w in words)
            # Check if any word contains a digit or non-alpha punctuation — indicates product content
            has_product_indicator = any(
                any(c.isdigit() for c in w) or any(c in '-./\\' for c in w)
                for w in words
            )

            if alpha_words and not has_techspec and not has_product_indicator:
                # Pure text with no product indicators — apply strict header check
                all_caps_short = all(w.isupper() and len(w) <= 5 for w in alpha_words)
                # Allow if any word (including non-alpha) is >= 5 chars
                has_normal_word = any(len(w) >= 5 for w in words)
                if all_caps_short and not has_normal_word:
                    return False
            elif alpha_words and has_techspec:
                # Technical specification (mixed alphanumeric) — only reject if very short
                # E.g., "8A DPCO 5MM RT" has technical tokens, so accept it
                # Only reject if shortest description or obviously a header pattern
                total_letters = sum(len(re.findall(r'[a-zA-Z]', w)) for w in words)
                if total_letters < 5:
                    return False
        
        # Rule 11: HARD REJECT - Looks like just a part/item number (mostly digits with few letters)
        # Example: "2065470" or "3993135" without meaningful description
        if len(description) <= 15:
            digit_count = len(re.findall(r'\d', description))
            if digit_count > len(description) * 0.6:  # More than 60% digits
                return False
        
        return True
    
    def _parse_horizontal_table(self, lines: List[str], table_start: int, direction: str, page_map: Dict) -> List[Dict]:
        """Parse horizontal table format where all fields are on one row"""
        items = []
        pad_to_10 = (direction.lower() == "import")
        self._seen_items = set()  # Track unique items to avoid duplicates
        
        # Process lines after header - look for rows with item data
        # Tinto format: STOCK_CODE LINE_NUM HS_CODE DESCRIPTION UOM QTY UNIT_PRICE TOTAL CURRENCY
        # E.g.: "134420 1 3822.90.0000 RCMSi Certification Lq'd (Conf) PK 1.00 140.84 0.00 140.84 ROW"
        
        for i in range(table_start + 1, len(lines)):
            line = lines[i].strip()

            if not line:
                continue

            # Item lines may start with either the STOCK_CODE or an item number
            # followed by STOCK_CODE. Support both formats.
            parts = line.split()
            stock_no = None
            line_num = None

            if len(parts) >= 2 and parts[0].isdigit() and re.match(r'^\d{4,7}$', parts[1]):
                # Format: ITEM_NUM STOCK_CODE ...
                line_num = parts[0]
                stock_no = parts[1]
                rest_parts = parts[2:]
            elif re.match(r'^\d{4,7}$', parts[0]):
                # Format: STOCK_CODE ...
                stock_no = parts[0]
                # line number may be next or absent
                line_num = parts[1] if len(parts) > 1 and parts[1].isdigit() else ''
                rest_parts = parts[2:] if line_num else parts[1:]
            else:
                # not a candidate row
                continue

            # candidate parsing
            
            # Find HS code token inside rest_parts (accept contiguous digits or dotted formats)
            # HS code is typically 8 digits like 85444290, 85366990, etc.
            # May be preceded by a 2-letter COO code (e.g., VN, CN, CZ, AT, DE)
            hs_idx = -1
            hs_code_raw = None
            coo_idx = -1
            
            for idx, p in enumerate(rest_parts[:12]):  # Look further ahead
                token = p.strip().replace('.', '').replace(',', '')
                if re.match(r'^\d{6,10}$', token):
                    # Found HS code - check if preceded by COO code
                    hs_idx = idx
                    hs_code_raw = p.strip()
                    # Check if previous token is a 2-letter country code
                    if idx > 0:
                        prev = rest_parts[idx - 1].strip()
                        if re.match(r'^[A-Z]{2}$', prev):
                            # Previous token is a country code - skip it from description
                            coo_idx = idx - 1
                    break

            if hs_idx == -1:
                # No HS token in this candidate row; skip
                continue

            # Description goes up to (but not including) the country code if present, else up to HS code
            desc_end = coo_idx if coo_idx != -1 else hs_idx
            description = ' '.join(rest_parts[:desc_end]).strip()
            after_idx = hs_idx + 1
            
            # Country of origin from the token we identified (or empty)
            coo = rest_parts[coo_idx].strip() if coo_idx != -1 else ""
            
            # Normalize HS code (remove dots/commas)
            hs_code = hs_code_raw.replace('.', '').replace(',', '')
            
            # Reject codes starting with "1"
            if hs_code.startswith('1'):
                continue
            
            # Tokens after HS code may contain unit/qty/prices in various orders.
            tokens_after = rest_parts[after_idx:]

            # Lovibond/DTK ("Tinto") format has HS code BEFORE the description:
            #   STOCK_CODE  PACK_LINE  HS_CODE  DESCRIPTION...  UOM  QTY  PRICE  TAX  TOTAL  VAT
            # When this happens desc_end==hs_idx==0 so description is empty.
            # Recover by scanning tokens_after for the UOM; everything before it is description.
            _uom_re = re.compile(
                r'^(EA|BAG|SET|PK|PCS|UNIT|KG|REEL|EACH|ITEM|PACK|FA|BOX|CASE|MREEL)$',
                re.IGNORECASE
            )
            _tinto_fmt = False  # True when HS code precedes description (Lovibond/DTK style)
            if not description:
                uom_pos = next(
                    (t_idx for t_idx, t in enumerate(tokens_after) if _uom_re.match(t)), -1
                )
                if uom_pos > 0:
                    description = ' '.join(tokens_after[:uom_pos]).strip()
                    uom = tokens_after[uom_pos].upper()
                    tokens_after = tokens_after[uom_pos + 1:]
                    _tinto_fmt = True
                elif uom_pos == 0:
                    uom = tokens_after[0].upper()
                    tokens_after = tokens_after[1:]
                    _tinto_fmt = True
                else:
                    uom = "EA"
            else:
                # UOM: first token that looks like a unit descriptor
                uom = "EA"
                for t in tokens_after[:6]:
                    if re.match(r'^(EA|BAG|SET|PK|PCS|UNIT|KG|REEL|EACH|ITEM|PACK|FA|BOX|CASE|MREEL|BAG)$', t, re.IGNORECASE):
                        uom = t.upper()
                        break

            # Extract numeric-looking tokens for qty and prices (with positions)
            num_tokens = []  # list of (idx_in_tokens_after, type, value)
            for idx, t in enumerate(tokens_after):
                # normalize common money formatting (incl. European 154,06)
                t_raw = t.replace('$', '').replace('US$', '').replace('£', '').strip()
                if re.match(r'^\d+,\d{2}$', t_raw) or re.match(
                    r'^\d{1,3}(?:\.\d{3})+,\d{2}$', t_raw
                ):
                    t_clean = t_raw.replace('.', '').replace(',', '.')
                else:
                    t_clean = t_raw.replace(',', '')
                if re.match(r'^\d+$', t_clean):
                    num_tokens.append((idx, 'int', t_clean))
                elif re.match(r'^\d+\.\d{1,4}$', t_clean):
                    num_tokens.append((idx, 'float', t_clean))

            quantity = ""
            unit_value = ""
            total_value = ""
            # quantity: prefer integer token NOT immediately preceded by 'OF' (common pack marker)
            qty_candidate = None
            for idx, typ, val in num_tokens:
                if typ == 'int':
                    prev_tok = tokens_after[idx-1].lower() if idx-1 >= 0 else ''
                    if prev_tok != 'of' and prev_tok != 'mreel' and prev_tok != 'pack' and prev_tok != 'bag':
                        try:
                            qv = int(val)
                            if 0 < qv <= 100000:
                                qty_candidate = str(qv)
                                break
                        except Exception:
                            continue
            if not qty_candidate and num_tokens:
                # fallback to last integer token
                ints = [val for idx, typ, val in num_tokens if typ == 'int']
                if ints:
                    qty_candidate = ints[-1]
            # Lovibond/Tinto format: qty is expressed as a float (e.g. 1.00, 20.00).
            # The first round float is the qty; remove it so prices extract correctly.
            if not qty_candidate and _tinto_fmt:
                for f_idx, (idx, typ, val) in enumerate(num_tokens):
                    if typ == 'float':
                        try:
                            fv = float(val)
                            if fv == int(fv) and 0 < int(fv) <= 10000:
                                qty_candidate = str(int(fv))
                                num_tokens = num_tokens[:f_idx] + num_tokens[f_idx + 1:]
                                break
                        except Exception:
                            pass
            quantity = qty_candidate or ""

            # unit_value: first float; total_value: last float
            # Using [-1] for total handles formats with a TAX column (0.00) between unit and total.
            floats = [val for idx, typ, val in num_tokens if typ == 'float']
            ints = [val for idx, typ, val in num_tokens if typ == 'int']
            if floats:
                unit_value = floats[0]
                total_value = floats[-1] if len(floats) > 1 else floats[0]
            else:
                # fallback to integers (rare) - use last as total
                if ints:
                    unit_value = ints[0]
                    total_value = ints[-1]

            unit_weight = ''
            net_weight = ''

            # Use validator to reject non-product lines
            if not self._is_valid_item(description, stock_no, quantity, total_value):
                continue
            
            # Get currency and VAT code from line
            # Format: [...prices...] TOTAL_PRICE VAT_CODE
            # The last field is VAT code (ROW, GBP, etc), not currency
            # Currency is typically indicated elsewhere (e.g., £ symbol means GBP)
            currency = "GBP"  # Default to GBP (UK-based company, invoice has £ symbol)
            vat_code = ""
            
            if tokens_after:
                # Last token may be a VAT/currency code (short token)
                vat_code = tokens_after[-1] if len(tokens_after[-1]) <= 3 else ""
            
            # Note: Country of origin already extracted earlier (coo variable set when parsing HS code)
            # No need to search next lines
            
            # Avoid duplicate ITEMS (same line number + stock), not duplicate descriptions
            # Different items can have identical product descriptions (packs of same product)
            item_key = (stock_no, line_num, hs_code)
            if not hasattr(self, '_seen_items'):
                self._seen_items = set()
            
            if item_key in self._seen_items:
                continue
            self._seen_items.add(item_key)
            
            # Pad HS code
            hs_code = self._pad_hs_code(hs_code, pad_to_10)
            
            # Calculate confidence
            confidence = 0.7  # Tabular format is reliable
            if quantity and quantity != "1":
                confidence += 0.1
            if total_value:
                confidence += 0.1
            if description and len(description) > 5:
                confidence += 0.05
            if coo:
                confidence += 0.05
            
            items.append({
                "line_number": line_num,
                "stock_number": stock_no,
                "description": description,
                "quantity": quantity,
                "uom": uom,
                "unit_value": unit_value,
                "total_value": total_value,
                "currency": currency,
                "vat_code": vat_code,
                "commodity_code": hs_code,
                "country_of_origin": coo,
                "unit_weight": unit_weight,
                "net_weight": net_weight,
                "hs_code": hs_code,  # Add explicit hs_code field
                "pages": [self._page_at(page_map, sum(len(l) + 1 for l in lines[:i]), 1)],
                "confidence": round(min(confidence, 1.0), 2),
                "needs_review": confidence < 0.7,
                "raw_text": line[:200]
            })
        
        return items
    
    def _parse_monetary_value(self, value: str) -> str:
        """
        Parse monetary value string (US/UK and European IKF layouts).

        Handles space thousands (4 700,76), comma decimals (137,32), and US commas (1,230.00).
        """
        if not value:
            return value

        s = value.strip().replace(' ', '')

        if ',' in s and '.' in s:
            if s.rfind('.') > s.rfind(','):
                return s.replace(',', '')
            return s.replace('.', '').replace(',', '.')

        if ',' in s:
            parts = s.split(',')
            if len(parts) == 2 and parts[1].isdigit() and len(parts[1]) in (2, 3):
                return f"{parts[0]}.{parts[1]}"
            if len(parts) == 2 and len(parts[1]) == 3 and parts[1].isdigit():
                return s.replace(',', '')
            return s.replace(',', '.')

        return s
    
    def _country_to_iso(self, country: str) -> str:
        """Convert country name or code to ISO 2-letter code"""
        country_map = {
            'CN': 'CN', 'CHINA': 'CN',
            'UK': 'GB', 'UNITED KINGDOM': 'GB', 'GB': 'GB',
            'DE': 'DE', 'GERMANY': 'DE',
            'US': 'US', 'USA': 'US', 'UNITED STATES': 'US',
            'JP': 'JP', 'JAPAN': 'JP',
            'KR': 'KR', 'KOREA': 'KR', 'SOUTH KOREA': 'KR',
            'TW': 'TW', 'TAIWAN': 'TW',
            'IT': 'IT', 'ITALY': 'IT',
            'FR': 'FR', 'FRANCE': 'FR',
            'ES': 'ES', 'SPAIN': 'ES',
            'NL': 'NL', 'NETHERLANDS': 'NL',
            'BE': 'BE', 'BELGIUM': 'BE',
            'PL': 'PL', 'POLAND': 'PL',
            'SE': 'SE', 'SWEDEN': 'SE',
            'CZ': 'CZ', 'CZECH': 'CZ', 'CZECH REPUBLIC': 'CZ',
            'AT': 'AT', 'AUSTRIA': 'AT',
            'DK': 'DK', 'DENMARK': 'DK',
            'HU': 'HU', 'HUNGARY': 'HU',
            'IN': 'IN', 'INDIA': 'IN',
            'MX': 'MX', 'MEXICO': 'MX',
            'CA': 'CA', 'CANADA': 'CA',
            'AU': 'AU', 'AUSTRALIA': 'AU',
            'SG': 'SG', 'SINGAPORE': 'SG',
            'HK': 'HK', 'HONG KONG': 'HK',
            'MY': 'MY', 'MALAYSIA': 'MY',
            'TH': 'TH', 'THAILAND': 'TH',
            'VN': 'VN', 'VIETNAM': 'VN',
        }
        return country_map.get(country.upper(), country)
    
    def _parse_marlow_format(self, lines: List[str], direction: str, page_map: Dict) -> List[Dict]:
        """Parse Marlow Ropes-style commercial invoices.

        Column order:
            Item No. | Description | Qty | UoM | HS Code | Country of Origin |
            Total Item Weight | Unit Price | Total Amount

        Challenges handled:
        - SOR/PSHPT/POR order-reference lines interspersed between items
        - Description cells that visually wrap to the next PDF line
        - Unit price may be a long floating-point that overflows to a
          continuation line (e.g. 4.1899999999999) — we anchor on the
          10-digit HS code and take the last money value as total_value
        - UoM can be "EA" or "M" (metres for lifeline products)
        """
        items: List[Dict] = []
        pad_to_10 = direction.lower() == "import"

        # Item number at line start. OCR on scans often turns S→5 and 0→O
        # (DRS125→DR5125, TAE003→TAEOO3, FAF000→FAFOOO) and random case
        # (Ty4107). Must be case-insensitive or the next SKU is swallowed
        # as a continuation and steals that row's HS/total.
        _item_re = re.compile(r'^([A-Z]{2,4}[A-Z0-9]{3,5})\b', re.IGNORECASE)

        # Lines to skip unconditionally
        _skip_re = re.compile(
            r'^SOR\d'                           # SOR order references
            r'|PSHPT'                           # packed-on / shipment refs (OCR may use O for 0)
            r'|^Page \d+ of'                    # page numbers
            r'|^Exporter:'
            r'|^Commercial Invoice'
            r'|^Our Standard'
            r'|^Item No'                         # column header (Item No. / Item No)
            r'|^VAT No[: ]'
            r'|^UK EORI:'
            r'|^EU EORI:'
            r'|^NI EORI:'
            r'|^FR VAT'
            r'|^Marlow Ropes'
            r'|^Phone:'
            r'|^Web:'
            r'|^Invoice Address'
            r'|^Consignee[: ]'
            r'|^MARLOW ROPES'
            r'|^Suite \d'
            r'|^Plymouth'
            r'|^Massachusetts'
            r'|^USA\s*$'
            r'|^GW:'
            r'|^Shipping Terms'
            r'|^Signed'
            r'|^Account No'
            r'|^Invoice No'
            r'|^Invoice Date'
            r'|^Payment Terms'
            r'|^Barclays Bank'
            r'|^Worcester'
            r'|^WR\d'
            r'|^Great Britain'
            r'|^Tax Exclusive'
            r'|^VAT Amount'
            r'|^Total (USD|GBP)'
            r'|^Comments'
            r'|^Marlow Ropes USD'
            r'|---\s*PAGE',
            re.IGNORECASE,
        )

        _hs_re = re.compile(r'\b(\d{8,10})\b')
        _money_re = re.compile(r'([\d]+[.,]\d{2})')
        _ocr_row_re = re.compile(
            r'(?P<sku>[A-Z]{2,4}[A-Z0-9]{3,5})\b.+'
            r'\s\|?\s*(?P<qty>\d+)\s*\|?\s*(?P<uom>EA|M|PC|PCS)\s*\|?\s*'
            r'(?P<hs>\d{8,10})'
            r'(?:\s*\|?\s*(?P<coo>[A-Z]{2}))?',
            re.IGNORECASE,
        )
        joined_source = '\n'.join(lines)
        currency = 'GBP' if re.search(r'\bGBP\b', joined_source) else 'USD'

        def _is_commodity_hs(code: str) -> bool:
            if not code or not code.isdigit() or len(code) not in (8, 10):
                return False
            chapter = int(code[:2])
            if chapter < 1 or chapter > 97:
                return False
            # VAT / phone / EORI fragments that OCR presents as 8–10 digits
            if code.startswith('377109') or code.startswith('13234444'):
                return False
            return True

        def _build_item(item_no: str, buf_lines: List[str], line_idx: int) -> Optional[Dict]:
            all_text = ' '.join(buf_lines)
            hs_m = None
            for m in _hs_re.finditer(all_text):
                if _is_commodity_hs(m.group(1)):
                    hs_m = m
                    break
            if not hs_m:
                return None

            hs_code_raw = hs_m.group(1)
            before_hs = all_text[:hs_m.start()].strip()
            after_hs = all_text[hs_m.end():].strip()

            # before_hs: "DESCRIPTION... QTY UOM" (OCR may leave table pipes)
            btokens = [t for t in before_hs.split() if t not in ('|', '||', '¦')]
            uom, qty, desc_end = "EA", "1", len(btokens)
            for j in range(len(btokens) - 1, max(-1, len(btokens) - 6), -1):
                t = btokens[j].upper()
                if t in ('EA', 'M', 'PC', 'PCS'):
                    uom = t
                    desc_end = j
                    if j > 0 and re.match(r'^\d+(?:\.\d+)?$', btokens[j - 1]):
                        qty = btokens[j - 1]
                        desc_end = j - 1
                    break
            description = ' '.join(btokens[:desc_end]).strip(' -|~')

            # after_hs: "COO  WEIGHT  [unit_price_possibly_overflowing]  TOTAL"
            atokens = [t for t in after_hs.split() if t not in ('|', '||', '¦')]
            coo, weight = "", ""
            idx = 0
            if idx < len(atokens) and re.match(r'^[A-Z]{2}$', atokens[idx]):
                coo = atokens[idx]
                idx += 1
            if idx < len(atokens) and re.match(r'^[\d.]+$', atokens[idx].replace(',', '')):
                weight = atokens[idx]
                idx += 1

            # Remaining tokens may include long float overflow; find money values
            remaining = ' '.join(atokens[idx:])
            money_vals = [
                v.replace(',', '.') if v.count(',') == 1 and '.' not in v else v.replace(',', '')
                for v in _money_re.findall(remaining)
            ]
            total_value = money_vals[-1] if money_vals else ""
            unit_value = money_vals[-2] if len(money_vals) >= 2 else total_value

            hs_code = self._pad_hs_code(hs_code_raw, pad_to_10)
            char_pos = sum(len(lines[k]) + 1 for k in range(line_idx))
            page_num = self._page_at(page_map, char_pos, 1)

            return {
                "line_number": str(len(items) + 1),
                "stock_number": item_no,
                "description": description or item_no,
                "quantity": qty,
                "uom": uom.upper(),
                "unit_value": unit_value,
                "total_value": total_value,
                "currency": currency,
                "commodity_code": hs_code,
                "country_of_origin": coo.upper() if coo else "GB",
                "net_weight": weight,
                "unit_weight": "",
                "hs_code": hs_code,
                "pages": [page_num],
                "confidence": 0.87,
                "needs_review": False,
                "raw_text": all_text[:200],
            }

        pending_no: Optional[str] = None
        pending_lines: List[str] = []
        pending_idx: int = 0
        flushed_idxs = set()

        def _flush():
            nonlocal pending_no, pending_lines
            if pending_no:
                it = _build_item(pending_no, pending_lines, pending_idx)
                if it:
                    items.append(it)
                    flushed_idxs.add(pending_idx)
            pending_no = None
            pending_lines = []

        for i, raw_line in enumerate(lines):
            line = raw_line.strip().lstrip('~-_|• ')
            if not line:
                continue

            if _skip_re.search(line):
                # A SOR/header line acts as a natural item boundary
                _flush()
                continue

            item_m = _item_re.match(line)
            if item_m:
                pending_has_hs = any(
                    _is_commodity_hs(m.group(1))
                    for buf in pending_lines
                    for m in _hs_re.finditer(buf)
                )
                try:
                    from parse_coverage import is_table_overflow_line as _is_overflow
                    overflow = _is_overflow(line, previous_has_hs=pending_has_hs)
                except ImportError:
                    overflow = pending_has_hs and not any(
                        _is_commodity_hs(m.group(1)) for m in _hs_re.finditer(line)
                    )
                if pending_no and overflow:
                    pending_lines.append(line)
                    continue
                _flush()
                pending_no = item_m.group(1).upper()
                pending_lines = [line[item_m.end():].strip()]
                pending_idx = i
            elif pending_no:
                # Continuation: description overflow or numeric overflow
                pending_lines.append(line)

        _flush()

        def _sku_key(sku: str) -> str:
            return (sku or '').upper().replace('O', '0')

        def _item_key(it: dict) -> tuple:
            try:
                tot = f"{float(it.get('total_value') or 0):.2f}"
            except (TypeError, ValueError):
                tot = str(it.get('total_value') or '')
            return (
                _sku_key(it.get('stock_number') or ''),
                (it.get('commodity_code') or '')[:8],
                str(it.get('quantity') or ''),
                tot,
            )

        # OCR fallback: grid-stripped scans still put SKU … qty UoM HS [COO] on one line
        seen = {_item_key(it) for it in items}
        for i, raw_line in enumerate(lines):
            if i in flushed_idxs:
                continue
            line = raw_line.strip().lstrip('~-_|• ')
            if not line or _skip_re.search(line):
                continue
            m = _ocr_row_re.search(line)
            if not m or not _is_commodity_hs(m.group('hs')):
                continue
            sku = m.group('sku').upper()
            hs_code = self._pad_hs_code(m.group('hs'), pad_to_10)
            qty = m.group('qty')
            desc = line[:m.start('qty')].replace(m.group('sku'), '', 1).strip(' -|~')
            tail = line[m.end():]
            money_vals = [
                v.replace(',', '.') if v.count(',') == 1 and '.' not in v else v.replace(',', '')
                for v in _money_re.findall(tail)
            ]
            total_value = money_vals[-1] if money_vals else ''
            unit_value = money_vals[-2] if len(money_vals) >= 2 else total_value
            coo = (m.group('coo') or 'GB').upper()
            cand = {
                "line_number": str(len(items) + 1),
                "stock_number": sku,
                "description": desc or sku,
                "quantity": qty,
                "uom": m.group('uom').upper(),
                "unit_value": unit_value,
                "total_value": total_value,
                "currency": currency,
                "commodity_code": hs_code,
                "country_of_origin": coo,
                "net_weight": "",
                "unit_weight": "",
                "hs_code": hs_code,
                "pages": [self._page_at(page_map, sum(len(lines[k]) + 1 for k in range(i)), 1)],
                "confidence": 0.8,
                "needs_review": False,
                "raw_text": line[:200],
            }
            key = _item_key(cand)
            if key in seen:
                continue
            items.append(cand)
            seen.add(key)

        return items

    def _parse_solarlux_format(self, lines: List[str], direction: str, page_map: Dict) -> List[Dict]:
        """Parse Solarlux-style invoices with 'Article no.' and 'Comm. code' columns.

        Column layout:
            Article no. | Description | Quantity | Unit price EUR |
            Total price EUR | Net weight (kg) | Comm. code | Country of origin

        PyMuPDF typically outputs each table row on one line:
            56-702-1269-900 Version 2022 // brochure 12.00 ST 56.43 / 12 56.43 11.52 49111090 DE *

        The unit price column uses a "total/n" fraction (e.g. 56.43 / 12) which
        is skipped; unit value is derived as total ÷ quantity instead.

        Multi-line descriptions produce plain continuation lines after the data
        line — those are appended to the previous item's description when the
        tail (numeric columns) was already found on the main line.
        """
        items: List[Dict] = []
        pad_to_10 = direction.lower() == "import"

        # Article number at start of line: starts with digits, 2–4 hyphen-digit groups
        # e.g. 56-702-1269-900, 3-1250-1002-001, 15-0-1135-900
        _art_re = re.compile(r'^\s*(\d+(?:-\d+){2,4})\b')

        # Numeric tail: QTY  UOM  PRICE/N  TOTAL  WEIGHT  HS_CODE  COO
        # UOM is a whitelist to guard against partial matches inside descriptions
        # that contain numbers (e.g. "4,8 x 12,0").
        _tail_re = re.compile(
            r'(\d+[.,]\d{1,4})\s*'            # qty   e.g. 12.00, 0.90  (\s* allows no-space before UOM)
            r'(ST|m|pc|pcs?|ea|stk)\s+'       # UOM   Stück / metre / piece
            r'[\d.,]+(?:\s*/\s*[\d.,]+)?\s+'  # unit-price fraction — "690.34/1" or merged "690.3471"
            r'([\d.,]+)\s+'                   # total price EUR
            r'([\d.,]+)\s+'                   # net weight kg
            r'(\d{8,10})\s+'                  # Comm. code (8-digit HS)
            r'([A-Z]{2})',                     # Country of origin
            re.IGNORECASE,
        )

        # Lines to skip unconditionally
        _skip_re = re.compile(
            r'^\s*\d+\s*\(\d+\)\s*$'          # section headers: "1  (1)", "1  (2)"
            r'|^\s*Article\s+no'              # column header row
            r'|^\s*Total\s+gross'             # totals row
            r'|^---\s*PAGE',                  # page-break markers inserted by parser
            re.IGNORECASE,
        )

        pending_art: Optional[str] = None
        pending_desc: List[str] = []
        pending_line_idx: int = 0

        def _emit(article: str, desc: str, tail_m, raw: str, line_i: int) -> None:
            qty_s, uom, total_s, weight_s, hs_raw, coo = tail_m.groups()
            qty_s = qty_s.replace(',', '.')
            total_s = total_s.replace(',', '')
            weight_s = weight_s.replace(',', '')
            hs_code = hs_raw.replace('.', '').replace(',', '')

            try:
                qty_f = float(qty_s)
                # Remove unnecessary trailing zeros: 12.00 → "12", 0.80 → "0.8"
                quantity = str(int(qty_f)) if qty_f == int(qty_f) else str(qty_f)
            except Exception:
                quantity = qty_s

            try:
                qty_for_unit = float(quantity) if quantity and float(quantity) != 0 else 1.0
                unit_v = str(round(float(total_s) / qty_for_unit, 4))
            except Exception:
                unit_v = total_s

            hs_code = self._pad_hs_code(hs_code, pad_to_10)

            # Approximate page lookup via cumulative character offset
            char_pos = sum(len(lines[k]) + 1 for k in range(line_i))
            page_num = self._page_at(page_map, char_pos, 1)

            items.append({
                "line_number": str(len(items) + 1),
                "stock_number": article,
                "description": desc or article,
                "quantity": quantity,
                "uom": uom.upper(),
                "unit_value": unit_v,
                "total_value": total_s,
                "currency": "EUR",
                "commodity_code": hs_code,
                "country_of_origin": coo.upper(),
                "net_weight": weight_s,
                "unit_weight": "",
                "hs_code": hs_code,
                "pages": [page_num],
                "confidence": 0.88,
                "needs_review": False,
                "raw_text": raw[:200],
            })

        for i, raw_line in enumerate(lines):
            line = raw_line.strip()
            if not line or _skip_re.search(line):
                continue

            art_m = _art_re.match(line)
            if art_m:
                article = art_m.group(1)
                rest = line[art_m.end():].strip()

                tail_m = _tail_re.search(rest)
                if tail_m:
                    # All data on one line — emit immediately
                    desc = rest[:tail_m.start()].strip()
                    _emit(article, desc, tail_m, line, i)
                    pending_art = None
                    pending_desc = []
                else:
                    # Article + (partial) description; tail arrives on later line(s)
                    pending_art = article
                    pending_desc = [rest] if rest else []
                    pending_line_idx = i

            elif pending_art:
                # No new article — look for tail on this continuation line
                tail_m = _tail_re.search(line)
                if tail_m:
                    prefix = line[:tail_m.start()].strip()
                    if prefix:
                        pending_desc.append(prefix)
                    desc = ' '.join(d for d in pending_desc if d).strip()
                    raw = ' '.join(filter(None, pending_desc)) + ' ' + line
                    _emit(pending_art, desc, tail_m, raw, pending_line_idx)
                    pending_art = None
                    pending_desc = []
                else:
                    # More description continuation
                    pending_desc.append(line)

        return items

    def _parse_arrow_export_format(self, lines: List[str], direction: str, page_map: Dict) -> List[Dict]:
        """Parse Arrow Export-style invoices where HS codes appear as (cc:XXXXXXXXXX).

        Two layouts are handled depending on how PyMuPDF extracts the column-based table:

        Layout A — columns interleaved (INV00017249 style):
            TOTAL_PRICE  (standalone line before the item number)
            N.           (item number alone on its own line)
            UNIT_PRICE   (standalone line after the item number)
            Description line(s) | (cc:XXXXXXXXXX) | UOM | QTY

        Layout B — row-per-item (INV00017252 style):
            N. QTY UOM Description... UNIT_PRICE TOTAL_PRICE
            (cc:XXXXXXXXXX) and/or extra description may overflow to next line(s)

        Detection: text contains (cc:\\d{8,10}) anywhere.
        """
        items: List[Dict] = []
        pad_to_10 = direction.lower() == "import"

        # Detect currency from header block
        currency = "GBP"
        for line in lines[:40]:
            l = line.strip()
            if "British Pound" in l or l == "GBP":
                currency = "GBP"
                break
            if "USD" in l or "US Dollar" in l:
                currency = "USD"
                break
            if "EUR" in l or "Euro" in l:
                currency = "EUR"
                break

        # ── Layout detection ──────────────────────────────────────────────────
        # Layout A: item number appears alone on its own line ("1.", "2.", ...)
        # Layout B: item number starts the row ("1. 2.00 Nos Description 9.17 917.00")
        _standalone_re = re.compile(r'^\d{1,3}\.$')
        _inline_re = re.compile(
            r'^\s*(\d{1,3})\.\s+'
            r'(\d+\.?\d*)\s+'
            r'(Nos|Pack|Each|Set|Kit|Pcs?|EA|Box|Roll)\s+'
            r'(.+?)\s+'
            r'([\d,]+\.\d{2})\s+'
            r'([\d,]+\.\d{2})\s*$',
            re.IGNORECASE,
        )

        standalone_indices = [i for i, raw in enumerate(lines) if _standalone_re.match(raw.strip())]
        inline_indices     = [i for i, raw in enumerate(lines) if _inline_re.match(raw.strip())]

        # Prefer inline layout if it has more candidates — some PDFs produce both
        # (e.g. a standalone "1." on a page number vs real inline item rows).
        # Also fall back to inline if standalone produces no usable items.
        use_inline = len(inline_indices) >= len(standalone_indices) and inline_indices

        # Two-number price pair pattern used for Layout C within-block prices
        _price_pair_re = re.compile(r'([\d,]+\.\d{2})\s+([\d,]+\.\d{2})')

        if standalone_indices and not use_inline:
            # ── Layout A / C: item number alone on its own line ───────────────
            # Layout A (INV00017249): total price is a standalone line immediately
            #   BEFORE the item number; unit price is the line AFTER; block idx+2.
            # Layout C (INV00017252): no price before item; prices appear as a
            #   "UNIT  TOTAL" pair on one line WITHIN the block; block starts idx+1.
            #
            # Group HS headers: "Parts (cc:8418999099)" can sit above several
            # numbered lines that share that code (INV00017388). Carry ONLY
            # group-header (cc:) forward — never the previous line item's code
            # (that wrongly assigned washi-tape HS to crayons across a page break).
            _group_hs_pre = re.compile(
                r'^(?:parts?|goods?|items?|products?|accessories|hardware|spares?)?\s*$',
                re.IGNORECASE,
            )
            _arrow_skip_line = re.compile(
                r'^(?:'
                r'We hereby|and that the goods|Signed\s*:|for\s+ARROW|'
                r'EORI\s+No|VAT\s+Registration|'
                r'INV\d+|Page\s+\d+\s+of|Arrow Export|Unit\s+\d+|Test Valley|'
                r'Test Lane|Nursling|Southampton|SO\d{2}|SOURCE|Date:|British Pound|'
                r'Currency:|Invoice No|Consignee|Method Shipment|Payment Terms|'
                r'Bankers\s*:|HSBC Bank|Dorset|Flight No|Mawb\s*:|Description Of Product|'
                r'Total Price$|Item$|Unit Price$|Qty$|Sent$|Unit$|'
                r't:\s*\+|f:\s*\+|e:\s*|www\.|Tel:|30 Days from|Air Freight$|Page:|'
                r'\d{1,2}\s+of\s+\d{1,2}$|Gemma |c/o |Maison |Victoria|Seychelles|'
                r'Pool & Patel|'
                r'\d{1,2}\s+[A-Z]{3}\s+20\d{2}$|'  # invoice date "19 NOV 2026"
                r'\d{3}-\d{8}$'  # MAWB "235-77355633"
                r')',
                re.IGNORECASE,
            )
            last_group_hs = ""
            for k, idx in enumerate(standalone_indices):
                look_from = standalone_indices[k - 1] + 1 if k > 0 else 0
                for j in range(look_from, idx):
                    raw_j = lines[j].strip()
                    gm = re.search(r'\(cc:(\d{8,10})\)', raw_j)
                    if not gm:
                        continue
                    pre = raw_j[:gm.start()].strip()
                    if _group_hs_pre.match(pre):
                        last_group_hs = gm.group(1)

                # Try Layout A: standalone total price on line before item number
                total_value = ""
                unit_value = ""
                if idx > 0:
                    prev = lines[idx - 1].strip()
                    if re.match(r'^[\d,]+\.\d{2}$', prev):
                        total_value = prev.replace(",", "")

                # Block boundary:
                # Layout A: exclude the price line sitting before the next item
                # Layout C: no such price line — go all the way to next item number
                if k + 1 < len(standalone_indices):
                    next_idx = standalone_indices[k + 1]
                    end_idx = next_idx - 1 if total_value else next_idx
                else:
                    end_idx = len(lines)

                # Layout A: unit price is the line right after item number (idx+1)
                #           and the rest of the block starts at idx+2
                # Layout C: idx+1 is qty, not unit price — block starts at idx+1
                if total_value and idx + 1 < len(lines):
                    nxt = lines[idx + 1].strip()
                    if re.match(r'^[\d,]+\.\d{1,4}$', nxt):
                        unit_value = nxt.replace(",", "")
                    start_of_block = idx + 2
                else:
                    start_of_block = idx + 1  # Layout C: idx+1 is qty

                block_lines = [lines[j].strip() for j in range(start_of_block, end_idx) if lines[j].strip()]

                hs_code = ""
                qty = ""
                uom = ""
                desc_parts: List[str] = []

                for bl in block_lines:
                    # Next shipment / order ref starts a new group — stop desc
                    if re.match(r'^[A-Z]{2,}\d{2}-\d{2}-\d+', bl):
                        break
                    # Real end-of-invoice footers — stop. Page "We hereby declare"
                    # footers are skipped below so (cc:) on the next page is kept.
                    if re.match(
                        r'^(Total\s+Ex\s+Works|Total\s+CPT|Packing\s+Spec|Packing\s*/)',
                        bl,
                        re.IGNORECASE,
                    ):
                        break
                    if _arrow_skip_line.match(bl):
                        continue
                    cc_m = re.search(r'\(cc:(\d{8,10})\)', bl)
                    # Only look for price pair in Layout C (total_value still empty)
                    pair_m = _price_pair_re.search(bl) if not total_value else None

                    if cc_m:
                        hs_code = cc_m.group(1)
                        pre = bl[:cc_m.start()].strip()
                        if _group_hs_pre.match(pre):
                            last_group_hs = hs_code
                        desc_text = (bl[:cc_m.start()] + bl[cc_m.end():]).strip()
                        if desc_text:
                            desc_parts.append(desc_text)
                    elif pair_m:
                        # Layout C price pair: "UNIT_PRICE  TOTAL_PRICE"
                        unit_value = pair_m.group(1).replace(",", "")
                        total_value = pair_m.group(2).replace(",", "")
                    elif re.match(r'^(Nos|Pack|Each|Set|Kit|Pcs?|EA|Box|Roll)$', bl, re.IGNORECASE):
                        uom = bl
                    elif re.match(r'^[\d,]+\.?\d*$', bl.replace(",", "")):
                        if not qty:
                            qty = bl.replace(",", "")
                    else:
                        desc_parts.append(bl)
                    # Stop once all four fields are collected — avoids pulling in
                    # footer lines (Total Ex Works, Packing...) as description text
                    if hs_code and total_value and qty and uom:
                        break

                if not hs_code and last_group_hs:
                    hs_code = last_group_hs

                description = " ".join(desc_parts).strip()
                if not description or not hs_code or not total_value:
                    continue

                hs_code = self._pad_hs_code(hs_code, pad_to_10)
                char_pos = sum(len(lines[j]) + 1 for j in range(idx))
                page_num = self._page_at(page_map, char_pos, 1)

                items.append({
                    "line_number": lines[idx].strip().rstrip("."),
                    "stock_number": "",
                    "description": description,
                    "quantity": qty or "1",
                    "uom": uom or "Nos",
                    "unit_value": unit_value,
                    "total_value": total_value,
                    "currency": currency,
                    "commodity_code": hs_code,
                    "country_of_origin": "GB",
                    "net_weight": "",
                    "unit_weight": "",
                    "hs_code": hs_code,
                    "pages": [page_num],
                    "confidence": 0.85,
                    "needs_review": False,
                    "raw_text": " ".join(block_lines)[:200],
                })

            # If Layout A/C produced nothing, fall through to Layout B
            if not items and inline_indices:
                use_inline = True

        if use_inline or (not standalone_indices and inline_indices):
            # ── Layout B: full row on one line "N. QTY UOM desc... unit total" ─
            items = []  # reset in case Layout A partially populated
            for k, idx in enumerate(inline_indices):
                m = _inline_re.match(lines[idx].strip())
                if not m:
                    continue
                item_num_s, qty_s, uom, desc_partial, unit_value_raw, total_value_raw = m.groups()
                total_value = total_value_raw.replace(",", "")
                unit_value  = unit_value_raw.replace(",", "")

                # Continuation lines: extra description and/or (cc:) code
                end_idx = inline_indices[k + 1] if k + 1 < len(inline_indices) else len(lines)
                cont_lines = [lines[j].strip() for j in range(idx + 1, end_idx) if lines[j].strip()]

                hs_code = ""
                desc_extra: List[str] = []

                # Check if (cc:) is already embedded in the main item line
                cc_m = re.search(r'\(cc:(\d{8,10})\)', desc_partial)
                if cc_m:
                    hs_code = cc_m.group(1)
                    desc_partial = (desc_partial[:cc_m.start()] + desc_partial[cc_m.end():]).strip()

                # Scan continuation lines for (cc:) and extra description text
                for cl in cont_lines:
                    if re.match(r'^(Total|Packing|Signed|We hereby)', cl, re.IGNORECASE):
                        break
                    if not hs_code:
                        cc_m2 = re.search(r'\(cc:(\d{8,10})\)', cl)
                        if cc_m2:
                            hs_code = cc_m2.group(1)
                            before_cc = cl[:cc_m2.start()].strip()
                            if before_cc:
                                desc_extra.append(before_cc)
                            continue
                    desc_extra.append(cl)

                description = (desc_partial + " " + " ".join(desc_extra)).strip()
                if not description or not hs_code or not total_value:
                    continue

                try:
                    qty_f = float(qty_s)
                    quantity = str(int(qty_f)) if qty_f == int(qty_f) else str(qty_f)
                except Exception:
                    quantity = qty_s

                hs_code = self._pad_hs_code(hs_code, pad_to_10)
                char_pos = sum(len(lines[j]) + 1 for j in range(idx))
                page_num = self._page_at(page_map, char_pos, 1)

                items.append({
                    "line_number": item_num_s,
                    "stock_number": "",
                    "description": description,
                    "quantity": quantity,
                    "uom": uom,
                    "unit_value": unit_value,
                    "total_value": total_value,
                    "currency": currency,
                    "commodity_code": hs_code,
                    "country_of_origin": "GB",
                    "net_weight": "",
                    "unit_weight": "",
                    "hs_code": hs_code,
                    "pages": [page_num],
                    "confidence": 0.85,
                    "needs_review": False,
                    "raw_text": (lines[idx].strip() + " " + " ".join(cont_lines))[:200],
                })

        return items

    def _pad_hs_code(self, hs_code: str, pad_to_10: bool) -> str:
        """Normalise HS code length: 8 digits for export, 10 for import.
        Pads short codes up AND truncates over-length codes down."""
        if pad_to_10:
            # Import: normalise to 10 digits
            if len(hs_code) == 6:
                return hs_code + "0000"
            elif len(hs_code) == 7:
                return hs_code + "000"
            elif len(hs_code) == 8:
                return hs_code + "00"
            elif len(hs_code) == 9:
                return hs_code + "0"
        else:
            # Export: normalise to 8 digits
            if len(hs_code) == 6:
                return hs_code + "00"
            elif len(hs_code) == 7:
                return hs_code + "0"
            elif len(hs_code) >= 9:
                # Invoices sometimes carry 10-digit TARIC codes — strip to CN8
                return hs_code[:8]

        return hs_code

    @staticmethod
    def _is_sugatsune_invoice(text: str) -> bool:
        """Sugatsune Kogyo (UK) commercial invoices (drawer runners / hinges etc.)."""
        lower = (text or "").lower()
        if "sugatsune" in lower:
            return True
        return (
            "stock code" in lower
            and "product" in lower
            and "description" in lower
            and bool(re.search(r"\b(china|japan)\b", lower))
            and bool(re.search(r"\b8302\d{4,6}\b", text or ""))
        )

    def _parse_sugatsune_format(self, lines: List[str], direction: str, page_map: Dict) -> List[Dict]:
        """
        Parse Sugatsune invoices.

        Clean PyMuPDF text is vertical per item::
            stock / product / description lines / Country / HScode / qty / £price / Unit / £value

        OCR of scanned pages often puts qty/price/unit/value on the product line,
        with Country + HS still on following lines.
        """
        from countries import normalize_item_country_fields

        pad_to_10 = direction.lower() == "import"
        stripped = [re.sub(r"[\xa0\u200b]", " ", (ln or "")).strip() for ln in lines]
        country_names = {
            "china", "japan", "germany", "taiwan", "italy", "france", "usa",
            "united states", "united kingdom", "uk", "vietnam", "korea",
            "south korea", "india", "thailand", "malaysia", "indonesia",
        }
        uoms = {"pair", "each", "pcs", "pc", "set", "box", "kit"}
        money_re = re.compile(r"£?\s*([\d]+[.,]\d{2})")
        hs_re = re.compile(r"^(\d{8}|\d{10})$")
        # OCR inline: ... 21 £35.93 Pair £754.53
        inline_re = re.compile(
            r"^(?P<desc>.+?)\s+(?P<qty>\d+)\s+£?\s*(?P<price>[\d]+[.,]\d{2})\s+"
            r"(?P<uom>Pair|Each|Pcs?|Set|Box)\s+£?\s*(?P<value>[\d]+[.,]\d{2})\s*$",
            re.IGNORECASE,
        )
        header_tokens = {
            "stock code", "stockcode", "product", "description", "qty", "price",
            "unit", "value", "invoice", "account", "invoice to", "deliver to",
        }

        def _money(s: str) -> str:
            s = (s or "").replace(",", ".")
            # if both . and , handled above; restore thousands if OCR used comma as decimal
            if s.count(".") > 1:
                parts = s.split(".")
                s = "".join(parts[:-1]) + "." + parts[-1]
            return s

        def _valid_hs(code: str) -> bool:
            if not hs_re.match(code):
                return False
            try:
                ch = int(code[:2])
            except ValueError:
                return False
            return 1 <= ch <= 97

        def _looks_country(line: str) -> Optional[str]:
            low = line.lower().strip(" :")
            if low in country_names:
                return normalize_country_iso(line) or line[:2].upper()
            # OCR sometimes glues punctuation: "China." / "Japan*"
            for name in country_names:
                if low.startswith(name):
                    return normalize_country_iso(name) or name[:2].upper()
            return None

        def _desc_before(idx: int) -> str:
            parts: List[str] = []
            k = idx - 1
            while k >= 0 and len(parts) < 8:
                prev = stripped[k]
                pl = prev.lower()
                if not prev or pl in header_tokens or prev.startswith("--- PAGE"):
                    break
                if _looks_country(prev) or hs_re.match(prev):
                    break
                if re.fullmatch(r"\d{5,6}", prev):
                    # bare stock code — keep as prefix then stop
                    parts.insert(0, prev)
                    break
                if re.fullmatch(r"[\d.,]+", prev.replace("£", "")):
                    break
                parts.insert(0, prev)
                k -= 1
            # Deduplicate repeated product codes in description
            out: List[str] = []
            seen = set()
            for p in parts:
                key = p.lower()
                if key in seen and len(p) < 40:
                    continue
                seen.add(key)
                out.append(p)
            desc = " ".join(out)
            desc = re.sub(r"\s+", " ", desc).strip()
            # Prefer human description over stock-only
            return desc[:160]

        def _is_junk_desc(desc: str) -> bool:
            d = (desc or "").lower()
            if len(d) < 4:
                return True
            junk_markers = (
                "invoice no", "account your order", "eori:", "eort:",
                "winnersh", "wharfedale", "deliver to", "invoice to",
                "sugatsune", "stock code product", "phone:", "vat no",
                "registration no", "incoterm", "bank details",
            )
            return any(m in d for m in junk_markers)

        def _extract_stock(desc: str) -> str:
            m = re.match(r"^(\d{5,6})\b", (desc or "").strip())
            return m.group(1) if m else ""

        def _coo_hs_after(start: int) -> Tuple[str, str, int]:
            """Return (coo, hs, index_of_hs) looking ahead from start."""
            coo = ""
            for j in range(start, min(start + 12, len(stripped))):
                c = _looks_country(stripped[j])
                if c:
                    coo = c
                    if j + 1 < len(stripped) and _valid_hs(stripped[j + 1]):
                        return coo, stripped[j + 1], j + 1
                if _valid_hs(stripped[j]) and coo:
                    return coo, stripped[j], j
                # OCR HS with leading junk: §202420090 / 8302420090 mid-line
                m = re.search(r"(?<!\d)(8302\d{6}|83\d{8}|\d{10}|\d{8})(?!\d)", stripped[j])
                if m and coo:
                    cand = m.group(1)
                    if _valid_hs(cand):
                        return coo, cand, j
            return coo, "", start

        items: List[Dict] = []
        seen_keys = set()
        item_counter = 0
        i = 0
        while i < len(stripped):
            line = stripped[i]
            if not line or line.lower() in header_tokens or line.startswith("--- PAGE"):
                i += 1
                continue
            if "client own" in line.lower() or "nominated transport" in line.lower():
                i += 1
                continue
            if line.lower().startswith("goods total") or line.lower() in ("vat total (%)", "total"):
                i += 1
                continue

            # --- Path A: Country then HS (clean vertical + most OCR) ---
            coo = _looks_country(line)
            if coo and i + 1 < len(stripped):
                hs_line = stripped[i + 1]
                hs = hs_line if _valid_hs(hs_line) else ""
                if not hs:
                    m = re.search(r"(?<!\d)(\d{8}|\d{10})(?!\d)", hs_line)
                    if m and _valid_hs(m.group(1)):
                        hs = m.group(1)
                if hs:
                    qty = price = unit = value = None

                    # Prefer qty/price already on the product line (OCR layout)
                    for back in range(1, 8):
                        if i - back < 0:
                            break
                        im = inline_re.match(stripped[i - back])
                        if im:
                            qty = im.group("qty")
                            price = _money(im.group("price"))
                            unit = im.group("uom")
                            value = _money(im.group("value"))
                            break

                    # Clean vertical layout: qty / £price / Unit / £value after HS
                    if value is None:
                        for b in stripped[i + 2 : i + 8]:
                            bl = b.lower().replace("£", "").strip()
                            if "stock" in bl or "lead" in bl or "week" in bl:
                                continue
                            # Qty is small; avoid 5–6 digit stock codes
                            if qty is None and re.fullmatch(r"\d{1,4}", bl):
                                qty = bl
                                continue
                            mm = money_re.search(b)
                            if mm and price is None and unit is None:
                                price = _money(mm.group(1))
                                continue
                            if unit is None and bl in uoms:
                                unit = b if b[:1].isupper() else b.title()
                                continue
                            mm2 = money_re.search(b)
                            if unit is not None and mm2 and value is None:
                                value = _money(mm2.group(1))
                                break

                    try:
                        qty_f = float(qty) if qty is not None else 0.0
                        val_f = float(value) if value is not None else 0.0
                    except ValueError:
                        qty_f, val_f = 0.0, 0.0

                    # Skip zero lines (out-of-stock rows printed at £0.00)
                    if val_f <= 0 or qty_f <= 0:
                        i += 2
                        continue

                    desc = _desc_before(i)
                    # If description is weak, pull product code from nearby
                    if len(desc) < 8:
                        for back in range(1, 5):
                            if i - back >= 0 and len(stripped[i - back]) > 5:
                                desc = stripped[i - back]
                                break
                    if _is_junk_desc(desc):
                        i += 2
                        continue

                    hs_code = self._pad_hs_code(hs, pad_to_10)
                    stock = _extract_stock(desc)
                    key = (stock or desc[:40].lower(), hs_code, str(int(qty_f)), f"{val_f:.2f}")
                    if key in seen_keys:
                        i += 2
                        continue
                    seen_keys.add(key)

                    item_counter += 1
                    unit_value = ""
                    try:
                        unit_value = f"{val_f / qty_f:.4f}".rstrip("0").rstrip(".")
                    except Exception:
                        pass
                    line_pos = sum(len(raw) + 1 for raw in lines[:i])
                    item = {
                        "item_number": str(item_counter),
                        "stock_number": stock,
                        "description": desc or f"Item {hs_code}",
                        "quantity": str(int(qty_f)) if qty_f == int(qty_f) else str(qty_f),
                        "uom": unit or "PCS",
                        "unit_value": unit_value or (price or ""),
                        "total_value": f"{val_f:.2f}",
                        "currency": "GBP",
                        "commodity_code": hs_code,
                        "country_of_origin": coo,
                        "net_weight": "",
                        "pages": [self._page_at(page_map, line_pos, 1)],
                        "confidence": 0.9,
                        "needs_review": False,
                    }
                    normalize_item_country_fields(item)
                    items.append(item)
                    i += 2
                    continue

            # --- Path B: OCR inline qty/price/value on product line ---
            im = inline_re.match(line)
            if im:
                qty = im.group("qty")
                price = _money(im.group("price"))
                unit = im.group("uom")
                value = _money(im.group("value"))
                try:
                    qty_f = float(qty)
                    val_f = float(value)
                except ValueError:
                    i += 1
                    continue
                if val_f <= 0 or qty_f <= 0:
                    i += 1
                    continue
                coo, hs, hs_idx = _coo_hs_after(i + 1)
                if not hs:
                    i += 1
                    continue
                # Description: inline desc + following text until country
                desc_bits = [im.group("desc")]
                for j in range(i + 1, hs_idx):
                    if _looks_country(stripped[j]) or _valid_hs(stripped[j]):
                        break
                    if stripped[j] and stripped[j].lower() not in header_tokens:
                        # Skip stock/lead-time notes in description body
                        if "lead time" in stripped[j].lower() or "*in stock" in stripped[j].lower():
                            continue
                        if re.search(r"\bin uk stock\b", stripped[j].lower()):
                            continue
                        desc_bits.append(stripped[j])
                desc = re.sub(r"\s+", " ", " ".join(desc_bits)).strip()[:160]
                # Reject header bleed (OCR reading invoice header as a line)
                if _is_junk_desc(desc):
                    i += 1
                    continue
                hs_code = self._pad_hs_code(hs, pad_to_10)
                stock = _extract_stock(desc)
                key = (stock or desc[:40].lower(), hs_code, str(int(qty_f)), f"{val_f:.2f}")
                if key in seen_keys:
                    i += 1
                    continue
                seen_keys.add(key)
                item_counter += 1
                line_pos = sum(len(raw) + 1 for raw in lines[:i])
                item = {
                    "item_number": str(item_counter),
                    "stock_number": stock,
                    "description": desc or f"Item {hs_code}",
                    "quantity": str(int(qty_f)) if qty_f == int(qty_f) else str(qty_f),
                    "uom": unit or "PCS",
                    "unit_value": price,
                    "total_value": f"{val_f:.2f}",
                    "currency": "GBP",
                    "commodity_code": hs_code,
                    "country_of_origin": coo or "",
                    "net_weight": "",
                    "pages": [self._page_at(page_map, line_pos, 1)],
                    "confidence": 0.85,
                    "needs_review": False,
                }
                normalize_item_country_fields(item)
                items.append(item)
            i += 1

        return items

    def _parse_bas_commercial_format(self, lines: List[str], direction: str, page_map: Dict) -> List[Dict]:
        """
        Parse British Antarctic Survey commercial invoices.

        PyMuPDF / pdfplumber emit either a vertical table per BoL block
          description → commodity code → qty → value (GBP)
        or the same fields on one inline line. Headers
        ``GOODS DESCRIPTION / COMMODITY / QTY / VALUE (GBP)`` and BoL box
        metadata (dims, weight, cubic metres) sit between sections.
        """
        items: List[Dict] = []
        pad_to_10 = direction.lower() == "import"
        stripped = [line.strip() for line in lines]
        skip_exact = {
            "Commercial", ":", "Date:", "COMMODITY", "QTY", "VALUE (GBP)",
            "SDA", "Invoice", "Signed for and on behalf of", "Total", "Cube",
            "(cm3)", "BRITISH ANTARCTIC SURVEY",
        }
        skip_prefixes = (
            "BoL:", "boxtype", "dims", "(cm):", "cubicm", "(cm3):", "weight",
            "(kg):", "--- PAGE",
        )
        metadata_tokens = {
            "(cm):", "cubicm", "(cm3):", "(kg):", "weight", "dims", ":", "boxtype",
        }
        inline_item_re = re.compile(
            r"^(.+?)\s+(\d{6,10})\s+(\d+)\s+([\d,.]+)\s*$"
        )

        country_of_origin = ""
        for idx, line in enumerate(stripped):
            if line.lower().startswith("country of origin:"):
                country_of_origin = normalize_country_iso(line.split(":", 1)[-1].strip())
                break
            if idx + 1 < len(stripped) and line.lower().startswith("country of origin"):
                country_of_origin = normalize_country_iso(stripped[idx + 1].strip())
                break

        item_counter = 0
        i = 0
        while i < len(stripped):
            line = stripped[i]
            if (
                "GOODS DESCRIPTION" in line
                or line in skip_exact
                or line.lower().startswith("consignee / notify party")
                or any(line.startswith(prefix) for prefix in skip_prefixes)
            ):
                i += 1
                continue

            inline_match = inline_item_re.match(line)
            if inline_match and "GOODS DESCRIPTION" not in inline_match.group(1):
                description = inline_match.group(1).strip()
                commodity = inline_match.group(2)
                qty = inline_match.group(3)
                value = inline_match.group(4)
                if self._is_valid_item(description, quantity=qty, total_value=value):
                    item_counter += 1
                    hs_code = self._pad_hs_code(commodity, pad_to_10)
                    value_str = value.replace(",", "")
                    unit_value = ""
                    try:
                        qty_f = float(qty)
                        val_f = float(value_str)
                        if qty_f > 0:
                            unit_value = f"{val_f / qty_f:.4f}".rstrip("0").rstrip(".")
                    except ValueError:
                        pass
                    line_pos = sum(len(raw) + 1 for raw in lines[:i])
                    items.append({
                        "item_number": str(item_counter),
                        "description": description,
                        "quantity": qty,
                        "uom": "EA",
                        "unit_value": unit_value,
                        "total_value": value_str,
                        "currency": "GBP",
                        "commodity_code": hs_code,
                        "country_of_origin": country_of_origin,
                        "net_weight": "",
                        "pages": [self._page_at(page_map, line_pos, 1)],
                        "confidence": 0.9,
                        "needs_review": False,
                    })
                i += 1
                continue

            if i + 3 < len(stripped):
                commodity, qty, value = stripped[i + 1], stripped[i + 2], stripped[i + 3]
                if (
                    re.fullmatch(r"\d{6,10}", commodity)
                    and re.fullmatch(r"\d+", qty)
                    and re.fullmatch(r"[\d,.]+", value)
                ):
                    desc_parts = [line]
                    j = i - 1
                    while j >= 0:
                        prev = stripped[j]
                        if (
                            prev in skip_exact
                            or "GOODS DESCRIPTION" in prev
                            or prev.lower().startswith("consignee / notify party")
                            or any(prev.startswith(prefix) for prefix in skip_prefixes)
                        ):
                            break
                        if (
                            re.fullmatch(r"\d{6,10}", prev)
                            or re.fullmatch(r"\d+", prev)
                            or re.fullmatch(r"[\d,.]+", prev)
                            or re.fullmatch(r"[\dXx]+", prev)
                            or prev in metadata_tokens
                        ):
                            break
                        desc_parts.insert(0, prev)
                        j -= 1

                    description = " ".join(desc_parts).strip()
                    if not self._is_valid_item(description, quantity=qty, total_value=value):
                        i += 4
                        continue

                    item_counter += 1
                    hs_code = self._pad_hs_code(commodity, pad_to_10)
                    value_str = value.replace(",", "")
                    unit_value = ""
                    try:
                        qty_f = float(qty)
                        val_f = float(value_str)
                        if qty_f > 0:
                            unit_value = f"{val_f / qty_f:.4f}".rstrip("0").rstrip(".")
                    except ValueError:
                        pass

                    line_pos = sum(len(raw) + 1 for raw in lines[:i])
                    items.append({
                        "item_number": str(item_counter),
                        "description": description,
                        "quantity": qty,
                        "uom": "EA",
                        "unit_value": unit_value,
                        "total_value": value_str,
                        "currency": "GBP",
                        "commodity_code": hs_code,
                        "country_of_origin": country_of_origin,
                        "net_weight": "",
                        "pages": [self._page_at(page_map, line_pos, 1)],
                        "confidence": 0.9,
                        "needs_review": False,
                    })
                    i += 4
                    continue
            i += 1

        return items

    def _parse_yacht_package_format(
        self, lines: List[str], direction: str, page_map: Dict
    ) -> List[Dict]:
        """Parse package-grouped yacht/shipyard commercial invoices.

        Vertical columns after each Package block::

            Quantity → Item (may wrap) → Origin → HS Code → £Value → [Ply M3]

        Anchored on HS + £value so page numbers / package headers are ignored.
        """
        pad_to_10 = direction.lower() == "import"
        stripped = [ln.strip() for ln in lines if (ln or "").strip()]
        stripped = [
            ln for ln in stripped
            if not re.match(r'^---\s*PAGE\s+\d+\s*---$', ln, re.IGNORECASE)
        ]

        hs_re = re.compile(r'^\d{8}(?:\d{2})?$')
        money_re = re.compile(r'^£\s*([\d,]+(?:\.\d{2})?)$')
        qty_re = re.compile(r'^\d{1,4}$')

        def is_pkg_meta(s: str) -> bool:
            low = s.lower()
            return (
                low.startswith('package')
                or low.startswith('dimensions')
                or low.startswith('net weight')
                or low.startswith('gross weight')
                or low.startswith('value:')
                or low.startswith('total ')
                or low in (
                    'quantity', 'item', 'hs code', 'value', 'ply m3',
                    'country of', 'origin',
                )
                or re.match(r'^\d+\s*x\s*\d+\s*x\s*\d+', low)
                or re.match(r'^\d+(?:\.\d+)?\s*kg\b', low)
            )

        # Map each line index → nearest preceding package number
        package_at: List[str] = [''] * len(stripped)
        current = ''
        for idx, ln in enumerate(stripped):
            low = ln.lower()
            m = re.match(r'package:\s*(\d+)\s*$', low)
            if m:
                current = m.group(1)
            elif low in ('package:', 'package') and idx + 1 < len(stripped) and qty_re.match(stripped[idx + 1]):
                current = stripped[idx + 1]
            package_at[idx] = current

        items: List[Dict] = []
        used_hs_idx: set = set()
        for i, line in enumerate(stripped):
            if i in used_hs_idx or not hs_re.match(line):
                continue
            if i < 1 or not looks_like_country_token(stripped[i - 1]):
                continue
            if i + 1 >= len(stripped) or not money_re.match(stripped[i + 1]):
                continue

            origin = normalize_country_iso(stripped[i - 1])
            value = money_re.match(stripped[i + 1]).group(1).replace(',', '')
            hs = self._pad_hs_code(re.sub(r'\D', '', line), pad_to_10)

            # Walk back: description lines, then quantity
            j = i - 2
            desc_parts: List[str] = []
            while j >= 0:
                cand = stripped[j]
                if qty_re.match(cand) and not is_pkg_meta(cand):
                    # qty line — stop collecting desc
                    break
                if (
                    is_pkg_meta(cand)
                    or money_re.match(cand)
                    or hs_re.match(cand)
                    or looks_like_country_token(cand)
                ):
                    break
                desc_parts.insert(0, cand)
                j -= 1
                if len(desc_parts) >= 6:
                    break

            if j < 0 or not qty_re.match(stripped[j]):
                continue
            qty = stripped[j]
            # Reject package-number false starts: qty immediately after "Package:"
            if j >= 1 and stripped[j - 1].lower().rstrip(':') == 'package':
                continue

            description = " ".join(desc_parts).strip()
            if not description or not self._is_valid_item(
                description, quantity=qty, total_value=value
            ):
                continue
            if re.search(
                r'commercial invoice|preferential origin|shipping\s+address|'
                r'invoice for customs|total value',
                description, re.IGNORECASE,
            ):
                continue

            unit_value = ''
            try:
                qty_f = float(qty)
                val_f = float(value)
                if qty_f > 0:
                    unit_value = f"{val_f / qty_f:.4f}".rstrip('0').rstrip('.')
            except ValueError:
                pass

            pkg = package_at[i]
            line_pos = sum(len(raw) + 1 for raw in lines[: min(j, len(lines) - 1)])
            seq = len(items) + 1
            # Unique per line (not just per package) so postprocess dedupe cannot
            # merge two £2,500 wardrobe kits that share PKG3 / qty 6 / HS.
            stock = f"PKG{pkg}-{seq}" if pkg else f"LINE-{seq}"
            items.append({
                "item_number": str(seq),
                "stock_number": stock,
                "description": description,
                "quantity": qty,
                "uom": "EA",
                "unit_value": unit_value,
                "total_value": value,
                "currency": "GBP",
                "commodity_code": hs,
                "country_of_origin": origin,
                "net_weight": "",
                "pages": [self._page_at(page_map, line_pos, 1)],
                "confidence": 0.9,
                "needs_review": False,
            })
            used_hs_idx.add(i)

        return items

    def _parse_noc_scientific_format(
        self, lines: List[str], direction: str, page_map: Dict
    ) -> List[Dict]:
        """Parse NOC / scientific research packing lists (Item/Barcode or BOX ID).

        PyMuPDF emits one field per line after the column headers::

            Item/Barcode variant:
              item# → barcode? → description → serial? → origin → weight → £value → HS
            BOX ID variant:
              ACEJGnn → dims → qty → description → serial → origin → weight → value → HS
              …then content rows: qty → description → serial → origin → weight → value → HS
        """
        pad_to_10 = direction.lower() == "import"
        stripped = [ln.strip() for ln in lines]
        # Drop page markers inserted by parse_job_items
        cleaned: List[str] = []
        for ln in stripped:
            if re.match(r'^---\s*PAGE\s+\d+\s*---$', ln, re.IGNORECASE):
                continue
            if ln:
                cleaned.append(ln)
        stripped = cleaned

        hs_re = re.compile(r'^(\d{4}\s+\d{4}\s+\d{2}|\d{8,10})$')
        value_re = re.compile(r'^£?\s*[\d,]+(?:\.\d+)?$')
        weight_re = re.compile(r'^\d+(?:\.\d+)?$')
        dims_re = re.compile(r'^\d+\s*x\s*\d+\s*x\s*\d+$', re.IGNORECASE)
        box_id_re = re.compile(r'^[A-Z]{2,6}\d{2,}$', re.IGNORECASE)
        status_re = re.compile(r'^(FCG|CW|FG|T1|T2)$', re.IGNORECASE)
        yes_no_re = re.compile(r'^(YES|NO|Y|N)$', re.IGNORECASE)
        header_skip = {
            'item', 'barcode', 'description', 'serial no.', 'serial no', 'origin',
            'weight (kg)', 'value (£)', 'value (£)', 'hs code', 'status', 'haz',
            'ex licence', 'box id', 'box dims (lxwxh)cm', 'quantity', 'serial no.',
        }

        def is_hs(s: str) -> bool:
            if not s or s.lower() in ('na', 'n/a', '-', 'none'):
                return False
            compact = re.sub(r'\s+', '', s)
            return bool(re.fullmatch(r'\d{8,10}', compact))

        def is_origin(s: str) -> bool:
            if not s or len(s) > 40:
                return False
            if re.fullmatch(r'[\d.,£\s]+', s):
                return False
            if dims_re.match(s) or is_hs(s):
                return False
            return looks_like_country_token(s)
        def parse_hs(s: str) -> str:
            digits = re.sub(r'\D', '', s)
            return self._pad_hs_code(digits, pad_to_10) if digits else ''

        def parse_value(s: str) -> str:
            return s.replace('£', '').replace(',', '').strip()

        def is_barcode(s: str) -> bool:
            # NOC asset barcodes are typically 9-digit (250000429) — not HS (8/10)
            return bool(re.fullmatch(r'\d{9}', s))

        def is_item_num(s: str) -> bool:
            return bool(re.fullmatch(r'\d{1,3}', s)) and 1 <= int(s) <= 500

        def is_qty(s: str) -> bool:
            return bool(re.fullmatch(r'\d{1,5}', s)) and int(s) >= 1

        box_mode = any(
            box_id_re.match(ln)
            and idx + 1 < len(stripped)
            and dims_re.match(stripped[idx + 1])
            for idx, ln in enumerate(stripped)
        )

        items: List[Dict] = []
        # Prefer first data line after the last header block
        i = 0
        for idx, ln in enumerate(stripped):
            if ln.lower() == 'ex licence':
                i = idx + 1

        while i < len(stripped):
            line = stripped[i]
            if line.lower() in header_skip:
                i += 1
                continue
            # Totals / footer — do NOT match mid-doc page headers such as
            # "Customs Invoice/ Packing List" or "Scientific Equipment - Shipping List".
            if re.match(
                r'^(Temporary Export|Goods are the property|No commercial|'
                r'Value for Customs|Number of Packages In Total|'
                r'Total Weight\s*kg|GBP$)',
                line, re.IGNORECASE,
            ):
                break
            if line.lower() in ('gbp',):
                i += 1
                continue
            # Repeated column-header fragments between pages
            if line.lower() in header_skip or line.lower() == 'description':
                i += 1
                continue

            box_id = ''
            barcode = ''
            item_num = ''
            qty = '1'
            description = ''
            serial = ''
            origin = ''
            weight = ''
            value = ''
            hs = ''
            start_i = i

            if box_id_re.match(line) and i + 2 < len(stripped) and dims_re.match(stripped[i + 1]):
                box_id = line
                i += 2  # skip dims
                if i < len(stripped) and is_qty(stripped[i]):
                    qty = stripped[i]
                    i += 1
                else:
                    i = start_i + 1
                    continue
            elif ((is_qty(line) if box_mode else is_item_num(line))
                  and i + 1 < len(stripped)):
                peek = stripped[i + 1]
                if is_barcode(peek):
                    # Laura Bassi full row: item# + barcode
                    item_num = line
                    barcode = peek
                    qty = '1'
                    i += 2
                elif box_mode:
                    # Scientist kit content: qty + description (qty may be 1500+)
                    qty = line
                    item_num = ''
                    i += 1
                else:
                    # Laura Bassi without barcode (anchors, batteries, …)
                    item_num = line
                    qty = '1'
                    i += 1
            else:
                i += 1
                continue

            # Description (one or more lines until serial/origin)
            desc_parts: List[str] = []
            while i < len(stripped):
                cand = stripped[i]
                if is_origin(cand) or is_hs(cand) or dims_re.match(cand):
                    break
                if weight_re.match(cand) and i + 1 < len(stripped) and value_re.match(stripped[i + 1]):
                    break
                if status_re.match(cand) or yes_no_re.match(cand):
                    break
                if box_id_re.match(cand) and i + 1 < len(stripped) and dims_re.match(stripped[i + 1]):
                    break
                if (is_item_num(cand) or is_barcode(cand)) and desc_parts:
                    break
                # Next line is origin → this line is description (if none yet) or serial
                if i + 1 < len(stripped) and is_origin(stripped[i + 1]):
                    if not desc_parts:
                        desc_parts.append(cand)
                        i += 1
                    break
                desc_parts.append(cand)
                i += 1
                if len(desc_parts) >= 4:
                    break

            description = " ".join(desc_parts).strip()
            if not description:
                i = max(i, start_i + 1)
                continue

            # Optional serial
            if i < len(stripped) and not is_origin(stripped[i]):
                if i + 1 < len(stripped) and is_origin(stripped[i + 1]):
                    serial = stripped[i]
                    i += 1

            if i >= len(stripped) or not is_origin(stripped[i]):
                i = max(i, start_i + 1)
                continue
            origin = normalize_country_iso(stripped[i])
            i += 1

            if i >= len(stripped) or not weight_re.match(stripped[i]):
                i = max(i, start_i + 1)
                continue
            weight = stripped[i]
            i += 1

            if i >= len(stripped) or not value_re.match(stripped[i]):
                i = max(i, start_i + 1)
                continue
            value = parse_value(stripped[i])
            i += 1

            if i >= len(stripped) or not is_hs(stripped[i]):
                # e.g. HS marked "na" — skip row
                if i < len(stripped) and stripped[i].lower() in ('na', 'n/a'):
                    i += 1
                    while i < len(stripped) and (
                        status_re.match(stripped[i]) or yes_no_re.match(stripped[i])
                    ):
                        i += 1
                else:
                    i = max(i, start_i + 1)
                continue
            hs = parse_hs(stripped[i])
            i += 1

            # Consume status / haz / licence
            while i < len(stripped) and (
                status_re.match(stripped[i]) or yes_no_re.match(stripped[i])
            ):
                i += 1

            if not hs or not self._is_valid_item(description, barcode, qty, value):
                continue

            unit_value = ''
            try:
                qty_f = float(qty)
                val_f = float(value)
                if qty_f > 0:
                    unit_value = f"{val_f / qty_f:.4f}".rstrip('0').rstrip('.')
            except ValueError:
                pass

            line_pos = sum(len(raw) + 1 for raw in lines[: min(start_i, len(lines) - 1)])
            stock = barcode or serial or box_id
            desc_out = f"[{box_id}] {description}" if box_id else description
            items.append({
                "item_number": item_num or str(len(items) + 1),
                "stock_number": stock,
                "description": desc_out,
                "quantity": qty,
                "uom": "EA",
                "unit_value": unit_value,
                "total_value": value,
                "currency": "GBP",
                "commodity_code": hs,
                "country_of_origin": origin,
                "net_weight": weight,
                "pages": [self._page_at(page_map, line_pos, 1)],
                "confidence": 0.92,
                "needs_review": False,
            })

        return items
    
    def _parse_pattern_format(self, lines: List[str], direction: str, page_map: Dict, explicit_only: bool = False) -> List[Dict]:
        """Parse invoices using pattern matching (original method)
        
        explicit_only: if True, only accept codes found via explicit HS keyword labels
                       (e.g. 'HS export code XXXXXXXX'). Skips the standalone number fallback.
        """
        items = []
        seen_descriptions = set()  # Track descriptions to avoid duplicates
        
        # Keywords that explicitly indicate a commodity/HS code
        hs_keywords = [
            'hs code', 'hs-code', 'hscode', 'hs export code', 'hs import code',
            'commodity code', 'commodity-code', 'commoditycode',
            'tariff code', 'tariff-code', 'tariffcode', 'tariff number',
            'customs code', 'cn code', 'cn8', 'export code', 'import code'
        ]
        
        # Quantity patterns
        qty_patterns = [
            r'(?:qty|quantity|qnty)[\s:]*(\d+(?:\.\d+)?)\s*([a-z]*)',
            r'(\d+(?:\.\d+)?)\s*(ea|each|pcs|pieces|units|items|pc)\b',
            r'(?:^|\s)(\d+)\s+(ea|each|pcs|pieces|units)\b',
        ]
        
        # Value patterns
        value_patterns = [
            r'(?:amount|total|value|price|unit\s*price|cost)[\s:]*[£$€¥]?\s*(\d+[,\d]*\.?\d+)',
            r'[£$€¥]\s*(\d+[,\d]*\.?\d+)',
            r'\b(\d+\.\d{1,4})\b(?!\s*(?:kg|g|mm|cm|m|ea|pcs))',
        ]
        
        # Weight patterns (net weight)
        weight_patterns = [
            r'(?:net\s*weight|nett\s*weight|n\.?w\.?|weight)[\s:]*([\d,]+\.?\d*)\s*(?:kg|kilograms?)',
            r'([\d,]+\.?\d*)\s*kg\b',
            r'(?:net\s*weight|nett\s*weight|n\.?w\.?|weight)[\s:]*([\d,]+\.?\d*)\s*(?:g|grams?)\b',
            r'([\d,]+\.?\d*)\s*g\b(?!ram)',  # grams but not 'gram' or 'program'
        ]
        
        # Currency pattern
        currency_pattern = r'\b(GBP|USD|EUR|CAD|AUD|CNY|JPY|CHF)\b'
        
        pad_to_10 = (direction.lower() == "import")
        
        # Track if we found ANY commodity codes
        commodity_codes_found = 0
        
        for i, line in enumerate(lines):
            if not line.strip():
                continue
            
            line_lower = line.lower()
            
            # Look for explicit HS code mentions (primary method)
            hs_code_match = re.search(
                r'(?:hs\s*export\s*code|hs\s*import\s*code|hs\s*code|hs\s*code\s*export|hs\s*code\s*import|commodity\s*code|tariff\s*code|customs\s*code)[\s:]*(\d{6,10})',
                line, re.IGNORECASE
            )
            
            # Fallback: Look for standalone 6-10 digit codes (less strict)
            # Skipped when explicit_only=True (e.g. RS SITPRO where all codes are labelled)
            if not hs_code_match and not explicit_only:
                # Look for patterns like "738480" or "73848000" that could be HS codes
                # But not preceded/followed by other numbers (to avoid order numbers, SKUs, etc.)
                standalone_match = re.search(r'(?:^|\s)(\d{6,10})(?:\s|$)', line)
                if standalone_match:
                    potential_code = standalone_match.group(1)
                    
                    # Reject if line contains address-related keywords (applies to any length)
                    _addr_kws = [
                        'almaty', 'address', 'manchester', 'street', 'business center',
                        'office', 'floor', 'arkwright', 'parsonage',
                        'azerbaijan', 'baku', 'plaza', 'incorporated', 'llc',
                        'shipping mark', 'ref.', 'ref ',
                    ]
                    if any(kw in line_lower for kw in _addr_kws):
                        continue
                    
                    # Additional validation: check if context suggests this is a commodity code
                    context_before = ' '.join(lines[max(0, i-2):i+1])
                    context_after = ' '.join(lines[i:min(len(lines), i+3)])
                    
                    # Look for commodity-related keywords nearby
                    commodity_indicators = [
                        'commodity', 'hs', 'tariff', 'customs', 'harmonized',
                        'classification', 'export code', 'import code',
                        'country of origin', 'c of o', 'coo', 'made in'
                    ]
                    
                    has_indicator = any(indicator in context_before.lower() or indicator in context_after.lower() 
                                       for indicator in commodity_indicators)
                    
                    if has_indicator:
                        hs_code_match = standalone_match
            
            if hs_code_match:
                commodity_codes_found += 1
                hs_code = hs_code_match.group(1)
                
                # Reject HS codes starting with "1" (user's products don't use these)
                if hs_code.startswith('1'):
                    continue
                
                # Normalise to correct length: 10 digits for import, 8 for export
                hs_code = self._pad_hs_code(hs_code, pad_to_10)
                
                # Extract description from line before HS code
                description = None
                
                # Look 1-2 lines back for description
                for j in range(1, 4):
                    if i - j >= 0:
                        prev_line = lines[i - j].strip()
                        # Valid description: not empty, not a header, has substance
                        if prev_line and len(prev_line) > 10:
                            # Skip if it looks like a header, metadata, or address
                            if re.match(r'^\s*(hs|item|order|shipment|page)', prev_line, re.IGNORECASE):
                                continue
                            # Skip address-like lines (city names, ISO+postal codes, country names)
                            if re.search(r'\b[A-Z]{2}\d{3,6}\b', prev_line):  # e.g. AZ1065
                                continue
                            _addr_desc_kws = ['azerbaijan', 'baku', 'caspian plaza', 'incorporated llc',
                                              'jabbarli', 'incoterms', 'shipping mark']
                            if any(kw in prev_line.lower() for kw in _addr_desc_kws):
                                continue
                            parts = prev_line.split()
                            if len(parts) >= 2:
                                # Strip leading part/stock number (pure digits or digits+letters)
                                start = 0
                                if re.match(r'^\d+[A-Z]?$', parts[0]):
                                    start = 1
                                # Strip trailing price/qty tokens: numbers, EA/PCS/SET/PR/RL/BAG etc.
                                _UOM_SET = {
                                    'EA', 'PCS', 'SET', 'KG', 'M', 'PC',
                                    'PR', 'PAIR', 'PAIRS', 'RL', 'ROLL',
                                    'BAG', 'BOX', 'KIT', 'TRL',
                                }
                                end = len(parts)
                                while end > start + 1:
                                    tail = parts[end - 1]
                                    if (re.match(r'^[\d,\.]+$', tail)
                                            or tail.upper() in _UOM_SET
                                            or re.match(r'^\d+\s*(' + '|'.join(_UOM_SET) + r')$', tail, re.IGNORECASE)):
                                        end -= 1
                                    else:
                                        break
                                description = ' '.join(parts[start:end]).strip()
                                if description:
                                    break
                
                if not description:
                    continue

                # For explicit_only (RS SITPRO): extract qty directly from item line
                # which is the prev_line we just found. Format: ... NNN UOM unit_price total_price
                _rs_qty = ""
                _rs_uom = ""
                if explicit_only and prev_line:
                    _rs_line_m = re.search(
                        r'(?<![\d.])([\d][\d,]*)\s*'
                        r'(EA|SET|PR|PAIR|PAIRS|RL|ROLL|TRL|BAG|BOX|PCS|PC|KIT|M)\s+'
                        r'[\d,]+[.,]\d',
                        prev_line, re.IGNORECASE
                    )
                    if _rs_line_m:
                        _rs_qty = _rs_line_m.group(1).replace(',', '')
                        _rs_uom = _rs_line_m.group(2).lower()
                    else:
                        # Bare UOM without leading number implies qty=1 (e.g. "TRL 37.12 37.12")
                        _rs_bare_m = re.search(
                            r'(?<!\d)\s(TRL|ROLL|RL|BAG|BOX|KIT)\s+[\d,]+[.,]\d',
                            prev_line, re.IGNORECASE
                        )
                        if _rs_bare_m:
                            _rs_qty = '1'
                            _rs_uom = _rs_bare_m.group(1).lower()
                
                # Build context from surrounding lines for extracting other fields
                # Include more lines after for country extraction (C of O appears after HS code)
                context_lines = []
                for j in range(max(0, i-3), min(len(lines), i+7)):
                    context_lines.append(lines[j])
                context = ' '.join(context_lines)
                
                # Extract quantity and unit
                quantity = ""
                uom = ""
                for pattern in qty_patterns:
                    match = re.search(pattern, context, re.IGNORECASE)
                    if match:
                        try:
                            quantity = str(int(float(match.group(1))))
                            if len(match.groups()) > 1 and match.group(2):
                                uom = match.group(2).lower()
                            else:
                                uom = "pcs"
                        except (ValueError, IndexError):
                            pass
                        break

                # RS SITPRO: prefer qty parsed directly from item line
                if explicit_only and _rs_qty:
                    quantity = _rs_qty
                    uom = _rs_uom or uom or "ea"
                
                # Extract value
                unit_value = ""
                total_value = ""
                currency = "GBP"  # Default from invoice
                
                # Find currency
                curr_match = re.search(currency_pattern, context)
                if curr_match:
                    currency = curr_match.group(1)
                
                # Strip date patterns from context before extracting values
                # Dates like "09.04.2026" or "09/04/2026" would be misread as prices
                context_no_dates = re.sub(
                    r'\b\d{1,2}[./]\d{1,2}[./]\d{2,4}\b', '', context
                )

                # Find values
                found_values = []
                for pattern in value_patterns:
                    for match in re.finditer(pattern, context_no_dates, re.IGNORECASE):
                        try:
                            val_str = match.group(1).replace(',', '')
                            val = float(val_str)
                            if 0.01 <= val <= 1000000:
                                found_values.append(val)
                        except (ValueError, IndexError):
                            pass
                
                if found_values:
                    found_values = sorted(set(found_values))
                    if len(found_values) >= 2:
                        unit_value = str(found_values[0])
                        total_value = str(found_values[-1])
                    else:
                        total_value = str(found_values[0])
                
                # Extract Country of Origin - improved pattern for multi-word countries
                coo = ""
                # Pattern matches "C of O China" or "C of O United Kingdom" etc.
                coo_match = re.search(r'c\s*of\s*o[\s:]*([a-z][a-z\s]+?)(?=\s*(?:Net Weight|HS export|\d+|$))', context, re.IGNORECASE)
                if coo_match:
                    coo = coo_match.group(1).strip().title()
                
                # If not found in context, try looking in the next few lines after HS code
                if not coo:
                    for j in range(i+1, min(len(lines), i+5)):
                        line_after = lines[j]
                        coo_match = re.search(r'c\s*of\s*o[\s:]*([a-z][a-z\s]+?)(?=\s*(?:Net Weight|HS export|\d+|$))', line_after, re.IGNORECASE)
                        if coo_match:
                            coo = coo_match.group(1).strip().title()
                            break
                
                # Extract net weight
                net_weight = ""
                for pattern in weight_patterns:
                    match = re.search(pattern, context, re.IGNORECASE)
                    if match:
                        try:
                            weight_str = match.group(1).replace(',', '')
                            weight_val = float(weight_str)
                            # If in grams, convert to kg
                            if 'g' in pattern and 'kg' not in pattern:
                                if weight_val > 10:  # Likely grams if > 10
                                    weight_val = weight_val / 1000
                            net_weight = f"{weight_val:.3f}"
                            break
                        except (ValueError, IndexError):
                            pass
                
                # Determine pages (from line position in text)
                line_pos = sum(len(l) + 1 for l in lines[:i])
                pages = [self._page_at(page_map, line_pos, 1)]
                
                # Calculate confidence
                confidence = 0.0
                confidence_factors = []
                
                if hs_code:
                    confidence_factors.append(0.3)
                if quantity:
                    confidence_factors.append(0.2)
                if total_value:
                    confidence_factors.append(0.2)
                if description and len(description) > 10:
                    confidence_factors.append(0.2)
                if coo:
                    confidence_factors.append(0.1)
                
                confidence = sum(confidence_factors)
                needs_review = confidence < 0.6 or not quantity or not total_value
                
                # VALIDATION: Use comprehensive validation function
                if not self._is_valid_item(description, "", quantity, total_value):
                    continue
                
                # Check for duplicate descriptions
                desc_normalized = description.strip().lower()
                if desc_normalized in seen_descriptions:
                    continue  # Skip duplicate item
                seen_descriptions.add(desc_normalized)
                
                items.append({
                    "description": description,
                    "quantity": quantity,
                    "uom": uom,
                    "unit_value": unit_value,
                    "total_value": total_value,
                    "currency": currency,
                    "commodity_code": hs_code,
                    "country_of_origin": coo,
                    "net_weight": net_weight,
                    "pages": pages,
                    "confidence": round(confidence, 2),
                    "needs_review": needs_review,
                    "raw_text": context[:200]
                })
        
        return items

    def _parse_xosil_format(self, all_text: str, direction: str, page_map: Dict) -> List[Dict]:
        """
        Parse Ocean Scientific (X-OSIL) commercial invoices.

        PyMuPDF interleaves the two columns per page:
          1. Price block: consecutive groups of 4 lines — unit_price, total_price,
             VAT, qty — for all items on that page.
          2. Description block: each item appears as 'N x description\nHS DDDD DDDD DD[, Origin]'
             optionally preceded/followed by '13% Reseller Discount' separators.

        Items without a 'HS DDDD DDDD DD' line (e.g. warranty extensions, delivery
        charges) are silently skipped because they have no commodity code.
        """
        items: List[Dict] = []
        currency = "USD"
        item_counter = 0

        num_re   = re.compile(r'^[\d,]+\.\d{2}$')
        hs_re    = re.compile(r'HS\s+(\d{4})\s+(\d{4})\s+(\d{2})(?:,\s*([A-Za-z]+)\s+Origin)?')
        qty_x_re = re.compile(r'^(\d+)\s*x\s+(.+)', re.IGNORECASE)
        origin_map = {'UK': 'GB', 'Norwegian': 'NO', 'Norway': 'NO', 'USA': 'US', 'US': 'US'}

        # Split by page markers injected by parse_job_items
        page_sections = re.split(r'\n?--- PAGE \d+ ---\n?', all_text)

        for page_text in page_sections:
            if not page_text.strip():
                continue

            # Each page repeats the column header; find where data starts
            col_match = re.search(r'Unit Price\s*\nTotal Price\s*\nVAT\s*\n', page_text)
            if not col_match:
                continue

            data_text = page_text[col_match.end():]
            lines = [ln.strip() for ln in data_text.split('\n')]

            # ── Phase 1: extract consecutive price groups (4 lines each) ──────
            num_buf: List[str] = []
            split_idx = len(lines)  # index where description block starts
            for i, ln in enumerate(lines):
                if num_re.match(ln):
                    num_buf.append(ln.replace(',', ''))
                elif num_buf and not ln:
                    continue  # allow blank lines inside the number block
                elif num_buf:
                    split_idx = i
                    break

            # Groups of 4: unit, total, vat, qty
            price_groups = []
            for j in range(0, len(num_buf) - 3, 4):
                u, t, _v, q = num_buf[j:j+4]
                price_groups.append({'unit': u, 'total': t, 'qty': q})

            # ── Phase 2: extract description items (forward scan) ─────────────
            desc_items = []
            current: Dict = {}
            in_sub_block = False  # True while inside "each includes the following:"

            for ln in lines[split_idx:]:
                # Stop at footer boilerplate
                if any(ln.startswith(p) for p in (
                    'Payment Terms', 'Ocean Scientific', 'Culkin House',
                    'Account Name', 'Bank:', 'Sort Code', 'IBAN', 'BIC',
                    'Total Net', 'Total USD', 'Total VAT',
                    'Please export', 'Goods IP', 'IP Auth', 'Supervising',
                    'Net Weight', 'Gross Weight', 'VAT Reg', 'EORI:',
                    'OSIL Standard', 'V7 280422',
                )):
                    break

                if not ln:
                    continue

                # Separator / discount annotation — skip
                if re.match(r'^\d+%', ln):
                    continue

                # Sub-item list header — enter sub-block mode
                if ln.startswith('each includes'):
                    in_sub_block = True
                    continue

                hs_m = hs_re.match(ln)
                if hs_m:
                    if current:
                        hs_digits = hs_m.group(1) + hs_m.group(2) + hs_m.group(3)
                        origin_word = hs_m.group(4) or 'UK'
                        current['hs'] = hs_digits
                        current['country'] = origin_map.get(origin_word, 'GB')
                        desc_items.append(current)
                        current = {}
                    in_sub_block = False
                    continue

                # While inside a bundle's sub-item list, ignore "N x" lines
                if in_sub_block:
                    continue

                qm = qty_x_re.match(ln)
                if qm:
                    # Flush previous incomplete item (no HS code = delivery/warranty)
                    current = {
                        'qty': qm.group(1),
                        'description': qm.group(2).strip(),
                        'hs': None,
                        'country': 'GB',
                    }
                    continue

            # ── Phase 3: zip price groups with description items ──────────────
            for pg, di in zip(price_groups, desc_items):
                item_counter += 1
                hs_code = self._pad_hs_code(di['hs'], direction.lower() == 'import')
                # Clean asterisk footnote references from description
                description = re.sub(r'\s*\*#\d+', '', di['description']).strip()
                # Use price group qty (more reliable for bundles like "2 x")
                qty_val = pg['qty'].rstrip('0').rstrip('.') if '.' in pg['qty'] else pg['qty']
                if qty_val == '' or qty_val == '0':
                    qty_val = di['qty']

                items.append({
                    'line_number':        str(item_counter),
                    'stock_number':       '',
                    'description':        description,
                    'quantity':           qty_val,
                    'uom':                'Nos',
                    'unit_value':         pg['unit'],
                    'total_value':        pg['total'],
                    'currency':           currency,
                    'commodity_code':     hs_code,
                    'country_of_origin':  di['country'],
                    'net_weight':         '',
                    'unit_weight':        '',
                    'hs_code':            hs_code,
                    'pages':              [1],
                    'confidence':         0.85,
                    'needs_review':       False,
                    'raw_text':           description[:200],
                })

        return items

    # ── ATI (Applied Technologies International) block-level parser ───────────

    _ATI_COC_SET = {
        'UK', 'CN', 'DE', 'NL', 'US', 'DK', 'NO', 'JP', 'FR', 'IT', 'ES',
        'AU', 'SE', 'BE', 'CH', 'AT', 'FI', 'PL', 'CZ', 'HU', 'RO', 'IN',
        'SG', 'TW', 'KR', 'BR', 'MX', 'ZA', 'EG', 'AE', 'SA', 'TR', 'TH',
        'MY', 'ID', 'PH', 'VN', 'NZ', 'CA', 'AR', 'CL', 'UA', 'RU', 'IL',
        'BG', 'LT', 'LV', 'EE', 'HR', 'SK', 'SI', 'PT', 'GR', 'CY', 'MT',
        'LU', 'IE', 'IS', 'LI', 'MK', 'RS', 'BA', 'ME', 'AL', 'MD', 'BY',
        'AZ', 'AM', 'GE', 'KZ', 'UZ', 'TM', 'TJ', 'KG', 'MN', 'HK', 'TN',
        'MA', 'DZ', 'LY', 'ET', 'KE', 'TZ', 'GH', 'NG', 'ZM', 'ZW',
        # Region labels that appear in the COC column (not valid CDS countries —
        # kept so the row still parses; country normaliser flags for review).
        'EU', 'EC', 'EEA',
    }
    _ATI_ORIGIN_MAP = {
        'UK': 'GB', 'CN': 'CN', 'DE': 'DE', 'NL': 'NL', 'US': 'US',
        'DK': 'DK', 'NO': 'NO', 'JP': 'JP', 'FR': 'FR', 'IT': 'IT',
        'ES': 'ES', 'AU': 'AU', 'SE': 'SE', 'BE': 'BE', 'CH': 'CH',
        'AT': 'AT', 'FI': 'FI', 'PL': 'PL', 'IN': 'IN', 'SG': 'SG',
        'TW': 'TW', 'KR': 'KR', 'BR': 'BR', 'MX': 'MX', 'ZA': 'ZA',
        'AE': 'AE', 'SA': 'SA', 'TR': 'TR', 'TH': 'TH', 'MY': 'MY',
        'HK': 'HK', 'CZ': 'CZ', 'HU': 'HU', 'RO': 'RO', 'RU': 'RU',
        'EU': 'EU', 'EC': 'EC', 'EEA': 'EEA',
    }
    _ATI_HS_RE  = re.compile(r'^\d{8}$')
    # "1 OF 1", "1 KIT OF 1", "1 BOX OF 12", "1 MREEL OF 50" — and bare "Box"
    _ATI_UOM_RE = re.compile(r'^\d+\s+\w+', re.IGNORECASE)
    _ATI_BARE_UOM = frozenset({
        'BOX', 'EA', 'EACH', 'SET', 'PACK', 'KIT', 'REEL', 'BAG', 'PC', 'PCS',
        'PAIR', 'PAIRS', 'LOT', 'ROLL', 'CAN', 'TUBE', 'CASE', 'PKT', 'PK',
    })
    _ATI_NUM_RE = re.compile(r'^[\d,]+\.?\d*$')
    _ATI_HDR_RE = re.compile(
        r'^(Item|Stock\s+No\.|Description|Unit\s+of\s+Measure|Quantity|Unit\s+Price|'
        r'Amount|Unit\s+Weight|Line\s+Weight|COC|HS\s+Code|Page\s+\d|INVOICE|'
        r'PRODUCT\s+INFORMATION|Seller\s+|Invoice\s+|Ship\s+To|Bill\s+|'
        r'Number\s+&|Dimensions|Weights)',
        re.IGNORECASE,
    )

    @classmethod
    def _ati_is_stock_before_hs(cls, lines: list, index: int) -> bool:
        """True when lines[index] is an 8-digit stock number followed by COC + HS."""
        if index + 2 >= len(lines):
            return False
        if not cls._ATI_HS_RE.match(lines[index] or ""):
            return False
        return (
            lines[index + 1] in cls._ATI_COC_SET
            and bool(cls._ATI_HS_RE.match(lines[index + 2] or ""))
        )

    def _parse_ati_format(self, doc, direction: str, page_map: Dict) -> List[Dict]:
        """
        Parse Applied Technologies International (ATI) commercial invoices.

        The PDF has a two-column layout per page:
        - LEFT  (wide blocks, width≈550): item data rows with 10 fields each —
          item_num, stock_no (optional), COC (2-letter country), hs_code (8-digit),
          uom, qty, unit_price, total_price, unit_weight, line_weight
        - RIGHT (narrow blocks, width<200, x0≈103): product description text,
          one block per visual "group" of items in the right column.

        Descriptions are matched to items using y-position proximity:
          for desc line at y_d → item with smallest data-block y0 that is
          strictly greater than (y_d − LEAD_PT).  Within blocks that cover
          multiple items the description lines are distributed sequentially.
        """
        import fitz as _fitz  # already imported at module level via job_processor

        LEAD_PT  = 8.0   # extend covered-items window below a desc block's last line
        DATA_MIN_W = 400  # wide data blocks
        # Description-column bounds.
        # Primary discriminator: desc blocks are NARROW (< ~200pt) while data
        # blocks are WIDE (~550pt).  We only restrict x0 from the LEFT to avoid
        # picking up the leftmost item-number slivers.  No x0 upper-bound is
        # needed — width alone reliably separates desc blocks from data rows.
        _desc_x0_lo: float = 50.0     # minimum x0 (exclude left-edge slivers)
        _desc_w_max: float = int(DATA_MIN_W * 0.6)  # max 240pt — must be << DATA_MIN_W
        _hdr_y_cutoff: float = 0.0    # skip blocks at/above this y on page 1
        _hdr_detected: bool = False

        currency = 'GBP'
        all_page_items: List[Dict] = []  # flat list across all pages

        for page_idx in range(len(doc)):
            page = doc[page_idx]
            page_num = page_idx + 1

            # Detect currency from page text
            pt = page.get_text('text')
            if 'USD' in pt:
                currency = 'USD'
            elif 'EUR' in pt or '€' in pt:
                currency = 'EUR'

            blocks_raw  = page.get_text('blocks')
            blocks_dict = page.get_text('dict')

            # ── 0. Detect description column x-range from column header keywords ─
            # Find the SPAN containing "Description / HS Code".  Its x0 sets the
            # left edge of the description column (so we can exclude the company-
            # address block which also starts around x=100 on page 1).
            # We do NOT restrict the right-side x0 bound — width alone discriminates
            # desc blocks (narrow) from data blocks (wide ~550pt).
            if not _hdr_detected:
                for _blk in blocks_dict['blocks']:
                    if _blk['type'] != 0:
                        continue
                    _found = False
                    for _ln in _blk['lines']:
                        _ltext = ' '.join(s['text'] for s in _ln['spans']).strip()
                        if not re.search(r'Description\s*/\s*HS\s*Code', _ltext, re.IGNORECASE):
                            continue
                        for _sp in _ln['spans']:
                            if re.search(r'\bDescription\b', _sp['text'], re.IGNORECASE):
                                _sp_x0 = _sp['bbox'][0]
                                _desc_x0_lo = max(0.0, _sp_x0 - 20)
                                # y-cutoff: top of the header row (exclude company
                                # header/address above the column headers on page 1)
                                _hdr_y_cutoff = _ln['bbox'][1] - 5
                                _hdr_detected = True
                                _found = True
                                break
                        if _found:
                            break
                    if _found:
                        break

            print(f"[ATI] page {page_num}: desc_x0_lo={_desc_x0_lo:.0f} hdr_y_cutoff={_hdr_y_cutoff:.0f} hdr_detected={_hdr_detected}")

            # ── 1. Collect description lines from the description column ──────
            desc_lines: List[tuple] = []  # (block_y0, line_y0, text)
            desc_block_by1: Dict[float, float] = {}  # block_y0 → block bbox y1
            for block in blocks_dict['blocks']:
                if block['type'] != 0:
                    continue
                bx0, by0, bx1, by1 = block['bbox']
                bwidth = bx1 - bx0
                # Must start at or right of the description column left edge, and
                # be narrow (desc blocks ~80-200pt; data blocks ~550pt).
                if bx0 < _desc_x0_lo or bwidth >= _desc_w_max:
                    continue
                # Skip header/address area on page 1
                if page_idx == 0 and by0 <= _hdr_y_cutoff:
                    continue
                for line in block['lines']:
                    lt = ' '.join(s['text'] for s in line['spans']).strip()
                    if lt and not self._ATI_HDR_RE.match(lt):
                        desc_lines.append((by0, line['bbox'][1], lt))
                # Record block bottom y so coverage_upper uses bbox y1 not last-line y
                if any(lt for ln in block['lines']
                       for lt in [' '.join(s['text'] for s in ln['spans']).strip()]
                       if lt and not self._ATI_HDR_RE.match(lt)):
                    desc_block_by1[by0] = by1

            # Sort by block y then line y (preserves description reading order)
            desc_lines.sort(key=lambda x: (x[0], x[1]))
            print(f"[ATI] page {page_num}: {len(desc_lines)} desc lines collected")

            # ── 2. Parse item rows from wide data blocks ──────────────────────
            page_items: List[Dict] = []

            for block in blocks_raw:
                bx0, by0, bx1, by1, text, bno, btype = block
                if btype != 0:
                    continue
                bwidth = bx1 - bx0
                if bwidth < DATA_MIN_W:
                    continue

                # Never treat bank / remittance footers as line items
                # (Account Number: 70216529 looks like an 8-digit HS code).
                _blk_lower = (text or '').lower()
                if any(
                    tok in _blk_lower
                    for tok in (
                        'bank information', 'account number', 'iban:', 'sort code',
                        'please remit', 'invoice total',
                    )
                ):
                    continue

                lines = [ln.strip() for ln in text.split('\n') if ln.strip()]
                i = 0
                while i < len(lines):
                    ln = lines[i]
                    # Item number: 1-3 digit integer < 500
                    if not re.match(r'^\d{1,3}$', ln) or int(ln) >= 500:
                        i += 1
                        continue

                    item_num = int(ln)
                    i += 1

                    # Collect stock_no + optional embedded description until COC/HS.
                    # RS622 (and similar) put the product text in the wide data
                    # block: stock on the first line, description on following
                    # lines, then COC. Older ATI layouts may leave description
                    # empty here and fill it from the narrow desc column instead.
                    # Stock numbers can themselves be 8 digits (e.g. 49162771).
                    # Disambiguate: digits + COC + digits ⇒ stock then HS.
                    stock_no = ''
                    embedded_desc_parts: List[str] = []
                    _stock_desc_budget = 6
                    while i < len(lines) and (1 if stock_no else 0) + len(embedded_desc_parts) < _stock_desc_budget:
                        nxt = lines[i]
                        if nxt in self._ATI_COC_SET:
                            break
                        if self._ATI_HS_RE.match(nxt):
                            if self._ati_is_stock_before_hs(lines, i):
                                if not stock_no:
                                    stock_no = nxt
                                else:
                                    embedded_desc_parts.append(nxt)
                                i += 1
                                continue
                            break
                        # UoM line signals no stock no was present
                        if re.match(
                            r'^\d+\s+(OF|METER|METRE|SET|PACK|KIT|REEL|MREEL|BAG|PAIR)\b',
                            nxt,
                            re.IGNORECASE,
                        ):
                            break
                        if not stock_no:
                            stock_no = nxt
                        else:
                            embedded_desc_parts.append(nxt)
                        i += 1
                    embedded_desc = ' '.join(embedded_desc_parts).strip()

                    if i >= len(lines):
                        break

                    # COC
                    coc = ''
                    if lines[i] in self._ATI_COC_SET:
                        coc = lines[i]
                        i += 1

                    # HS code (8 digits). Sometimes PyMuPDF glues UoM onto the same
                    # line: "40169300 1 MREEL OF 10" (RS622 items 81–82).
                    if i >= len(lines):
                        continue
                    _hs_m = re.match(r'^(\d{8})(?:\s+(.+))?$', lines[i])
                    if not _hs_m:
                        continue
                    hs_code = _hs_m.group(1)
                    _glued_uom = (_hs_m.group(2) or '').strip()
                    i += 1

                    # UoM — "1 OF 1" / "1 BOX OF 12" / bare "Box" / glued remainder
                    uom = '1 OF 1'
                    if _glued_uom:
                        _uom_first = _glued_uom.split()[0].upper()
                        if (
                            self._ATI_UOM_RE.match(_glued_uom)
                            or _uom_first in self._ATI_BARE_UOM
                            or re.match(r'^\d+\s+', _glued_uom)
                        ):
                            uom = _glued_uom
                    elif i < len(lines):
                        _uom_tok = lines[i]
                        _uom_first = _uom_tok.split()[0].upper() if _uom_tok else ''
                        if self._ATI_UOM_RE.match(_uom_tok) or _uom_first in self._ATI_BARE_UOM:
                            uom = _uom_tok
                            i += 1

                    # Collect 4-5 numeric values: qty, unit_price, total, unit_wt, line_wt
                    nums: List[str] = []
                    while i < len(lines) and len(nums) < 5:
                        cleaned = lines[i].replace(',', '')
                        if re.match(r'^\d+\.?\d*$', cleaned):
                            nums.append(cleaned)
                            i += 1
                        else:
                            break

                    if len(nums) < 3:
                        continue  # not enough numeric fields

                    qty        = nums[0]
                    unit_price = nums[1]
                    total      = nums[2]
                    unit_wt    = nums[3] if len(nums) > 3 else ''
                    # Line Weight is the net weight for the row (unit × qty);
                    # Unit Weight alone under-sums when quantity > 1.
                    line_wt    = nums[4] if len(nums) > 4 else ''

                    country = self._ATI_ORIGIN_MAP.get(coc, coc)
                    hs10 = self._pad_hs_code(hs_code, direction.lower() == 'import')

                    page_items.append({
                        'item_num':    item_num,
                        'stock_no':    stock_no,
                        'coc':         coc,
                        'hs_code':     hs10,
                        'uom':         uom,
                        'qty':         qty,
                        'unit_price':  unit_price,
                        'total':       total,
                        'unit_wt':     unit_wt,
                        'line_wt':     line_wt,
                        'country':     country,
                        'y_block':     by0,
                        'y_block_end': by1,  # bottom of data block
                        'page':        page_num,
                        'description': '',
                        'embedded_desc': embedded_desc,
                    })

            page_items.sort(key=lambda x: x['item_num'])

            # ── 3. Match description lines to items ───────────────────────────
            # Each item gets a *virtual* y position so the midpoint algorithm can
            # distinguish multiple items that share the same data block (and
            # therefore the same raw y_block value).  Items within a shared block
            # are spread evenly across the block's y-range.
            _shared: Dict[float, List[Dict]] = {}
            for _it in page_items:
                _shared.setdefault(_it['y_block'], []).append(_it)
            for _yb, _grp in _shared.items():
                _grp.sort(key=lambda x: x['item_num'])
                _n = len(_grp)
                if _n == 1:
                    _grp[0]['y_virtual'] = _yb
                else:
                    _yb_end = _grp[0].get('y_block_end', _yb)
                    if _yb_end <= _yb + 5:
                        _yb_end = _yb + 14 * _n  # ~14pt per row fallback
                    for _i, _it in enumerate(_grp):
                        # Use i/n (block-start per item) not (i+0.5)/n so that
                        # item[0]'s virtual_y == block top, aligning midpoints
                        # with where desc lines actually fall in the PDF.
                        _it['y_virtual'] = _yb + _i / _n * (_yb_end - _yb)

            # Build lookup: virtual-y → item (one-to-one after spreading)
            y_blocks     = sorted(it['y_virtual'] for it in page_items)
            item_by_vy: Dict[float, Dict] = {it['y_virtual']: it for it in page_items}
            y_block_descs: Dict[float, List[str]] = {yv: [] for yv in y_blocks}

            # Group desc lines by their source block (block_by0)
            from collections import defaultdict as _dd
            desc_block_groups: Dict[float, List[tuple]] = _dd(list)
            for block_by0, line_y, text in desc_lines:
                desc_block_groups[block_by0].append((line_y, text))


            sorted_blks = sorted(desc_block_groups.items())
            for i_blk, (block_by0, block_line_list) in enumerate(sorted_blks):
                if not block_line_list:
                    continue
                block_line_list.sort(key=lambda x: x[0])
                block_min_y = block_line_list[0][0]
                # Use block bbox y1 (bottom of box) not last line's y (top of
                # last line). Last line top can be several pts above block bottom,
                # causing items just below the last line to fall outside coverage.
                block_max_y = desc_block_by1.get(block_by0, block_line_list[-1][0])

                # Don't let a long desc block bleed past the start of the
                # next desc block — stops WIKA-style blocks from claiming
                # items that have their own dedicated desc block just after.
                if i_blk + 1 < len(sorted_blks):
                    _next_lines = sorted_blks[i_blk + 1][1]
                    _next_min_y = min(ly for ly, _ in _next_lines) if _next_lines else float('inf')
                else:
                    _next_min_y = float('inf')
                # Cap coverage at block's physical extent OR the next desc
                # block's start (whichever is lower). Do NOT add LEAD_PT here —
                # adding it lets a short desc block (ending at y=498) absorb
                # the NEXT item (y_virtual=500) into its coverage, which then
                # marks that item as "already covered" so its own desc block
                # later assigns its description to item+1 instead.
                coverage_upper = min(block_max_y, _next_min_y - 0.5)

                # First virtual-y covered by this desc block.
                # Find the FIRST uncovered item whose y_virtual is at or up to
                # LEAD_AFTER below block_min_y. FIRST (not last) is critical:
                # when item 66 and 67 are both within the tolerance window,
                # we must assign to item 66 (the earlier one).
                # Skip already-covered: if a previous desc block already
                # claimed an item (e.g. items 1-3), it is excluded from
                # _cands so the WIKA block doesn't re-grab them.
                LEAD_AFTER = 4.0
                _cands = [yb for yb in y_blocks
                          if yb <= block_min_y + LEAD_AFTER
                          and not y_block_descs[yb]]   # skip already-assigned
                if _cands:
                    first_yb = _cands[0]
                elif y_blocks:
                    # All preceding items already have descriptions; use the
                    # first uncovered item at or after the block start.
                    _later = [yb for yb in y_blocks
                              if not y_block_descs[yb] and yb > block_min_y - LEAD_AFTER]
                    first_yb = _later[0] if _later else None
                else:
                    first_yb = None
                if first_yb is None:
                    continue

                # All item virtual-y values covered up to coverage_upper
                covered = [yb for yb in y_blocks
                           if yb >= first_yb and yb <= coverage_upper]
                if not covered:
                    covered = [first_yb]

                n_cov = len(covered)
                if n_cov == 1:
                    # Only one item — all lines go to it
                    for _, text in block_line_list:
                        y_block_descs[covered[0]].append(text)
                elif block_max_y < covered[0] - LEAD_PT:
                    # Desc block is entirely ABOVE all covered items.
                    # Lines appear in item order → distribute equally.
                    per = max(1, len(block_line_list) // n_cov)
                    for _idx, (_, _text) in enumerate(block_line_list):
                        _ti = min(_idx // per, n_cov - 1)
                        y_block_descs[covered[_ti]].append(_text)
                else:
                    # Desc block spans or is below items → midpoint distribution
                    mids = [(covered[k] + covered[k + 1]) / 2.0
                            for k in range(n_cov - 1)]
                    for line_y, text in block_line_list:
                        target = covered[0]
                        for k, mp in enumerate(mids):
                            if line_y >= mp:
                                target = covered[k + 1]
                        y_block_descs[target].append(text)

            # Assign collected desc lines to each item
            for yv in y_blocks:
                item_by_vy[yv]['description'] = ' '.join(y_block_descs[yv]).strip()

            all_page_items.extend(page_items)

        # ── 4. Convert to standard output format ─────────────────────────────
        all_page_items.sort(key=lambda x: x['item_num'])
        result: List[Dict] = []
        for it in all_page_items:
            # Prefer narrow-column description; else text embedded in the data
            # block (RS622); else stock / item label. Prefix digit-heavy short
            # part codes so _is_valid_item Rule 11 does not drop real lines.
            _sn = it['stock_no']
            _raw_desc = (it.get('description') or '').strip()
            _emb = (it.get('embedded_desc') or '').strip()
            if _raw_desc:
                desc = _raw_desc
            elif _emb:
                desc = _emb
            elif _sn:
                desc = _sn
            else:
                desc = f"Item {it['item_num']}"
            _letters = len(re.findall(r'[a-zA-Z]', desc))
            _digits = len(re.findall(r'\d', desc))
            if _letters < 3 or (len(desc) <= 15 and _digits > len(desc) * 0.6):
                desc = f"Item {it['item_num']}: {desc}" if desc else f"Item {it['item_num']}"
            _net = it.get('line_wt') or it.get('unit_wt') or ''
            result.append({
                'line_number':        str(it['item_num']),
                'stock_number':       it['stock_no'],
                'description':        desc,
                'quantity':           it['qty'],
                'uom':                it['uom'],
                'unit_value':         it['unit_price'],
                'total_value':        it['total'],
                'currency':           currency,
                'commodity_code':     it['hs_code'],
                'country_of_origin':  it['country'],
                'net_weight':         _net,
                'unit_weight':        it.get('unit_wt') or '',
                'hs_code':            it['hs_code'],
                'pages':              [it['page']],
                'confidence':         0.90,
                'needs_review':       False,
                'raw_text':           desc[:200],
            })
        return result


