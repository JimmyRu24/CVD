"""Original CVD icon. Orthographic, antialiased sweeps of lit silver tubes."""

import math
import zlib
from pathlib import Path
from struct import pack


def ring(radius: float, tube: float, tilt: float, roll: float) -> tuple[float, ...]:
    return radius, tube, math.cos(tilt), math.sin(tilt), math.cos(roll), math.sin(roll)


RINGS = (
    ring(0.764, 0.083, 0.46, -0.75),
    ring(0.535, 0.077, 1.02, -0.85),
    ring(0.307, 0.071, 0.76, 0.82),
)
SMALL = (ring(0.756, 0.105, 0.36, -0.75), ring(0.46, 0.104, 1.0, -0.85))


def shade(x: float, y: float, z: float, nx: float, ny: float, nz: float, small: bool) -> float:
    diffuse = max(0.0, -0.48 * nx - 0.74 * ny + 0.46 * nz)
    elevation = 0.46 * nx + 0.62 * ny + 0.63 * nz
    gloss = math.exp(-(((elevation - 0.20) / 0.28) ** 2))
    edge = (1 - nz) ** 2
    ambient = 139 + 42 * z - 21 * x - 20 * y
    if small:
        return min(255, 194 + 39 * z - 18 * x - 17 * y + 32 * diffuse)
    return max(71, min(255, ambient + 53 * diffuse + 68 * gloss + 58 * edge + 29 * nz))


def pixel(x: float, y: float, n: int) -> bytes:
    x, y = (x - 32) / 32, (y - 32) / 32
    edge = math.hypot(max(abs(x) - 0.54, 0), max(abs(y) - 0.54, 0)) - 0.445
    if edge > 0:
        return bytes(4)
    small = n <= 24
    value = 20 - 6 * x - 9 * y + 12 * math.exp(-((x + 0.48) ** 2 + (y + 0.68) ** 2) * 3)
    if edge > -0.035:
        value += max(0, 1 + edge / 0.035) * (44 - 22 * y)
    depth = -2.0
    rad = 0.133 if small else 0.104
    rho = x * x + y * y
    if rho < rad * rad:
        depth = math.sqrt(rad * rad - rho)
        value = shade(x, y, 0, x / rad, y / rad, depth / rad, small) + 14
    for radius, tube, ct, st, cr, sr in SMALL if small else RINGS:
        if rho > (radius + tube) ** 2 or rho < (radius * ct - tube) ** 2:
            continue
        u = x * cr + y * sr
        v = y * cr - x * sr
        # Intersect the ray with a tilted torus using the sphere signed distance.
        z = radius * st + tube
        for _ in range(32):
            a = v * ct + z * st
            b = z * ct - v * st
            dist = math.sqrt(u * u + a * a)
            delta = math.hypot(dist - radius, b) - tube
            if delta < 0.00015:
                if z > depth and dist > 0.0001:
                    nx = (u - u * radius / dist) / tube
                    ny = (v - a * radius * ct / dist) / tube
                    nz = (z - a * radius * st / dist) / tube
                    value = shade(
                        x, y, z, nx * cr - ny * sr, ny * cr + nx * sr, max(0.0, nz), small
                    )
                    depth = z
                break
            z -= delta
            if z < depth or z < -radius * st - tube:
                break
    v8 = round(min(255, max(0, value)))
    return bytes((max(0, v8 - 3), v8, min(255, v8 + 4), 255))


def chunk(name: bytes, data: bytes) -> bytes:
    return pack(">I", len(data)) + name + data + pack(">I", zlib.crc32(name + data))


def ico(n: int) -> bytes:
    def px(i: int, j: int) -> bytes:
        sub = [
            pixel((i + (k + 0.5) / 4) * 64 / n, (j + (sample + 0.5) / 4) * 64 / n, n)
            for k in range(4)
            for sample in range(4)
        ]
        rgb = [c for c in sub if c[3]]
        if not rgb:
            return bytes(4)
        return bytes(
            [sum(c[a] for c in rgb) // len(rgb) for a in range(3)] + [round(255 * len(rgb) / 16)]
        )

    data = b"".join(bytes(1) + b"".join(px(i, j) for i in range(n)) for j in range(n))
    return (
        bytes.fromhex("89504e470d0a1a0a")
        + chunk(b"IHDR", pack(">IIBBBBB", n, n, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(data))
        + chunk(b"IEND", b"")
    )


sizes = [16, 24, 32, 48, 64, 128, 256]
head = pack("<HHH", 0, 1, len(sizes))
body = b""
for n in sizes:
    b = ico(n)
    head += pack(
        "<BBBBHHII", n % 256, n % 256, 0, 0, 1, 32, len(b), 6 + 16 * len(sizes) + len(body)
    )
    body += b
Path("packaging/CVD.ico").write_bytes(head + body)
