"""Content coding for validated standalone bracket summaries only."""

from __future__ import annotations

from functools import lru_cache
import gzip
import re
from typing import Literal

from fastapi import HTTPException, Request, Response
from pydantic import TypeAdapter

from apps.platform_api.app.api.schemas import TournamentBracketResponse


_SUMMARY = TypeAdapter(TournamentBracketResponse)
_MIN_GZIP_BYTES = 4096
_MAX_CACHED_BYTES = 128 * 1024
_QUALITY = re.compile(r"q\s*=\s*(0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?)")
SummaryEncoding = Literal["identity", "gzip", "gzip-only"]


def summary_encoding(request: Request) -> SummaryEncoding:
    """Honor explicit exclusions over wildcards across repeated header lines."""
    weights: dict[str, float] = {}
    for header in request.headers.getlist("accept-encoding"):
        for item in header.lower().split(","):
            coding, separator, parameter = item.partition(";")
            coding = coding.strip()
            if coding not in {"identity", "gzip", "*"}:
                continue
            quality = 1.0
            if separator:
                match = _QUALITY.fullmatch(parameter.strip())
                quality = float(match[1]) if match else 0.0
            weights[coding] = min(weights.get(coding, 1.0), quality)

    gzip_quality = weights.get("gzip", weights.get("*", 0.0))
    identity = weights.get("identity")
    if identity == 0 or (identity is None and weights.get("*") == 0):
        if gzip_quality:
            return "gzip-only"
        raise HTTPException(status_code=406, detail="No acceptable bracket content encoding.")
    if gzip_quality and (identity is None or gzip_quality >= identity):
        return "gzip"
    return "identity"


def _compress(payload: bytes) -> bytes:
    return gzip.compress(payload, compresslevel=1, mtime=0)


# Cache only the compression operation. A hit requires identical validated
# public viewer bytes after the current request's authorization and read.
_compress_public = lru_cache(maxsize=32)(_compress)


def encoded_bracket_summary(
    bracket: TournamentBracketResponse,
    *,
    encoding: SummaryEncoding,
    headers: dict[str, str],
    public: bool,
) -> Response:
    payload = _SUMMARY.dump_json(bracket)
    if encoding == "gzip-only" or (encoding == "gzip" and len(payload) >= _MIN_GZIP_BYTES):
        reusable = public and not bracket.can_manage and len(payload) <= _MAX_CACHED_BYTES
        payload = _compress_public(payload) if reusable else _compress(payload)
        headers["Content-Encoding"] = "gzip"
    return Response(content=payload, media_type="application/json", headers=headers)
