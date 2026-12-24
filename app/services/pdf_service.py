"""Lightweight zero-dependency PDF 1.4 generator for usage reports."""


def _pdf_escape(text: str) -> str:
    s = str(text or '')
    # Replace common Unicode punctuation with ASCII equivalents for WinAnsiEncoding
    s = s.replace('\u2022', '-').replace('\u2014', '-').replace('\u2013', '-')
    s = s.encode('latin-1', 'replace').decode('latin-1')
    return s.replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)')


def build_usage_report_pdf(
    title: str,
    subtitle: str,
    filter_summary: str,
    total_spend_str: str,
    provider_rows: list,
    detail_rows: list,
) -> bytes:
    """
    Generate a clean multi-page A4 PDF report containing:
    - Title, subtitle & active filters
    - Provider-wise spend summary table
    - Application/Key daily usage breakdown table
    """
    page_width = 595
    page_height = 842
    margin_x = 40
    top_y = 800
    bottom_y = 48

    pages_streams = []
    current_ops = []
    y = top_y

    def start_new_page():
        nonlocal current_ops, y
        if current_ops:
            pages_streams.append('\n'.join(current_ops))
        current_ops = []
        y = top_y

    def add_text(x: int, y_pos: int, text: str, font: str = 'F1', size: int = 9, color: tuple = (0.12, 0.16, 0.23)):
        r, g, b = color
        current_ops.append(
            f"BT /{font} {size} Tf {r:.2f} {g:.2f} {b:.2f} rg 1 0 0 1 {x} {y_pos} Tm ({_pdf_escape(text)}) Tj ET"
        )

    def add_line(x1: int, y1: int, x2: int, y2: int, width: float = 0.6, color: tuple = (0.85, 0.88, 0.92)):
        r, g, b = color
        current_ops.append(f"{width:.2f} w {r:.2f} {g:.2f} {b:.2f} RG {x1} {y1} m {x2} {y2} l S")

    def ensure_space(needed: int, continuation_header=None):
        nonlocal y
        if y - needed < bottom_y:
            start_new_page()
            if continuation_header:
                continuation_header()

    # Header
    add_text(margin_x, y, title, font='F2', size=16, color=(0.06, 0.11, 0.22))
    y -= 18
    add_text(margin_x, y, subtitle, font='F1', size=9, color=(0.39, 0.45, 0.55))
    y -= 14
    add_text(margin_x, y, f"Filters: {filter_summary}", font='F1', size=9, color=(0.39, 0.45, 0.55))
    y -= 18
    add_text(margin_x, y, f"Total Spend: {total_spend_str}", font='F2', size=11, color=(0.15, 0.39, 0.92))
    y -= 10
    add_line(margin_x, y, page_width - margin_x, y, width=1.0, color=(0.15, 0.39, 0.92))
    y -= 22

    # Section 1: Provider-Wise Summary
    def draw_provider_header():
        nonlocal y
        add_text(margin_x, y, "Provider-Wise Spend Summary", font='F2', size=11, color=(0.06, 0.11, 0.22))
        y -= 16
        add_text(margin_x, y, "Provider", font='F2', size=9)
        add_text(220, y, "Keys", font='F2', size=9)
        add_text(290, y, "Share", font='F2', size=9)
        add_text(420, y, "Total Spend", font='F2', size=9)
        y -= 6
        add_line(margin_x, y, page_width - margin_x, y)
        y -= 13

    draw_provider_header()
    if provider_rows:
        for pr in provider_rows:
            ensure_space(16, draw_provider_header)
            add_text(margin_x, y, str(pr['provider'])[:26], font='F1', size=9)
            add_text(220, y, f"{pr['synced_keys']}/{pr['key_count']}", font='F1', size=9)
            add_text(290, y, f"{pr['share_pct']}%", font='F1', size=9)
            add_text(420, y, str(pr['spend_str']), font='F2', size=9)
            y -= 15
    else:
        add_text(margin_x, y, "No provider usage data for selected filters.", font='F1', size=9, color=(0.45, 0.5, 0.58))
        y -= 15

    y -= 14

    # Section 2: Key & Daily Usage Breakdown
    def draw_detail_header():
        nonlocal y
        add_text(margin_x, y, "Application & Key Usage Breakdown", font='F2', size=11, color=(0.06, 0.11, 0.22))
        y -= 16
        add_text(margin_x, y, "Date", font='F2', size=8)
        add_text(110, y, "Application", font='F2', size=8)
        add_text(215, y, "Key Name", font='F2', size=8)
        add_text(345, y, "Provider", font='F2', size=8)
        add_text(425, y, "Status", font='F2', size=8)
        add_text(485, y, "Spend", font='F2', size=8)
        y -= 6
        add_line(margin_x, y, page_width - margin_x, y)
        y -= 13

    ensure_space(45)
    draw_detail_header()
    if detail_rows:
        for dr in detail_rows:
            ensure_space(15, draw_detail_header)
            add_text(margin_x, y, str(dr['date'])[:12], font='F1', size=8)
            add_text(110, y, str(dr['application'])[:18], font='F1', size=8)
            add_text(215, y, str(dr['key_name'])[:22], font='F1', size=8)
            add_text(345, y, str(dr['provider'])[:13], font='F1', size=8)
            add_text(425, y, str(dr['severity'])[:10], font='F1', size=8)
            add_text(485, y, str(dr['spend_str'])[:16], font='F2', size=8)
            y -= 14
    else:
        add_text(margin_x, y, "No daily usage records match the selected filters.", font='F1', size=9, color=(0.45, 0.5, 0.58))
        y -= 14

    if current_ops:
        pages_streams.append('\n'.join(current_ops))

    # Assemble PDF objects
    objects = []
    # 1: Catalog, 2: Pages, 3: Helvetica, 4: Helvetica-Bold
    objects.append(b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")

    page_obj_ids = []
    next_id = 5
    page_entries = []
    for stream_text in pages_streams:
        content_bytes = stream_text.encode('latin-1', 'replace')
        page_id = next_id
        content_id = next_id + 1
        next_id += 2
        page_obj_ids.append(page_id)
        page_entries.append((page_id, content_id, content_bytes))

    kids_str = ' '.join(f"{pid} 0 R" for pid in page_obj_ids)
    objects.append(f"2 0 obj\n<< /Type /Pages /Kids [ {kids_str} ] /Count {len(page_obj_ids)} >>\nendobj\n".encode('ascii'))
    objects.append(b"3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n")
    objects.append(b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>\nendobj\n")

    for page_id, content_id, content_bytes in page_entries:
        page_obj = (
            f"{page_id} 0 obj\n"
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {page_width} {page_height}] "
            f"/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> /Contents {content_id} 0 R >>\n"
            f"endobj\n"
        ).encode('ascii')
        content_obj = (
            f"{content_id} 0 obj\n<< /Length {len(content_bytes)} >>\nstream\n".encode('ascii')
            + content_bytes
            + b"\nendstream\nendobj\n"
        )
        objects.append(page_obj)
        objects.append(content_obj)

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)

    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n".encode('ascii'))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode('ascii'))
    out.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode('ascii')
    )
    return bytes(out)
