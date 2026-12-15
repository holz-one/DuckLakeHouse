"""
Offline RFC 6238 TOTP Authenticator & ISO-18004 QR Generator (shared with BasedKnowlege).

Zero external network dependencies: designed for air-gapped / local AI deployments.
Compatible with Aegis, Ente Auth, Google Authenticator, 2FAS, FreeOTP, Bitwarden,
KeePassXC, and any standard TOTP Authenticator app.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from typing import List, Optional, Tuple
from urllib.parse import quote


# ─────────────────────────────────────────────────────────────────────────────
# RFC 4226 (HOTP) & RFC 6238 (TOTP)
# ─────────────────────────────────────────────────────────────────────────────


def generate_totp_secret(n_bytes: int = 20) -> str:
    """Generate a cryptographically random Base32-encoded TOTP secret (default 160-bit)."""
    raw = secrets.token_bytes(n_bytes)
    return base64.b32encode(raw).decode("ascii").rstrip("=")


def format_secret_grouped(secret_b32: str, group_size: int = 4) -> str:
    """Format a Base32 secret into readable groups (e.g. 'JBSW Y3DP EHPK 3PXP')."""
    clean = secret_b32.strip().replace(" ", "").upper()
    return " ".join(clean[i:i + group_size] for i in range(0, len(clean), group_size))


def _decode_base32_secret(secret_b32: str) -> bytes:
    """Normalize and decode Base32 TOTP secret (handles spaces, lowercase, missing '=')."""
    clean = "".join(secret_b32.strip().split()).upper()
    pad_len = (-len(clean)) % 8
    return base64.b32decode(clean + ("=" * pad_len), casefold=True)


def generate_hotp(secret_b32: str, counter: int, digits: int = 6) -> str:
    """Compute an RFC 4226 HOTP code for the given counter."""
    key = _decode_base32_secret(secret_b32)
    msg = counter.to_bytes(8, "big")
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = (
        ((digest[offset] & 0x7F) << 24)
        | ((digest[offset + 1] & 0xFF) << 16)
        | ((digest[offset + 2] & 0xFF) << 8)
        | (digest[offset + 3] & 0xFF)
    )
    return str(code_int % (10 ** digits)).zfill(digits)


def current_totp_step(period: int = 30, for_time: Optional[float] = None) -> int:
    """Return the integer TOTP time-step counter."""
    ts = time.time() if for_time is None else float(for_time)
    return int(ts // period)


def generate_totp(
    secret_b32: str,
    period: int = 30,
    digits: int = 6,
    for_time: Optional[float] = None,
) -> str:
    """Compute the current RFC 6238 TOTP code."""
    step = current_totp_step(period=period, for_time=for_time)
    return generate_hotp(secret_b32, step, digits=digits)


def verify_totp(
    secret_b32: str,
    code: str,
    period: int = 30,
    digits: int = 6,
    window: int = 1,
    last_used_step: Optional[int] = None,
    for_time: Optional[float] = None,
) -> Tuple[bool, Optional[int]]:
    """
    Verify a user-supplied TOTP code with clock-drift window & anti-replay guard.

    Args:
        secret_b32: User's Base32 TOTP secret.
        code: 6-digit code entered by user.
        period: Time step in seconds (standard 30).
        digits: Number of digits (standard 6).
        window: Allowed step drift (+/- window steps; default 1 = +/-30s).
        last_used_step: Previous accepted time-step to reject replay attacks.
        for_time: Optional Unix timestamp override for deterministic tests.

    Returns:
        (is_valid, matched_step)
    """
    clean_code = "".join(ch for ch in (code or "") if ch.isdigit())
    if len(clean_code) != digits:
        return False, None

    now_step = current_totp_step(period=period, for_time=for_time)
    for delta in range(-window, window + 1):
        step = now_step + delta
        if step < 0:
            continue
        if last_used_step is not None and step <= last_used_step:
            continue
        expected = generate_hotp(secret_b32, step, digits=digits)
        if hmac.compare_digest(clean_code, expected):
            return True, step

    return False, None


def build_otpauth_uri(
    email: str,
    secret_b32: str,
    issuer: str = "DuckLakeHouse",
    digits: int = 6,
    period: int = 30,
) -> str:
    """Build standard otpauth:// URI for Authenticator apps (100% offline)."""
    clean_secret = "".join(secret_b32.strip().split()).upper()
    label = f"{quote(issuer)}:{quote(email)}"
    return (
        f"otpauth://totp/{label}"
        f"?secret={clean_secret}"
        f"&issuer={quote(issuer)}"
        f"&algorithm=SHA1"
        f"&digits={digits}"
        f"&period={period}"
    )


