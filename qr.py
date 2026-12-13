# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""A small QR code maker (ISO/IEC 18004), for showing authenticator app links to scan.

Only what that needs: byte mode, error correction level M, versions 1-10 (up to 213 bytes).
encode(text) gives a square list of rows of booleans (True = dark), without the quiet zone.
Only the standard library is used.
"""

# version: (error correction codewords per block, [(blocks, data codewords per block), ...]) at level M
_BLOCKS = {
    1: (10, [(1, 16)]), 2: (16, [(1, 28)]), 3: (26, [(1, 44)]), 4: (18, [(2, 32)]),
    5: (24, [(2, 43)]), 6: (16, [(4, 27)]), 7: (18, [(4, 31)]), 8: (22, [(2, 38), (2, 39)]),
    9: (22, [(3, 36), (2, 37)]), 10: (26, [(4, 43), (1, 44)]),
}
_ALIGN = {1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34],
          7: [6, 22, 38], 8: [6, 24, 42], 9: [6, 26, 46], 10: [6, 28, 50]}
_REMAINDER = {1: 0, 2: 7, 3: 7, 4: 7, 5: 7, 6: 7, 7: 0, 8: 0, 9: 0, 10: 0}
_ECC_M = 0b00

# ---- arithmetic in GF(256), for the error correction codewords ----
_EXP = [0] * 512
_LOG = [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _x
    _LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def _mul(a, b):
    """a times b in GF(256)."""
    return 0 if a == 0 or b == 0 else _EXP[_LOG[a] + _LOG[b]]


def _generator(n):
    """The Reed-Solomon generator polynomial of degree n (highest power first)."""
    g = [1]
    for i in range(n):
        g = [a ^ _mul(b, _EXP[i]) for a, b in zip(g + [0], [0] + g)]
    return g


def rs_ecc(data, n):
    """The n error correction codewords for a block of data codewords."""
    gen = _generator(n)
    rem = list(data) + [0] * n
    for i in range(len(data)):
        c = rem[i]
        if c:
            for j in range(1, n + 1):
                rem[i + j] ^= _mul(gen[j], c)
    return rem[len(data):]


def _bch(value, poly, bits):
    """value followed by its BCH check bits (poly has bits+1 bits)."""
    v = value << bits
    top = poly.bit_length() - 1
    while v.bit_length() > top:
        v ^= poly << (v.bit_length() - poly.bit_length())
    return (value << bits) | v


def format_bits(mask):
    """The 15 format information bits for level M and a mask."""
    return _bch((_ECC_M << 3) | mask, 0x537, 10) ^ 0x5412


def version_bits(version):
    """The 18 version information bits (versions 7 and up)."""
    return _bch(version, 0x1F25, 12)


def capacity(version):
    """How many bytes of text fit in a version."""
    data = sum(n * k for n, k in _BLOCKS[version][1])
    count_bits = 8 if version < 10 else 16
    return (data * 8 - 4 - count_bits) // 8


def _codewords(data, version):
    """The data with mode, length, terminator and padding, then error correction, interleaved."""
    ecc_n, groups = _BLOCKS[version]
    total = sum(n * k for n, k in groups)
    bits = []

    def put(v, n):
        """Append v as n bits."""
        bits.extend((v >> (n - 1 - i)) & 1 for i in range(n))
    put(0b0100, 4)
    put(len(data), 8 if version < 10 else 16)
    for b in data:
        put(b, 8)
    put(0, min(4, total * 8 - len(bits)))
    while len(bits) % 8:
        bits.append(0)
    words = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
    pad = [0xEC, 0x11]
    while len(words) < total:
        words.append(pad[0])
        pad.reverse()
    blocks, pos = [], 0
    for n, k in groups:
        for _ in range(n):
            blocks.append(words[pos:pos + k])
            pos += k
    eccs = [rs_ecc(b, ecc_n) for b in blocks]
    out = []
    for i in range(max(len(b) for b in blocks)):
        out.extend(b[i] for b in blocks if i < len(b))
    for i in range(ecc_n):
        out.extend(e[i] for e in eccs)
    return out


def _masked(mask, r, c):
    """True where the mask flips a module."""
    return [
        (r + c) % 2 == 0, r % 2 == 0, c % 3 == 0, (r + c) % 3 == 0,
        (r // 2 + c // 3) % 2 == 0, (r * c) % 2 + (r * c) % 3 == 0,
        ((r * c) % 2 + (r * c) % 3) % 2 == 0, ((r + c) % 2 + (r * c) % 3) % 2 == 0,
    ][mask]


class _Matrix:
    """The modules being drawn, and which ones are fixed patterns (not data)."""

    def __init__(self, version):
        """An empty symbol for a version, with its fixed patterns drawn."""
        self.version = version
        self.size = n = 17 + 4 * version
        self.dark = [[False] * n for _ in range(n)]
        self.fixed = [[False] * n for _ in range(n)]
        for r, c in ((0, 0), (0, n - 7), (n - 7, 0)):
            self._finder(r, c)
        for i in range(8, n - 8):
            self.set(6, i, i % 2 == 0)
            self.set(i, 6, i % 2 == 0)
        pos = _ALIGN[version]
        last = len(pos) - 1
        for i, r in enumerate(pos):
            for j, c in enumerate(pos):
                if (i, j) not in ((0, 0), (0, last), (last, 0)):   # not over a finder
                    for dr in range(-2, 3):
                        for dc in range(-2, 3):
                            self.set(r + dr, c + dc, max(abs(dr), abs(dc)) != 1)
        self.set(n - 8, 8, True)          # the dark module
        self.format(0)                    # reserve the format areas
        if version >= 7:
            v = version_bits(version)
            for i in range(18):
                bit = (v >> i) & 1 == 1
                self.set(n - 11 + i % 3, i // 3, bit)
                self.set(i // 3, n - 11 + i % 3, bit)

    def set(self, r, c, dark):
        """Draw a fixed module."""
        self.dark[r][c] = dark
        self.fixed[r][c] = True

    def _finder(self, top, left):
        """A finder pattern with its light separator."""
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if 0 <= r < self.size and 0 <= c < self.size:
                    inside = 0 <= dr <= 6 and 0 <= dc <= 6
                    ring = dr in (0, 6) or dc in (0, 6)
                    core = 2 <= dr <= 4 and 2 <= dc <= 4
                    self.set(r, c, inside and (ring or core))

    def format(self, mask):
        """Draw the format information for a mask (both copies)."""
        n = self.size
        f = format_bits(mask)
        for i in range(15):
            bit = (f >> i) & 1 == 1
            # the copy around the top-left finder
            if i < 6:
                self.set(i, 8, bit)
            elif i < 8:
                self.set(i + 1, 8, bit)
            elif i == 8:
                self.set(8, 7, bit)
            else:
                self.set(8, 14 - i, bit)
            # the copy split between the other two finders
            if i < 8:
                self.set(8, n - 1 - i, bit)
            else:
                self.set(n - 15 + i, 8, bit)
        self.set(n - 8, 8, True)

    def place(self, words):
        """Lay the codewords out in the zigzag order, upwards and downwards in 2-wide columns."""
        n = self.size
        bits = [(w >> (7 - i)) & 1 for w in words for i in range(8)]
        bits += [0] * _REMAINDER[self.version]
        i = 0
        c = n - 1
        upward = True
        while c > 0:
            if c == 6:
                c -= 1
            rows = range(n - 1, -1, -1) if upward else range(n)
            for r in rows:
                for cc in (c, c - 1):
                    if not self.fixed[r][cc]:
                        self.dark[r][cc] = i < len(bits) and bits[i] == 1
                        i += 1
            upward = not upward
            c -= 2

    def apply_mask(self, mask):
        """A copy of the modules with a mask applied to the data and its format drawn."""
        m = _Matrix.__new__(_Matrix)
        m.version, m.size = self.version, self.size
        m.dark = [[d ^ (not self.fixed[r][c] and _masked(mask, r, c)) for c, d in enumerate(row)]
                  for r, row in enumerate(self.dark)]
        m.fixed = [row[:] for row in self.fixed]
        m.format(mask)
        return m


def penalty(dark):
    """The standard's score for how hard a symbol is to read (lower is better)."""
    n = len(dark)
    score = 0
    cols = [[dark[r][c] for r in range(n)] for c in range(n)]
    for line in dark + cols:
        run, prev = 0, None
        for d in line:
            if d == prev:
                run += 1
            else:
                if run >= 5:
                    score += run - 2
                run, prev = 1, d
        if run >= 5:
            score += run - 2
        s = "".join("1" if d else "0" for d in line)
        for pat in ("10111010000", "00001011101"):
            start = s.find(pat)
            while start != -1:
                score += 40
                start = s.find(pat, start + 1)
    for r in range(n - 1):
        for c in range(n - 1):
            if dark[r][c] == dark[r][c + 1] == dark[r + 1][c] == dark[r + 1][c + 1]:
                score += 3
    total = sum(map(sum, dark))
    score += abs(total * 20 - n * n * 10) // (n * n) * 10
    return score


def encode(text, mask=None):
    """The QR code for text (str or bytes): rows of booleans, True = dark. ValueError if too long.
    mask: force one of the 8 masks (for testing); by default the best one is chosen."""
    data = text.encode("utf-8") if isinstance(text, str) else bytes(text)
    version = next((v for v in _BLOCKS if capacity(v) >= len(data)), None)
    if version is None:
        raise ValueError("Too much text for a QR code here.")
    base = _Matrix(version)
    base.place(_codewords(data, version))
    options = [base.apply_mask(m) for m in (range(8) if mask is None else [mask])]
    best = min(options, key=lambda m: penalty(m.dark))
    return best.dark


def to_svg(rows, scale=6, border=4, dark="#000", light="#fff"):
    """The QR code as SVG text (with a light quiet zone around it)."""
    n = len(rows) + 2 * border
    path = "".join(f"M{c + border},{r + border}h1v1h-1z" for r, row in enumerate(rows)
                   for c, d in enumerate(row) if d)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {n} {n}" width="{n * scale}" '
            f'height="{n * scale}" shape-rendering="crispEdges"><rect width="{n}" height="{n}" '
            f'fill="{light}"/><path d="{path}" fill="{dark}"/></svg>')
