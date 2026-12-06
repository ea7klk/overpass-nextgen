"""Response compression.

A country-scale ``out geom`` answer is about 12 MiB of JSON, nearly all of it
coordinates. Measured on the real Germany query (12.39 MiB):

    gzip -6      2.23 MiB   18.0%   272 ms
    brotli q4    2.08 MiB   16.8%   190 ms

Brotli wins on both size and time here, so it is preferred whenever the client
offers it; gzip stays as the universal fallback because some clients still send
only that.

``Vary: Accept-Encoding`` is set unconditionally. Without it a shared cache can
hand a brotli body to a client that cannot decode it, which presents as a blank
page rather than an error.

Compression is CPU-bound and must run in the threadpool: 190 ms inline on the
event loop is the same serialisation defect the database work already had.
"""

from __future__ import annotations

import gzip

import brotli

# Below this, the framing overhead outweighs the saving -- a 60-byte
# {"remark": ...} body would grow.
MIN_SIZE = 1024

# Preference order. Brotli first for the measured reasons above.
SUPPORTED = ("br", "gzip")


def parse_accept_encoding(header: str | None) -> dict[str, float]:
    """{'gzip': 1.0, 'br': 0.5, ...} with q-values resolved.

    Absent q means 1.0; q=0 means explicitly refused. Wildcards are ignored
    because the two encodings here are always named in practice, and guessing
    at ``*`` would be inventing a preference the client did not state.
    """
    if not header:
        return {}
    out: dict[str, float] = {}
    for part in header.split(","):
        piece = part.strip()
        if not piece:
            continue
        name, _, params = piece.partition(";")
        name = name.strip().lower()
        q = 1.0
        for param in params.split(";"):
            param = param.strip()
            if param.startswith("q="):
                try:
                    q = float(param[2:])
                except ValueError:
                    q = 0.0
        if name != "identity" and name != "*":
            out[name] = q
    return out


def choose_encoding(header: str | None) -> str | None:
    """The best encoding this client accepts, or None to send plain bytes."""
    accepted = parse_accept_encoding(header)
    best, best_q = None, 0.0
    for name in SUPPORTED:
        q = accepted.get(name, 0.0)
        if q > best_q:
            best, best_q = name, q
    return best


def compress(algorithm: str, body: bytes) -> bytes:
    """Compress ``body``. Called from a worker thread, never the event loop."""
    if algorithm == "br":
        # quality 4 is the knee of the curve for this data: quality 6 saves a
        # further 8% and costs another 100 ms, which is not worth the latency.
        return brotli.compress(body, quality=4)
    if algorithm == "gzip":
        return gzip.compress(body, 6, mtime=0)
    raise ValueError(f"unknown encoding {algorithm!r}")
