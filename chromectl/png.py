"""Join vertically stacked PNG tiles, with only the standard library.

Chrome paints at most 16,384 device px per screenshot edge, and repeats the top
below that. ``screenshot --full`` therefore captures tiles and joins them here.
When the tiles share width, bit depth and colour type (the usual case) only the
first row of every later tile needs un-filtering: its filter refers to a
previous row that was zero in its own image. Every other row already has its
own previous row and stays valid byte-for-byte. If the tiles disagree on colour
type (RGB vs RGBA), both are decoded to RGBA and re-encoded.
"""
import struct
import zlib

SIG = b"\x89PNG\r\n\x1a\n"
_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}


def _chunk(typ, data):
    return (struct.pack(">I", len(data)) + typ + data
            + struct.pack(">I", zlib.crc32(typ + data) & 0xffffffff))


def chunks(data):
    if data[:8] != SIG:
        raise ValueError("not a PNG")
    out, pos = [], 8
    while pos + 12 <= len(data):
        n = struct.unpack(">I", data[pos:pos + 4])[0]
        typ = data[pos + 4:pos + 8]
        out.append((typ, data[pos + 8:pos + 8 + n]))
        pos += 12 + n
    return out


def _ihdr(chunks_):
    for typ, body in chunks_:
        if typ == b"IHDR":
            if len(body) != 13:
                raise ValueError("bad IHDR")
            w, h, depth, ctype, comp, flt, inter = struct.unpack(">IIBBBBB", body)
            return {"width": w, "height": h, "depth": depth, "ctype": ctype,
                    "comp": comp, "filter": flt, "interlace": inter}
    raise ValueError("PNG has no IHDR")


def _idat(chunks_):
    return b"".join(body for typ, body in chunks_ if typ == b"IDAT")


def _row_bytes(width, depth, ctype):
    bits = _CHANNELS[ctype] * depth
    return (width * bits + 7) // 8, max(1, (bits + 7) // 8)


def _paeth(a, b, c):
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def _unfilter(ftype, data, prev, bpp):
    n = len(data)
    out = bytearray(n)
    if ftype == 0:
        out[:] = data
    elif ftype == 1:
        for i in range(n):
            left = out[i - bpp] if i >= bpp else 0
            out[i] = (data[i] + left) & 255
    elif ftype == 2:
        for i in range(n):
            out[i] = (data[i] + prev[i]) & 255
    elif ftype == 3:
        for i in range(n):
            left = out[i - bpp] if i >= bpp else 0
            out[i] = (data[i] + ((left + prev[i]) >> 1)) & 255
    elif ftype == 4:
        for i in range(n):
            a = out[i - bpp] if i >= bpp else 0
            b = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            out[i] = (data[i] + _paeth(a, b, c)) & 255
    else:
        raise ValueError(f"bad PNG filter type {ftype}")
    return out


def png_size(data):
    h = _ihdr(chunks(data))
    return h["width"], h["height"]


