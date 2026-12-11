"""Synthetic source documents for the isolated demo deployment."""

import base64
from datetime import UTC, datetime, timedelta

_DOCUMENTS = {
    "demo/northstar-contract.pdf": (
        "NORTHSTAR CLOUD - SAMPLE SERVICE AGREEMENT",
        "Customer: Linden Systems (fictional)",
        "Product: Northstar Workspace Enterprise",
        "100 seats at USD 100 per seat per month.",
        "The agreement renews annually unless notice is given 30 days before renewal.",
        "This document and all parties are fictional demo data.",
    ),
    "demo/northstar-invoice.pdf": (
        "NORTHSTAR CLOUD - SAMPLE INVOICE INV-NS-1001",
        "Customer: Linden Systems (fictional)",
        "Northstar Workspace Enterprise: 100 seats at USD 120 per seat.",
        "Total: USD 12,000.00",
        "The agreement specifies USD 100 per seat, a USD 2,000 difference.",
        "This document and all parties are fictional demo data.",
    ),
}


def _sample_pdf(lines: tuple[str, ...]) -> bytes:
    """Create a small, valid PDF containing the supplied synthetic text."""
    commands = ["BT", "/F1 13 Tf", "50 750 Td"]
    for index, line in enumerate(lines):
        if index:
            commands.append("0 -28 Td")
        escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        commands.append(f"({escaped}) Tj")
    commands.append("ET")
    stream = "\n".join(commands).encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
    ]
    output = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for index, obj in enumerate(objects, 1):
        offsets.append(len(output))
        output.extend(f"{index} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref_offset = len(output)
    output.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        output.extend(f"{offset:010d} 00000 n \n".encode())
    trailer = f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n"
    output.extend(trailer.encode())
    return bytes(output)


class DemoDocumentStorage:
    """Read only bundled synthetic PDFs, with no cloud credentials."""

    def download_bytes(self, *, bucket: str, key: str) -> bytes | None:
        """Return a synthetic PDF for a known key."""
        del bucket
        lines = _DOCUMENTS.get(key)
        return _sample_pdf(lines) if lines else None

    def generate_download_url(
        self, *, bucket: str, key: str, expires_secs: int
    ) -> tuple[str, datetime]:
        """Return a self-contained URL for the public synthetic document."""
        content = self.download_bytes(bucket=bucket, key=key)
        if content is None:
            raise ValueError("Unknown demo document")
        encoded = base64.b64encode(content).decode("ascii")
        return f"data:application/pdf;base64,{encoded}", datetime.now(UTC) + timedelta(
            seconds=expires_secs
        )