# ─────────────────────────────────────────────────────────────────────────────
# Offline QR Code Generation
# ─────────────────────────────────────────────────────────────────────────────

# Pure-Python ISO/IEC 18004 QR Code Encoder (Versions 1-9, Byte mode, ECC Level M)
_GF_EXP = [0] * 512
_GF_LOG = [0] * 256


def _init_gf() -> None:
    x = 1
    for i in range(255):
        _GF_EXP[i] = x
        _GF_LOG[x] = i
        x <<= 1
        if x & 0x100:
            x ^= 0x11D
    for i in range(255, 512):
        _GF_EXP[i] = _GF_EXP[i - 255]


_init_gf()


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_gen_poly(deg: int) -> List[int]:
    poly = [1]
    for i in range(deg):
        next_poly = [0] * (len(poly) + 1)
        g = _GF_EXP[i]
        for j, c in enumerate(poly):
            next_poly[j] ^= c
            next_poly[j + 1] ^= _gf_mul(c, g)
        poly = next_poly
    return poly


def _rs_remainder(data: List[int], ec_len: int) -> List[int]:
    gen = _rs_gen_poly(ec_len)
    msg = list(data) + [0] * ec_len
    for i in range(len(data)):
        coef = msg[i]
        if coef != 0:
            for j in range(1, len(gen)):
                msg[i + j] ^= _gf_mul(gen[j], coef)
    return msg[len(data):]


# Level M specs: (version, size, [(num_blocks, data_cw_per_block, ec_cw_per_block), ...], align_centers)
_QR_SPECS_M = [
    (1, 21, [(1, 16, 10)], []),
    (2, 25, [(1, 28, 16)], [6, 18]),
    (3, 29, [(1, 44, 26)], [6, 22]),
    (4, 33, [(2, 32, 18)], [6, 26]),
    (5, 37, [(2, 43, 24)], [6, 30]),
    (6, 41, [(4, 27, 16)], [6, 34]),
    (7, 45, [(4, 31, 18)], [6, 22, 38]),
    (8, 49, [(2, 38, 22), (2, 39, 22)], [6, 24, 42]),
    (9, 53, [(3, 36, 22), (2, 37, 22)], [6, 26, 46]),
]

_REMINDER_BITS = {1: 0, 2: 7, 3: 7, 4: 7, 5: 7, 6: 7, 7: 0, 8: 0, 9: 0}

_VERSION_INFO = {
    7: 0x07C94,
    8: 0x085BC,
    9: 0x09A99,
}


