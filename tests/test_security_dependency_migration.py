"""Regression tests for the PyJWT/pypdf security dependency migration."""

import base64
import importlib
import io
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from pypdf import PdfReader, PdfWriter

risc_router = importlib.import_module("app.modules.risc.router")


def _b64url_uint(value: int) -> str:
    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _rsa_key_and_jwks():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_numbers = private_key.public_key().public_numbers()
    jwks = {
        "keys": [
            {
                "kty": "RSA",
                "use": "sig",
                "alg": "RS256",
                "kid": "test-key",
                "n": _b64url_uint(public_numbers.n),
                "e": _b64url_uint(public_numbers.e),
            }
        ]
    }
    return private_key, jwks


@pytest.mark.asyncio
async def test_risc_accepts_valid_google_rs256_token(monkeypatch):
    private_key, jwks = _rsa_key_and_jwks()

    async def fake_jwks():
        return jwks

    monkeypatch.setattr(risc_router, "_get_google_jwks", fake_jwks)
    claims = {
        "iss": risc_router._GOOGLE_RISC_ISSUER,
        "aud": "test-audience",
        "sub": "google-subject",
        "iat": int(time.time()),
        "events": {},
    }
    token = jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": "test-key"})

    payload = await risc_router._verify_risc_token(token, "test-audience")

    assert payload["sub"] == "google-subject"
    assert payload["aud"] == "test-audience"


@pytest.mark.asyncio
async def test_risc_rejects_wrong_audience(monkeypatch):
    private_key, jwks = _rsa_key_and_jwks()

    async def fake_jwks():
        return jwks

    monkeypatch.setattr(risc_router, "_get_google_jwks", fake_jwks)
    claims = {
        "iss": risc_router._GOOGLE_RISC_ISSUER,
        "aud": "someone-else",
        "sub": "google-subject",
        "iat": int(time.time()),
        "events": {},
    }
    token = jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": "test-key"})

    with pytest.raises(HTTPException):
        await risc_router._verify_risc_token(token, "test-audience")


def test_packet_pdf_merge_uses_pypdf_writer_api():
    from app.modules.case_builder.packet_export import _merge_pdfs

    def blank_pdf() -> bytes:
        out = io.BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=72, height=72)
        writer.write(out)
        return out.getvalue()

    merged = _merge_pdfs([blank_pdf(), blank_pdf()])

    assert merged is not None
    assert merged.startswith(b"%PDF")
    assert len(PdfReader(io.BytesIO(merged)).pages) == 2


def test_intake_text_layer_extracts_pdf_text_with_pypdf():
    from reportlab.pdfgen import canvas

    from app.services.intake_ocr import extract_text_layer

    out = io.BytesIO()
    pdf = canvas.Canvas(out)
    pdf.drawString(
        72,
        720,
        "tenant notice repair inspection lease rent evidence document timeline entry signature date page landlord violation remedy hearing court filing witness photograph receipt ledger",
    )
    pdf.save()

    text = extract_text_layer(out.getvalue(), "notice.pdf")

    assert text is not None
    assert "tenant notice" in text
