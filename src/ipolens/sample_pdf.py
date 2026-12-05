"""Write a tiny text PDF for local demos. The bytes are synthetic."""

import sys
from pathlib import Path


def _escape(line: str) -> str:
    encoded = line.encode("latin-1", "replace").decode("latin-1")
    return encoded.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def make_text_pdf(pages: list[str]) -> bytes:
    """One string per page. Newlines in the string become separate lines."""
    if not pages:
        raise ValueError("at least one page is required")
    page_lines = [text.split("\n") if text else [""] for text in pages]

    bodies: dict[int, bytes] = {}
    bodies[3] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
    kids: list[int] = []
    next_id = 4
    for lines in page_lines:
        page_id = next_id
        content_id = next_id + 1
        next_id += 2
        kids.append(page_id)
        commands = ["BT", "/F1 12 Tf", "72 740 Td"]
        for index, line in enumerate(lines):
            if index:
                commands.append("0 -16 Td")
            commands.append(f"({_escape(line)}) Tj")
        commands.append("ET")
        stream = "\n".join(commands).encode("latin-1")
        bodies[content_id] = f"<< /Length {len(stream)} >>\n".encode() + b"stream\n" + stream + b"\nendstream"
        bodies[page_id] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Contents {content_id} 0 R /Resources << /Font << /F1 3 0 R >> >> >>"
        ).encode()

    kid_refs = " ".join(f"{kid} 0 R" for kid in kids)
    bodies[2] = f"<< /Type /Pages /Count {len(kids)} /Kids [{kid_refs}] >>".encode()
    bodies[1] = b"<< /Type /Catalog /Pages 2 0 R >>"

    count = max(bodies)
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number in range(1, count + 1):
        offsets.append(len(out))
        out.extend(f"{number} 0 obj\n".encode())
        out.extend(bodies[number])
        out.extend(b"\nendobj\n")
    xref_at = len(out)
    out.extend(f"xref\n0 {count + 1}\n".encode())
    out.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        out.extend(f"{offset:010d} 00000 n \n".encode())
    out.extend(f"trailer << /Size {count + 1} /Root 1 0 R >>\nstartxref\n{xref_at}\n%%EOF\n".encode())
    return bytes(out)


def make_blank_pdf() -> bytes:
    """A one-page PDF with no text and no image. The parser records no_text."""
    bodies = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        3: b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>",
    }
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number in range(1, 4):
        offsets.append(len(out))
        out.extend(f"{number} 0 obj\n".encode())
        out.extend(bodies[number])
        out.extend(b"\nendobj\n")
    xref_at = len(out)
    out.extend(b"xref\n0 4\n")
    out.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        out.extend(f"{offset:010d} 00000 n \n".encode())
    out.extend(f"trailer << /Size 4 /Root 1 0 R >>\nstartxref\n{xref_at}\n%%EOF\n".encode())
    return bytes(out)


def main(argv: list[str]) -> None:
    from ipolens.sample_prospectus import rhp_pages

    destination = Path(argv[1] if len(argv) > 1 else "sample-rhp.pdf")
    payload = make_text_pdf(rhp_pages())
    destination.write_bytes(payload)
    print(destination)


if __name__ == "__main__":
    main(sys.argv)