def _pure_python_qr_matrix(payload_str: str) -> List[List[int]]:
    raw_bytes = payload_str.encode("utf-8")
    n_bytes = len(raw_bytes)

    chosen_spec = None
    for spec in _QR_SPECS_M:
        ver, size, groups, aligns = spec
        total_data_cw = sum(cnt * d_cw for cnt, d_cw, _ in groups)
        # Byte mode: 4 bits mode + 8 bits len (versions 1-9) + n*8 payload + 4 bits terminator
        cap_bytes = (total_data_cw * 8 - 12) // 8
        if n_bytes <= cap_bytes:
            chosen_spec = spec
            break

    if chosen_spec is None:
        raise ValueError("Payload too long for fallback pure-Python QR encoder")

    ver, size, groups, aligns = chosen_spec
    total_data_cw = sum(cnt * d_cw for cnt, d_cw, _ in groups)

    # Encode bit stream (Mode 0100, length 8-bit, payload, terminator, pad bytes)
    bits: List[int] = [0, 1, 0, 0]
    for b_idx in range(7, -1, -1):
        bits.append((n_bytes >> b_idx) & 1)
    for byte in raw_bytes:
        for b_idx in range(7, -1, -1):
            bits.append((byte >> b_idx) & 1)

    max_bits = total_data_cw * 8
    for _ in range(min(4, max_bits - len(bits))):
        bits.append(0)
    while len(bits) % 8 != 0:
        bits.append(0)

    pad_cycle = [0xEC, 0x11]
    p_idx = 0
    while len(bits) < max_bits:
        pv = pad_cycle[p_idx % 2]
        for b_idx in range(7, -1, -1):
            bits.append((pv >> b_idx) & 1)
        p_idx += 1

    data_codewords = [
        sum(bits[i + k] << (7 - k) for k in range(8))
        for i in range(0, len(bits), 8)
    ]

    # Split into blocks and compute Reed-Solomon EC codewords
    data_blocks: List[List[int]] = []
    ec_blocks: List[List[int]] = []
    pos = 0
    for cnt, d_cw, e_cw in groups:
        for _ in range(cnt):
            blk = data_codewords[pos:pos + d_cw]
            pos += d_cw
            data_blocks.append(blk)
            ec_blocks.append(_rs_remainder(blk, e_cw))

    # Interleave codewords
    interleaved: List[int] = []
    max_d = max(len(b) for b in data_blocks)
    for i in range(max_d):
        for blk in data_blocks:
            if i < len(blk):
                interleaved.append(blk[i])
    max_e = max(len(b) for b in ec_blocks)
    for i in range(max_e):
        for eblk in ec_blocks:
            if i < len(eblk):
                interleaved.append(eblk[i])

    out_bits: List[int] = []
    for cw in interleaved:
        for b_idx in range(7, -1, -1):
            out_bits.append((cw >> b_idx) & 1)
    out_bits.extend([0] * _REMINDER_BITS[ver])

    # Build module grid (-1 = unreserved data slot, 0/1 = light/dark fixed or masked)
    grid = [[-1] * size for _ in range(size)]
    is_func = [[False] * size for _ in range(size)]

    def set_func(r: int, c: int, val: int) -> None:
        if 0 <= r < size and 0 <= c < size:
            grid[r][c] = val
            is_func[r][c] = True

    def place_finder(r0: int, c0: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = r0 + dr, c0 + dc
                if not (0 <= r < size and 0 <= c < size):
                    continue
                if dr in (-1, 7) or dc in (-1, 7):
                    set_func(r, c, 0)
                elif dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4):
                    set_func(r, c, 1)
                else:
                    set_func(r, c, 0)

    place_finder(0, 0)
    place_finder(0, size - 7)
    place_finder(size - 7, 0)

    # Alignment patterns
    if aligns:
        for ar in aligns:
            for ac in aligns:
                if (ar == aligns[0] and ac == aligns[0]) or (ar == aligns[0] and ac == aligns[-1]) or (ar == aligns[-1] and ac == aligns[0]):
                    continue
                for dr in range(-2, 3):
                    for dc in range(-2, 3):
                        val = 1 if (abs(dr) == 2 or abs(dc) == 2 or (dr == 0 and dc == 0)) else 0
                        set_func(ar + dr, ac + dc, val)

    # Timing patterns
    for i in range(8, size - 8):
        val = 1 if (i % 2 == 0) else 0
        if not is_func[6][i]:
            set_func(6, i, val)
        if not is_func[i][6]:
            set_func(i, 6, val)

    # Dark module & format info placeholders
    set_func(size - 8, 8, 1)
    for i in range(9):
        if i != 6:
            set_func(8, i, 0)
            set_func(i, 8, 0)
    for i in range(8):
        set_func(8, size - 1 - i, 0)
        if i < 7:
            set_func(size - 1 - i, 8, 0)

    # Version info for v >= 7
    if ver in _VERSION_INFO:
        vbits = _VERSION_INFO[ver]
        for i in range(18):
            bit = (vbits >> i) & 1
            r = i // 3
            c = size - 11 + (i % 3)
            set_func(r, c, bit)
            set_func(c, r, bit)

    # Zigzag data placement
    bit_idx = 0
    upward = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for dc in (0, -1):
                c = col + dc
                if not is_func[r][c]:
                    grid[r][c] = out_bits[bit_idx] if bit_idx < len(out_bits) else 0
                    bit_idx += 1
        col -= 2
        upward = not upward

    # Format info (Level M = 00) XOR 0x5412 with BCH(15,5)
    def calc_format_bits(mask_id: int) -> int:
        data_f = (0b00 << 3) | mask_id  # ECC M is 00
        d = data_f << 10
        rem = d
        for shift in range(4, -1, -1):
            if rem & (1 << (shift + 10)):
                rem ^= 0x537 << shift
        return ((data_f << 10) | rem) ^ 0x5412

    def mask_fn(m: int, r: int, c: int) -> bool:
        if m == 0:
            return (r + c) % 2 == 0
        if m == 1:
            return r % 2 == 0
        if m == 2:
            return c % 3 == 0
        if m == 3:
            return (r + c) % 3 == 0
        if m == 4:
            return ((r // 2) + (c // 3)) % 2 == 0
        if m == 5:
            return ((r * c) % 2) + ((r * c) % 3) == 0
        if m == 6:
            return (((r * c) % 2) + ((r * c) % 3)) % 2 == 0
        return (((r + c) % 2) + ((r * c) % 3)) % 2 == 0

    best_mask = 0
    best_score = 10**9
    best_mat = None

    for m_id in range(8):
        cand = [row[:] for row in grid]
        for r in range(size):
            for c in range(size):
                if not is_func[r][c] and mask_fn(m_id, r, c):
                    cand[r][c] ^= 1

        fbits = calc_format_bits(m_id)
        # Place format info
        coords1 = [(8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8), (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8)]
        coords2 = [(size - 1, 8), (size - 2, 8), (size - 3, 8), (size - 4, 8), (size - 5, 8), (size - 6, 8), (size - 7, 8), (8, size - 8), (8, size - 7), (8, size - 6), (8, size - 5), (8, size - 4), (8, size - 3), (8, size - 2), (8, size - 1)]
        for i in range(15):
            b = (fbits >> (14 - i)) & 1
            r1, c1 = coords1[i]
            cand[r1][c1] = b
            r2, c2 = coords2[i]
            cand[r2][c2] = b

        # Simple penalty evaluation (N1 runs + N3 ratio)
        dark = sum(sum(row) for row in cand)
        penalty = abs(dark * 100 // (size * size) - 50) * 2
        for r in range(size):
            run = 1
            for c in range(1, size):
                if cand[r][c] == cand[r][c - 1]:
                    run += 1
                    if run == 5:
                        penalty += 3
                    elif run > 5:
                        penalty += 1
                else:
                    run = 1
        for c in range(size):
            run = 1
            for r in range(1, size):
                if cand[r][c] == cand[r - 1][c]:
                    run += 1
                    if run == 5:
                        penalty += 3
                    elif run > 5:
                        penalty += 1
                else:
                    run = 1

        if penalty < best_score:
            best_score = penalty
            best_mask = m_id
            best_mat = cand

    return best_mat or grid


def render_qr_terminal(data: str, border: int = 4) -> str:
    """Render a QR code for the terminal, packing two rows into each line of half blocks."""
    matrix = _pure_python_qr_matrix(data)
    size = len(matrix) + border * 2
    grid = [[0] * size for _ in range(size + size % 2)]
    for r, row in enumerate(matrix):
        for c, val in enumerate(row):
            grid[r + border][c + border] = val
    # Explicit black-on-white colours so it scans on both dark and light terminals
    chars = {(0, 0): " ", (1, 0): "\u2580", (0, 1): "\u2584", (1, 1): "\u2588"}
    return "\n".join(
        "\x1b[30;107m" + "".join(chars[(t, b)] for t, b in zip(grid[r], grid[r + 1])) + "\x1b[0m"
        for r in range(0, len(grid), 2)
    )