def _sample_row(row, width, depth, ctype, palette, trns):
    """One unfiltered row -> RGBA bytes."""
    out = bytearray()
    if ctype == 6 and depth == 8:
        return bytes(row[:width * 4])
    if ctype == 2 and depth == 8:
        for x in range(width):
            r, g, b = row[x * 3:x * 3 + 3]
            out += bytes((r, g, b, 255))
        return bytes(out)
    if ctype == 0 and depth == 8:
        for x in range(width):
            v = row[x]
            out += bytes((v, v, v, 255))
        return bytes(out)
    if ctype == 4 and depth == 8:
        for x in range(width):
            v, a = row[x * 2:x * 2 + 2]
            out += bytes((v, v, v, a))
        return bytes(out)
    if depth == 16:
        step = _CHANNELS[ctype] * 2
        for x in range(width):
            px = row[x * step:(x + 1) * step]
            if ctype == 0:
                v = px[0]
                out += bytes((v, v, v, 255))
            elif ctype == 2:
                out += bytes((px[0], px[2], px[4], 255))
            elif ctype == 4:
                out += bytes((px[0], px[0], px[0], px[2]))
            elif ctype == 6:
                out += bytes((px[0], px[2], px[4], px[6]))
            else:
                raise ValueError(f"unsupported PNG colour type {ctype} at 16 bits")
        return bytes(out)
    if ctype == 3:
        if palette is None:
            raise ValueError("palette PNG has no PLTE")
        if depth == 8:
            idxs = row[:width]
        else:
            per = 8 // depth
            mask = (1 << depth) - 1
            idxs = []
            for x in range(width):
                byte = row[x // per]
                shift = 8 - depth * ((x % per) + 1)
                idxs.append((byte >> shift) & mask)
        for idx in idxs:
            if idx * 3 + 2 >= len(palette):
                raise ValueError("palette index out of range")
            r, g, b = palette[idx * 3:idx * 3 + 3]
            a = trns[idx] if trns is not None and idx < len(trns) else 255
            out += bytes((r, g, b, a))
        return bytes(out)
    if ctype == 0 and depth < 8:
        per = 8 // depth
        mask = (1 << depth) - 1
        scale = 255 // mask
        for x in range(width):
            byte = row[x // per]
            shift = 8 - depth * ((x % per) + 1)
            v = ((byte >> shift) & mask) * scale
            out += bytes((v, v, v, 255))
        return bytes(out)
    raise ValueError(f"unsupported PNG bit depth {depth} for colour type {ctype}")


def decode_rgba(data):
    """Decode a non-interlaced PNG to 8-bit RGBA. Returns (width, height, bytes)."""
    cs = chunks(data)
    h = _ihdr(cs)
    if h["interlace"]:
        raise ValueError("interlaced PNG is not supported")
    if h["comp"] or h["filter"]:
        raise ValueError("unsupported PNG compression/filter method")
    palette = next((body for typ, body in cs if typ == b"PLTE"), None)
    trns = next((body for typ, body in cs if typ == b"tRNS"), None)
    raw = zlib.decompress(_idat(cs))
    stride, bpp = _row_bytes(h["width"], h["depth"], h["ctype"])
    need = (stride + 1) * h["height"]
    if len(raw) < need:
        raise ValueError("PNG image data is truncated")
    prev = bytearray(stride)
    pixels = bytearray()
    pos = 0
    for _y in range(h["height"]):
        ftype = raw[pos]
        row = _unfilter(ftype, raw[pos + 1:pos + 1 + stride], prev, bpp)
        pos += 1 + stride
        pixels += _sample_row(row, h["width"], h["depth"], h["ctype"], palette, trns)
        prev = row
    return h["width"], h["height"], bytes(pixels)


def _encode_rgba(width, height, pixels):
    stride = width * 4
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        raw += pixels[y * stride:(y + 1) * stride]
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (SIG + _chunk(b"IHDR", ihdr)
            + _chunk(b"IDAT", zlib.compress(bytes(raw))) + _chunk(b"IEND", b""))


def join_pngs(tiles):
    """Join PNGs of equal width top to bottom. Returns PNG bytes."""
    if not tiles:
        raise ValueError("no PNG tiles to join")
    if len(tiles) == 1:
        return tiles[0]
    parsed = []
    for data in tiles:
        cs = chunks(data)
        h = _ihdr(cs)
        if h["interlace"]:
            raise ValueError("interlaced PNG tiles are not supported")
        parsed.append((cs, h))

    kinds = {(h["depth"], h["ctype"]) for _cs, h in parsed}
    widths = {h["width"] for _cs, h in parsed}
    if len(widths) != 1:
        raise ValueError("PNG tiles have different widths")
    width = parsed[0][1]["width"]
    total_height = sum(h["height"] for _cs, h in parsed)

    # Palette tiles can carry different palettes; let the RGBA path handle those.
    palettes = {next((body for typ, body in cs if typ == b"PLTE"), None)
                for cs, h in parsed} if 3 in {h["ctype"] for _cs, h in parsed} else None
    if len(kinds) == 1 and (palettes is None or len(palettes) == 1):
        _cs0, h0 = parsed[0]
        stride, bpp = _row_bytes(width, h0["depth"], h0["ctype"])
        raw = bytearray()
        for idx, (cs, h) in enumerate(parsed):
            infl = zlib.decompress(_idat(cs))
            need = (stride + 1) * h["height"]
            if len(infl) < need:
                raise ValueError("PNG tile image data is truncated")
            if idx == 0:
                raw += infl[:need]
                continue
            zeroprev = bytes(stride)
            first = _unfilter(infl[0], infl[1:1 + stride], zeroprev, bpp)
            raw.append(0)
            raw += first
            raw += infl[1 + stride:need]
        ihdr = struct.pack(">IIBBBBB", width, total_height, h0["depth"], h0["ctype"],
                           h0["comp"], h0["filter"], 0)
        # Keep ancillary chunks from the first tile, in their order, around one IDAT.
        keep = [(typ, body) for typ, body in _cs0
                if typ not in (b"IHDR", b"IDAT", b"IEND")]
        return (SIG + _chunk(b"IHDR", ihdr)
                + b"".join(_chunk(typ, body) for typ, body in keep)
                + _chunk(b"IDAT", zlib.compress(bytes(raw))) + _chunk(b"IEND", b""))

    # Different colour types/bit depths: decode every tile and re-encode as RGBA.
    merged = bytearray()
    for data in tiles:
        w, _h, px = decode_rgba(data)
        if w != width:
            raise ValueError("PNG tiles have different widths")
        merged += px
    return _encode_rgba(width, total_height, bytes(merged))
