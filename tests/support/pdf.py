"""What the PDF preview tests open: a small document and the app's own PDF.js files."""
from __future__ import annotations

import base64
import subprocess
from pathlib import Path

_WEB = Path(__file__).resolve().parents[2] / "apps/web"


def pdfjs_assets(directory: Path) -> Path:
    """The PDF.js files the app serves under ``/document-assets/pdfjs/``, prepared into
    ``directory`` by the script its build runs."""
    subprocess.run(["node", str(_WEB / "scripts/runtime/prepare-document-assets.mjs"), str(directory)], check=True)
    return directory / "pdfjs"


def outlined_pdf(media_box=b"0 0 400 500"):
    """Small deterministic PDF with a public outline destination on page two."""
    content = b"BT /F1 18 Tf 40 400 Td (Paper reading fixture) Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R /Outlines 8 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 400 500] /Resources << /Font << /F1 5 0 R >> >> /Contents 6 0 R >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 400 500] /Resources << /Font << /F1 5 0 R >> >> /Contents 7 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream",
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream",
        b"<< /Type /Outlines /First 9 0 R /Last 9 0 R /Count 1 >>",
        b"<< /Title (Methods) /Parent 8 0 R /Dest [4 0 R /Fit] >>",
    ]
    objects = [obj.replace(b"0 0 400 500", media_box) for obj in objects]
    data = bytearray(b"%PDF-1.7\n")
    offsets = []
    for index, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(f"{index} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = len(data)
    data.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        data.extend(f"{offset:010d} 00000 n \n".encode())
    data.extend(f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode())
    return base64.b64encode(data).decode()
