#!/usr/bin/env python3
"""Ocean Flare: zero-dependency procedural 2D VFX texture & 3D mesh bake engine.

Generates Roblox-ready transparent RGBA PNG VFX decals, 4x4 flipbooks,
brightness-to-alpha conversions, .obj and binary glTF 2.0 (.glb) 3D VFX meshes,
Luau assembly scripts, and real capability diagnostics using only Python stdlib
(optionally leveraging installed native tools like Java 21, assimp, ffmpeg, etc.).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import pathlib
import random
import shutil
import struct
import subprocess
import sys
import urllib.error
import urllib.request
import zlib


def clamp01(v: float) -> float:
    return 0.0 if v < 0.0 else (1.0 if v > 1.0 else v)


def _hash2(ix: int, iy: int, seed: int) -> float:
    n = (ix * 374761393 + iy * 668265263 + seed * 2147483647) & 0xFFFFFFFF
    n = ((n ^ (n >> 13)) * 1274126177) & 0xFFFFFFFF
    return ((n ^ (n >> 16)) & 0xFFFFFF) / float(0xFFFFFF)


def value_noise(x: float, y: float, seed: int) -> float:
    ix = math.floor(x)
    iy = math.floor(y)
    fx = x - ix
    fy = y - iy
    ux = fx * fx * (3.0 - 2.0 * fx)
    uy = fy * fy * (3.0 - 2.0 * fy)
    a = _hash2(ix, iy, seed)
    b = _hash2(ix + 1, iy, seed)
    c = _hash2(ix, iy + 1, seed)
    d = _hash2(ix + 1, iy + 1, seed)
    return a + (b - a) * ux + (c - a) * uy + (a - b - c + d) * ux * uy


def fbm(x: float, y: float, seed: int = 1, octaves: int = 4) -> float:
    total = 0.0
    amp = 0.5
    freq = 1.0
    norm = 0.0
    for i in range(octaves):
        total += value_noise(x * freq, y * freq, seed + i * 31) * amp
        norm += amp
        amp *= 0.5
        freq *= 2.0
    return total / norm if norm else 0.0


def parse_hex_color(value: str) -> tuple[int, int, int]:
    h = value.strip().lstrip("#")
    if len(h) != 6:
        raise ValueError(f"Expected 6-digit hex color, got {value!r}")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def write_png_rgba(path: pathlib.Path, width: int, height: int, pixels: bytearray) -> None:
    if len(pixels) != width * height * 4:
        raise ValueError("RGBA buffer length mismatch")
    raw = bytearray()
    stride = width * 4
    for y in range(height):
        raw.append(0)
        start = y * stride
        raw.extend(pixels[start : start + stride])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    compressed = zlib.compress(bytes(raw), level=6)
    png = b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", ihdr) + png_chunk(b"IDAT", compressed) + png_chunk(b"IEND", b"")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png)


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def read_png_rgba(path: pathlib.Path) -> tuple[int, int, bytearray]:
    """Decode non-interlaced 8-bit RGB/RGBA/Grayscale/GrayAlpha PNG using stdlib only."""
    data = path.read_bytes()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError(f"Not a PNG file: {path}")
    pos = 8
    width = height = bit_depth = color_type = interlace = 0
    idat = bytearray()
    while pos < len(data):
        length = struct.unpack_from(">I", data, pos)[0]
        ctype = data[pos + 4 : pos + 8]
        chunk = data[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            width, height, bit_depth, color_type, _, _, interlace = struct.unpack(">IIBBBBB", chunk)
        elif ctype == b"IDAT":
            idat.extend(chunk)
        elif ctype == b"IEND":
            break
    if bit_depth != 8 or interlace != 0:
        raise ValueError("Only non-interlaced 8-bit PNGs are supported by built-in alpha extractor")
    channels_map = {0: 1, 2: 3, 4: 2, 6: 4}
    if color_type not in channels_map:
        raise ValueError(f"Unsupported PNG color type {color_type}")
    bpp = channels_map[color_type]
    raw = zlib.decompress(bytes(idat))
    stride = width * bpp
    recon = bytearray(height * stride)
    src = 0
    for y in range(height):
        flt = raw[src]
        src += 1
        row_start = y * stride
        for x in range(stride):
            v = raw[src]
            src += 1
            a = recon[row_start + x - bpp] if x >= bpp else 0
            b = recon[row_start - stride + x] if y > 0 else 0
            c = recon[row_start - stride + x - bpp] if (x >= bpp and y > 0) else 0
            if flt == 0:
                recon[row_start + x] = v
            elif flt == 1:
                recon[row_start + x] = (v + a) & 0xFF
            elif flt == 2:
                recon[row_start + x] = (v + b) & 0xFF
            elif flt == 3:
                recon[row_start + x] = (v + ((a + b) >> 1)) & 0xFF
            elif flt == 4:
                recon[row_start + x] = (v + _paeth(a, b, c)) & 0xFF
            else:
                raise ValueError(f"Invalid PNG filter byte: {flt}")
    out = bytearray(width * height * 4)
    for i in range(width * height):
        o = i * 4
        s = i * bpp
        if color_type == 6:
            out[o : o + 4] = recon[s : s + 4]
        elif color_type == 2:
            out[o], out[o + 1], out[o + 2], out[o + 3] = recon[s], recon[s + 1], recon[s + 2], 255
        elif color_type == 4:
            g = recon[s]
            out[o], out[o + 1], out[o + 2], out[o + 3] = g, g, g, recon[s + 1]
        elif color_type == 0:
            g = recon[s]
            out[o], out[o + 1], out[o + 2], out[o + 3] = g, g, g, 255
    return width, height, out


def extract_black_alpha(src: pathlib.Path, dst: pathlib.Path, threshold: float = 0.04, boost: float = 1.25) -> dict:
    w, h, px = read_png_rgba(src)
    for i in range(0, len(px), 4):
        r, g, b = px[i] / 255.0, px[i + 1] / 255.0, px[i + 2] / 255.0
        lum = max(r, g, b)
        alpha = clamp01((lum - threshold) / max(1e-5, 1.0 - threshold) * boost)
        if alpha > 0.0:
            # Un-premultiply dark fringe so additive/normal Roblox emitters stay crisp.
            px[i] = int(min(255, round(r / max(alpha, 0.25) * 255.0)))
            px[i + 1] = int(min(255, round(g / max(alpha, 0.25) * 255.0)))
            px[i + 2] = int(min(255, round(b / max(alpha, 0.25) * 255.0)))
        px[i + 3] = int(round(alpha * 255.0))
    write_png_rgba(dst, w, h, px)
    return {"output": str(dst), "width": w, "height": h, "format": "png-rgba"}


def _eval_texture_pixel(
    effect: str,
    nx: float,
    ny: float,
    seed: int,
    phase: float,
) -> tuple[float, float]:
    """Return (intensity, alpha) in [0, 1] for normalized coords in [-1, 1]."""
    r = math.hypot(nx, ny)
    ang = math.atan2(ny, nx)
    n = fbm((nx + 1.5) * 2.8, (ny + 1.5) * 2.8 + phase * 1.4, seed, 4)

    if effect == "shockwave":
        radius = 0.28 + 0.56 * phase
        width = 0.14 * (1.0 - 0.35 * phase)
        ring = math.exp(-((r - radius) ** 2) / max(1e-4, 2.0 * width * width))
        spokes = 0.72 + 0.28 * math.sin(ang * 14.0 + n * 6.0)
        fade = clamp01(1.0 - phase * 0.72) * clamp01((0.98 - r) * 5.0)
        a = clamp01(ring * spokes * (0.65 + 0.65 * n) * fade)
        return clamp01(a * 1.3), a

    if effect == "ring":
        ring = math.exp(-((r - 0.66) ** 2) / (2.0 * 0.085 * 0.085))
        rim = 0.8 + 0.2 * math.sin(ang * 8.0 + phase * math.tau + n * 3.0)
        a = clamp01(ring * rim * (0.75 + 0.45 * n))
        return clamp01(a * 1.25), a

    if effect == "orb":
        core = math.exp(-(r * r) / (2.0 * 0.20 * 0.20))
        halo = math.exp(-(r * r) / (2.0 * 0.44 * 0.44)) * (0.55 + 0.45 * n)
        a = clamp01((core * 1.1 + halo * 0.65) * clamp01((0.98 - r) * 4.0))
        return clamp01(core * 1.3 + halo * 0.5), a

    if effect == "slash":
        # Sharp tapered anime crescent slash arc.
        arc_ang = (ang + math.pi) / math.tau  # 0..1
        sweep = clamp01(math.sin(clamp01((ang + 2.35) / 3.8) * math.pi))
        target_r = 0.58 + 0.14 * math.sin(ang * 1.2)
        thickness = 0.025 + 0.14 * sweep
        band = math.exp(-((r - target_r) ** 2) / max(1e-4, 2.0 * thickness * thickness))
        streaks = 0.55 + 0.45 * fbm(arc_ang * 18.0, r * 12.0 + phase * 2.0, seed + 5, 3)
        a = clamp01(band * sweep * streaks * 1.45)
        core = clamp01(math.exp(-((r - target_r) ** 2) / max(1e-4, 0.45 * thickness * thickness)) * sweep * 1.3)
        return core, a

    if effect == "fire":
        height_t = clamp01((1.0 - ny) * 0.5)
        swirl = fbm(nx * 2.6 + (n - 0.5) * 1.3, ny * 2.8 + phase * 2.6, seed, 4)
        envelope = math.exp(-((nx * 1.45) ** 2) / max(0.08, 0.42 * (1.0 - 0.6 * height_t)))
        flame = clamp01((swirl * 1.35 - height_t * 0.72) * envelope * 1.55)
        return clamp01(flame * 1.25), flame

    if effect == "smoke":
        billow = fbm(nx * 2.2 + phase * 0.8, ny * 2.2 - phase * 1.1, seed + 9, 5)
        radial = clamp01(1.0 - r * (0.95 + 0.18 * phase))
        a = clamp01((billow - 0.22) * 1.65 * radial * radial)
        return clamp01(0.4 + 0.6 * billow), a

    if effect == "lightning":
        bolt = 0.0
        for b_idx in range(3):
            b_seed = seed + b_idx * 17
            offset = (fbm((ny + 1.0) * 3.8 + b_idx * 2.1, phase * 3.5, b_seed, 4) - 0.5) * (0.7 + 0.25 * b_idx)
            dist = abs(nx - offset)
            width = 0.025 if b_idx == 0 else 0.015
            bolt = max(bolt, math.exp(-(dist * dist) / (2.0 * width * width)) * (1.0 if b_idx == 0 else 0.65))
        cap = clamp01((0.98 - abs(ny)) * 6.0)
        a = clamp01(bolt * cap * 1.35)
        return clamp01(a * 1.4), a

    raise ValueError(f"Unknown texture effect: {effect}")


def bake_texture(
    effect: str,
    size: int,
    out_path: pathlib.Path,
    primary_hex: str = "#8B5CF6",
    core_hex: str = "#FFFFFF",
    seed: int = 1,
) -> dict:
    pr, pg, pb = parse_hex_color(primary_hex)
    cr, cg, cb = parse_hex_color(core_hex)
    px = bytearray(size * size * 4)

    if effect == "flipbook4x4":
        cell = max(16, size // 4)
        actual_size = cell * 4
        px = bytearray(actual_size * actual_size * 4)
        for frame in range(16):
            row, col = divmod(frame, 4)
            phase = frame / 15.0
            for y in range(cell):
                ny = (y / float(cell - 1)) * 2.0 - 1.0
                for x in range(cell):
                    nx = (x / float(cell - 1)) * 2.0 - 1.0
                    core, alpha = _eval_texture_pixel("shockwave", nx, ny, seed, phase)
                    fcore, falpha = _eval_texture_pixel("fire", nx * 1.15, ny * 1.15, seed + 3, phase)
                    a = clamp01(max(alpha, falpha * (1.0 - phase * 0.45)))
                    c = clamp01(max(core, fcore * (1.0 - phase * 0.3)))
                    gx = col * cell + x
                    gy = row * cell + y
                    off = (gy * actual_size + gx) * 4
                    px[off] = int(round(pr * (1.0 - c) + cr * c))
                    px[off + 1] = int(round(pg * (1.0 - c) + cg * c))
                    px[off + 2] = int(round(pb * (1.0 - c) + cb * c))
                    px[off + 3] = int(round(a * 255.0))
        write_png_rgba(out_path, actual_size, actual_size, px)
        return {"output": str(out_path), "width": actual_size, "height": actual_size, "frames": 16, "layout": "Grid4x4"}

    for y in range(size):
        ny = (y / float(size - 1)) * 2.0 - 1.0
        for x in range(size):
            nx = (x / float(size - 1)) * 2.0 - 1.0
            core, alpha = _eval_texture_pixel(effect, nx, ny, seed, 0.25)
            off = (y * size + x) * 4
            px[off] = int(round(pr * (1.0 - core) + cr * core))
            px[off + 1] = int(round(pg * (1.0 - core) + cg * core))
            px[off + 2] = int(round(pb * (1.0 - core) + cb * core))
            px[off + 3] = int(round(alpha * 255.0))
    write_png_rgba(out_path, size, size, px)
    return {"output": str(out_path), "width": size, "height": size, "effect": effect, "format": "png-rgba"}


def _compute_normals(vertices: list[tuple[float, float, float]], faces: list[tuple[int, int, int]]) -> list[tuple[float, float, float]]:
    acc = [[0.0, 0.0, 0.0] for _ in vertices]
    for a, b, c in faces:
        va, vb, vc = vertices[a], vertices[b], vertices[c]
        ux, uy, uz = vb[0] - va[0], vb[1] - va[1], vb[2] - va[2]
        vx, vy, vz = vc[0] - va[0], vc[1] - va[1], vc[2] - va[2]
        nx = uy * vz - uz * vy
        ny = uz * vx - ux * vz
        nz = ux * vy - uy * vx
        for idx in (a, b, c):
            acc[idx][0] += nx
            acc[idx][1] += ny
            acc[idx][2] += nz
    normals = []
    for nx, ny, nz in acc:
        length = math.sqrt(nx * nx + ny * ny + nz * nz)
        if length < 1e-8:
            normals.append((0.0, 1.0, 0.0))
        else:
            normals.append((nx / length, ny / length, nz / length))
    return normals


def generate_mesh_data(
    shape: str,
    twist_deg: float = 45.0,
    segments: int = 48,
    radius: float = 2.0,
    height: float = 3.0,
    seed: int = 1,
) -> tuple[list[tuple[float, float, float]], list[tuple[float, float]], list[tuple[int, int, int]]]:
    verts: list[tuple[float, float, float]] = []
    uvs: list[tuple[float, float]] = []
    faces: list[tuple[int, int, int]] = []
    twist = math.radians(twist_deg)
    segs = max(8, min(192, segments))

    if shape == "slash":
        rings = 2
        for i in range(segs + 1):
            t = i / float(segs)
            angle = -math.pi * 0.65 + t * math.pi * 1.3
            taper = math.sin(t * math.pi)
            r_in = radius * (0.58 + 0.15 * (1.0 - taper))
            r_out = radius * (0.72 + 0.42 * taper)
            tw = twist * (t - 0.5)
            for j in range(rings):
                r = r_in if j == 0 else r_out
                y = (0.0 if j == 0 else math.sin(tw) * taper * 0.85) + (t - 0.5) * 0.25
                verts.append((math.cos(angle) * r, y, math.sin(angle) * r))
                uvs.append((t, float(j)))
        for i in range(segs):
            a = i * 2
            b = a + 1
            c = a + 2
            d = a + 3
            faces.append((a, b, c))
            faces.append((b, d, c))

    elif shape in ("tornado", "spiral"):
        stacks = 24
        for iy in range(stacks + 1):
            v = iy / float(stacks)
            y = v * height
            r_base = radius * (0.18 + 0.82 * (v ** 1.25))
            if shape == "spiral":
                r_base = radius * (0.45 + 0.55 * math.sin(v * math.pi))
            for ix in range(segs + 1):
                u = ix / float(segs)
                ang = u * math.tau + v * (twist * 4.0 + math.tau * (1.5 if shape == "spiral" else 1.0))
                wobble = 1.0 + 0.12 * math.sin(u * math.tau * 3.0 + v * 7.0)
                if shape == "spiral":
                    # Ribbon width along Y
                    ry = y + (u - 0.5) * 0.55
                    verts.append((math.cos(ang) * r_base, ry, math.sin(ang) * r_base))
                else:
                    verts.append((math.cos(ang) * r_base * wobble, y, math.sin(ang) * r_base * wobble))
                uvs.append((u, v))
        row = segs + 1
        for iy in range(stacks):
            for ix in range(segs):
                a = iy * row + ix
                b = a + 1
                c = a + row
                d = c + 1
                faces.append((a, c, b))
                faces.append((b, c, d))

    elif shape == "dome":
        stacks = max(8, segs // 3)
        for iy in range(stacks + 1):
            v = iy / float(stacks)
            phi = v * (math.pi * 0.5)
            y = math.sin(phi) * height * 0.65
            rr = math.cos(phi) * radius
            for ix in range(segs + 1):
                u = ix / float(segs)
                theta = u * math.tau
                verts.append((math.cos(theta) * rr, y, math.sin(theta) * rr))
                uvs.append((u, v))
        row = segs + 1
        for iy in range(stacks):
            for ix in range(segs):
                a = iy * row + ix
                b = a + 1
                c = a + row
                d = c + 1
                faces.append((a, b, c))
                faces.append((b, d, c))

    elif shape == "ring":
        tube_segs = 14
        tube_r = radius * 0.18
        for i in range(segs + 1):
            u = i / float(segs)
            theta = u * math.tau
            ct, st = math.cos(theta), math.sin(theta)
            for j in range(tube_segs + 1):
                v = j / float(tube_segs)
                phi = v * math.tau + theta * (twist_deg / 90.0)
                cp, sp = math.cos(phi), math.sin(phi)
                rr = radius + tube_r * cp
                verts.append((ct * rr, tube_r * sp, st * rr))
                uvs.append((u, v))
        row = tube_segs + 1
        for i in range(segs):
            for j in range(tube_segs):
                a = i * row + j
                b = a + 1
                c = a + row
                d = c + 1
                faces.append((a, c, b))
                faces.append((b, c, d))

    elif shape == "beam":
        stacks = 12
        for iy in range(stacks + 1):
            v = iy / float(stacks)
            y = v * height
            flare = 1.0 + 0.55 * (1.0 - math.sin(v * math.pi))
            r = radius * 0.28 * flare
            for ix in range(segs + 1):
                u = ix / float(segs)
                ang = u * math.tau + v * twist
                verts.append((math.cos(ang) * r, y, math.sin(ang) * r))
                uvs.append((u, v))
        row = segs + 1
        for iy in range(stacks):
            for ix in range(segs):
                a = iy * row + ix
                b = a + 1
                c = a + row
                d = c + 1
                faces.append((a, b, c))
                faces.append((b, d, c))

    elif shape == "crystal":
        sides = 6
        verts.append((0.0, height * 0.5, 0.0))
        uvs.append((0.5, 1.0))
        for ring_y, ring_r, v_coord in ((height * 0.18, radius * 0.55, 0.72), (-height * 0.18, radius * 0.45, 0.28)):
            for i in range(sides):
                ang = (i / float(sides)) * math.tau + (0.2 if ring_y < 0 else 0.0)
                verts.append((math.cos(ang) * ring_r, ring_y, math.sin(ang) * ring_r))
                uvs.append((i / float(sides), v_coord))
        verts.append((0.0, -height * 0.5, 0.0))
        uvs.append((0.5, 0.0))
        bottom = len(verts) - 1
        for i in range(sides):
            nxt = (i + 1) % sides
            faces.append((0, 1 + nxt, 1 + i))
            faces.append((1 + i, 1 + nxt, 1 + sides + i))
            faces.append((1 + nxt, 1 + sides + nxt, 1 + sides + i))
            faces.append((bottom, 1 + sides + i, 1 + sides + nxt))

    elif shape == "lightning":
        rng = random.Random(seed)
        sides = 5
        pts = []
        cx = cz = 0.0
        steps = 18
        for i in range(steps + 1):
            v = i / float(steps)
            if 0 < i < steps:
                cx += rng.uniform(-0.35, 0.35)
                cz += rng.uniform(-0.35, 0.35)
            pts.append((cx, v * height, cz, radius * 0.12 * (1.0 - 0.65 * v) + 0.03))
        for i, (px, py, pz, r) in enumerate(pts):
            v = i / float(steps)
            for j in range(sides):
                ang = (j / float(sides)) * math.tau
                verts.append((px + math.cos(ang) * r, py, pz + math.sin(ang) * r))
                uvs.append((j / float(sides), v))
        for i in range(steps):
            for j in range(sides):
                nj = (j + 1) % sides
                a = i * sides + j
                b = i * sides + nj
                c = (i + 1) * sides + j
                d = (i + 1) * sides + nj
                faces.append((a, b, c))
                faces.append((b, d, c))
    else:
        raise ValueError(f"Unknown mesh shape: {shape}")

    return verts, uvs, faces


def write_obj(path: pathlib.Path, verts, uvs, normals, faces) -> None:
    lines = ["# Generated by Ocean Flare procedural mesh baker\n"]
    for x, y, z in verts:
        lines.append(f"v {x:.6f} {y:.6f} {z:.6f}\n")
    for u, v in uvs:
        lines.append(f"vt {u:.6f} {v:.6f}\n")
    for nx, ny, nz in normals:
        lines.append(f"vn {nx:.6f} {ny:.6f} {nz:.6f}\n")
    for a, b, c in faces:
        lines.append(f"f {a+1}/{a+1}/{a+1} {b+1}/{b+1}/{b+1} {c+1}/{c+1}/{c+1}\n")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(lines), encoding="utf-8")


def write_glb(path: pathlib.Path, verts, uvs, normals, faces, color_hex: str = "#8B5CF6") -> None:
    cr, cg, cb = parse_hex_color(color_hex)
    pos_bytes = b"".join(struct.pack("<fff", *v) for v in verts)
    norm_bytes = b"".join(struct.pack("<fff", *n) for n in normals)
    uv_bytes = b"".join(struct.pack("<ff", *uv) for uv in uvs)
    idx_bytes = b"".join(struct.pack("<III", a, b, c) for a, b, c in faces)

    pos_off = 0
    norm_off = pos_off + len(pos_bytes)
    uv_off = norm_off + len(norm_bytes)
    idx_off = uv_off + len(uv_bytes)
    bin_blob = bytearray(pos_bytes + norm_bytes + uv_bytes + idx_bytes)
    while len(bin_blob) % 4 != 0:
        bin_blob.append(0)

    xs = [v[0] for v in verts]
    ys = [v[1] for v in verts]
    zs = [v[2] for v in verts]
    gltf = {
        "asset": {"version": "2.0", "generator": "Ocean Flare"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0, "name": path.stem}],
        "materials": [
            {
                "name": "OceanVFX",
                "doubleSided": True,
                "pbrMetallicRoughness": {
                    "baseColorFactor": [cr / 255.0, cg / 255.0, cb / 255.0, 1.0],
                    "metallicFactor": 0.15,
                    "roughnessFactor": 0.35,
                },
                "emissiveFactor": [cr / 510.0, cg / 510.0, cb / 510.0],
            }
        ],
        "meshes": [
            {
                "primitives": [
                    {
                        "attributes": {"POSITION": 0, "NORMAL": 1, "TEXCOORD_0": 2},
                        "indices": 3,
                        "material": 0,
                    }
                ]
            }
        ],
        "buffers": [{"byteLength": len(bin_blob)}],
        "bufferViews": [
            {"buffer": 0, "byteOffset": pos_off, "byteLength": len(pos_bytes), "target": 34962},
            {"buffer": 0, "byteOffset": norm_off, "byteLength": len(norm_bytes), "target": 34962},
            {"buffer": 0, "byteOffset": uv_off, "byteLength": len(uv_bytes), "target": 34962},
            {"buffer": 0, "byteOffset": idx_off, "byteLength": len(idx_bytes), "target": 34963},
        ],
        "accessors": [
            {
                "bufferView": 0,
                "componentType": 5126,
                "count": len(verts),
                "type": "VEC3",
                "min": [min(xs), min(ys), min(zs)],
                "max": [max(xs), max(ys), max(zs)],
            },
            {"bufferView": 1, "componentType": 5126, "count": len(normals), "type": "VEC3"},
            {"bufferView": 2, "componentType": 5126, "count": len(uvs), "type": "VEC2"},
            {"bufferView": 3, "componentType": 5125, "count": len(faces) * 3, "type": "SCALAR"},
        ],
    }
    json_bytes = bytearray(json.dumps(gltf, separators=(",", ":")).encode("utf-8"))
    while len(json_bytes) % 4 != 0:
        json_bytes.append(0x20)

    total_len = 12 + 8 + len(json_bytes) + 8 + len(bin_blob)
    header = struct.pack("<III", 0x46546C67, 2, total_len)
    chunk0 = struct.pack("<II", len(json_bytes), 0x4E4F534A) + bytes(json_bytes)
    chunk1 = struct.pack("<II", len(bin_blob), 0x004E4942) + bytes(bin_blob)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(header + chunk0 + chunk1)


def bake_mesh(
    shape: str,
    out_path: pathlib.Path,
    fmt: str | None = None,
    twist_deg: float = 45.0,
    segments: int = 48,
    radius: float = 2.0,
    height: float = 3.0,
    color_hex: str = "#8B5CF6",
    seed: int = 1,
) -> dict:
    chosen = (fmt or out_path.suffix.lstrip(".") or "glb").lower()
    verts, uvs, faces = generate_mesh_data(shape, twist_deg, segments, radius, height, seed)
    normals = _compute_normals(verts, faces)
    if chosen == "obj":
        write_obj(out_path, verts, uvs, normals, faces)
    elif chosen == "glb":
        write_glb(out_path, verts, uvs, normals, faces, color_hex)
    else:
        raise ValueError(f"Unsupported mesh format {chosen!r}; use 'obj' or 'glb'")
    return {
        "output": str(out_path),
        "shape": shape,
        "format": chosen,
        "vertices": len(verts),
        "triangles": len(faces),
    }


def generate_luau(
    name: str,
    texture_id: str,
    mesh_id: str,
    color_hex: str,
    flipbook: bool,
    out_path: pathlib.Path,
) -> dict:
    r, g, b = parse_hex_color(color_hex)
    flip_block = ""
    if flipbook:
        flip_block = (
            "emitter.FlipbookLayout = Enum.ParticleFlipbookLayout.Grid4x4\n"
            "emitter.FlipbookMode = Enum.ParticleFlipbookMode.OneShot\n"
            "emitter.FlipbookFramerate = NumberRange.new(24, 30)\n"
        )
    code = f"""-- Generated by Ocean Flare VFX Studio (Windup -> Burst -> Lingering)
local TweenService = game:GetService("TweenService")
local ReplicatedStorage = game:GetService("ReplicatedStorage")

local function createVFX(parent)
    local root = Instance.new("Part")
    root.Name = "{name}"
    root.Size = Vector3.new(1, 1, 1)
    root.Anchored = true
    root.CanCollide = false
    root.Transparency = 1
    root.Parent = parent or workspace

    local attachment = Instance.new("Attachment")
    attachment.Name = "BurstAttachment"
    attachment.Parent = root

    local emitter = Instance.new("ParticleEmitter")
    emitter.Name = "{name}_Emitter"
    emitter.Texture = "{texture_id}"
    emitter.Color = ColorSequence.new({{
        ColorSequenceKeypoint.new(0, Color3.fromRGB(255, 255, 255)),
        ColorSequenceKeypoint.new(0.35, Color3.fromRGB({r}, {g}, {b})),
        ColorSequenceKeypoint.new(1, Color3.fromRGB({max(0, r // 3)}, {max(0, g // 3)}, {max(0, b // 3)})),
    }})
    emitter.Size = NumberSequence.new({{
        NumberSequenceKeypoint.new(0, 0.5),
        NumberSequenceKeypoint.new(0.2, 6.5),
        NumberSequenceKeypoint.new(1, 10.0),
    }})
    emitter.Transparency = NumberSequence.new({{
        NumberSequenceKeypoint.new(0, 0.1),
        NumberSequenceKeypoint.new(0.65, 0.25),
        NumberSequenceKeypoint.new(1, 1.0),
    }})
    emitter.LightEmission = 1
    emitter.LightInfluence = 0
    emitter.Lifetime = NumberRange.new(0.45, 0.7)
    emitter.Speed = NumberRange.new(0, 2)
    emitter.Rate = 0
    {flip_block.strip()}
    emitter.Parent = attachment

    local mesh = Instance.new("MeshPart")
    mesh.Name = "{name}_Mesh"
    mesh.Anchored = true
    mesh.CanCollide = false
    mesh.Material = Enum.Material.Neon
    mesh.Color = Color3.fromRGB({r}, {g}, {b})
    mesh.CFrame = root.CFrame
    mesh.Size = Vector3.new(0.2, 0.2, 0.2)
    -- Assign uploaded MeshId: {mesh_id}
    mesh.Parent = root

    local function play()
        emitter:Emit(1)
        local burst = TweenService:Create(
            mesh,
            TweenInfo.new(0.28, Enum.EasingStyle.Quad, Enum.EasingDirection.Out),
            {{ Size = Vector3.new(8, 2, 8), Transparency = 1, CFrame = mesh.CFrame * CFrame.Angles(0, math.rad(120), 0) }}
        )
        burst:Play()
    end

    return root, play
end

return createVFX
"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(code, encoding="utf-8")
    return {"output": str(out_path), "name": name, "flipbook": flipbook}


def upload_roblox_asset(file_path: pathlib.Path, asset_type: str, display_name: str) -> dict:
    api_key = os.environ.get("ROBLOX_OPEN_CLOUD_API_KEY", "").strip()
    creator_id = os.environ.get("ROBLOX_CREATOR_ID", "").strip()
    creator_kind = os.environ.get("ROBLOX_CREATOR_TYPE", "userId").strip()
    if not api_key or not creator_id:
        raise SystemExit(
            "ROBLOX_OPEN_CLOUD_API_KEY and ROBLOX_CREATOR_ID must be set in environment "
            "to upload real assets to Roblox Open Cloud."
        )
    boundary = "----OceanFlareBoundary7a81618"
    mime = "image/png" if file_path.suffix.lower() == ".png" else "application/octet-stream"
    request_json = json.dumps(
        {
            "assetType": asset_type,
            "displayName": display_name,
            "description": "Generated by Ocean Flare VFX Studio",
            "creationContext": {"creator": {creator_kind: creator_id}},
        }
    )
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="request"\r\n\r\n'
        f"{request_json}\r\n"
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="fileContent"; filename="{file_path.name}"\r\n'
        f"Content-Type: {mime}\r\n\r\n"
    ).encode("utf-8") + file_path.read_bytes() + f"\r\n--{boundary}--\r\n".encode("utf-8")

    req = urllib.request.Request(
        "https://apis.roblox.com/assets/v1/assets",
        data=body,
        method="POST",
        headers={
            "x-api-key": api_key,
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise SystemExit(f"Roblox Open Cloud HTTP {exc.code}: {detail}")


def probe_tool(cmd: str) -> dict:
    resolved = shutil.which(cmd)
    if not resolved:
        return {"installed": False, "path": None, "status": "missing"}
    # Detect known placeholder stubs honestly so external AIs never waste steps.
    status = "installed"
    try:
        p = pathlib.Path(resolved)
        if p.stat().st_size < 1024:
            content = p.read_text(encoding="utf-8", errors="ignore")
            lowered = content.lower()
            if "echo " in lowered and "ocean os" in lowered and "ready" in lowered:
                status = "placeholder-stub"
    except OSError:
        pass
    return {"installed": status == "installed", "path": resolved, "status": status}


def capabilities() -> dict:
    tools = {}
    for name in (
        "python3", "node", "npm", "java", "javac", "rustc", "cargo", "go",
        "clang", "cmake", "ninja", "git", "ffmpeg", "ocean-ffmpeg", "assimp",
        "glslangValidator", "potrace", "cloudflared", "proot-distro",
        "ocean-distro", "ocean-gateway", "ocean-mcp-server", "ocean-lib",
        "magick", "blender", "curl", "jq", "rg", "fd",
    ):
        tools[name] = probe_tool(name)

    py_libs = {}
    for mod in ("PIL", "numpy", "scipy", "trimesh", "requests", "httpx"):
        try:
            __import__(mod)
            py_libs[mod] = True
        except Exception:
            py_libs[mod] = False

    return {
        "engine": "ocean-flare",
        "version": "1.0.0-1+ocean1",
        "prefix": os.environ.get("PREFIX", "/data/data/studio.ocean.app/files/usr"),
        "home": os.environ.get("HOME", ""),
        "arch": os.uname().machine,
        "builtInZeroDep": {
            "procedural2DTextures": ["shockwave", "slash", "orb", "ring", "fire", "smoke", "lightning", "flipbook4x4"],
            "alphaExtractor": "8-bit PNG brightness-to-alpha",
            "procedural3DMeshes": ["slash", "tornado", "dome", "lightning", "spiral", "ring", "crystal", "beam"],
            "meshFormats": ["obj", "glb"],
            "luauAssemblyGenerator": True,
            "robloxOpenCloudUpload": bool(os.environ.get("ROBLOX_OPEN_CLOUD_API_KEY")),
        },
        "pythonOptionalLibraries": py_libs,
        "tools": tools,
        "notes": [
            "ocean-flare requires zero external Python packages (pure stdlib PNG/OBJ/GLB).",
            "For full desktop Blender/ImageMagick/PyTorch workloads, install inside proot-distro (Ubuntu/Alpine/Arch glibc).",
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ocean-flare", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_tex = sub.add_parser("texture", help="Bake transparent RGBA PNG VFX decal or 4x4 flipbook")
    p_tex.add_argument("--type", required=True, choices=["shockwave", "slash", "orb", "ring", "fire", "smoke", "lightning", "flipbook4x4"])
    p_tex.add_argument("--size", type=int, default=512)
    p_tex.add_argument("--color", default="#8B5CF6")
    p_tex.add_argument("--core", default="#FFFFFF")
    p_tex.add_argument("--seed", type=int, default=1)
    p_tex.add_argument("--out", type=pathlib.Path, required=True)

    p_alpha = sub.add_parser("alpha", help="Extract transparent alpha from a black-background PNG")
    p_alpha.add_argument("--in", dest="inp", type=pathlib.Path, required=True)
    p_alpha.add_argument("--out", type=pathlib.Path, required=True)
    p_alpha.add_argument("--threshold", type=float, default=0.04)
    p_alpha.add_argument("--boost", type=float, default=1.25)

    p_mesh = sub.add_parser("mesh", help="Bake procedural 3D VFX mesh (.obj or binary glTF 2.0 .glb)")
    p_mesh.add_argument("--shape", required=True, choices=["slash", "tornado", "dome", "lightning", "spiral", "ring", "crystal", "beam"])
    p_mesh.add_argument("--format", choices=["obj", "glb"])
    p_mesh.add_argument("--twist", type=float, default=45.0)
    p_mesh.add_argument("--segments", type=int, default=48)
    p_mesh.add_argument("--radius", type=float, default=2.0)
    p_mesh.add_argument("--height", type=float, default=3.0)
    p_mesh.add_argument("--color", default="#8B5CF6")
    p_mesh.add_argument("--seed", type=int, default=1)
    p_mesh.add_argument("--out", type=pathlib.Path, required=True)

    p_luau = sub.add_parser("luau", help="Generate Roblox Studio Luau VFX assembly script")
    p_luau.add_argument("--name", required=True)
    p_luau.add_argument("--texture-id", default="rbxassetid://0")
    p_luau.add_argument("--mesh-id", default="rbxassetid://0")
    p_luau.add_argument("--color", default="#8B5CF6")
    p_luau.add_argument("--flipbook", action="store_true")
    p_luau.add_argument("--out", type=pathlib.Path, required=True)

    p_up = sub.add_parser("upload", help="Upload asset to Roblox Open Cloud Assets API")
    p_up.add_argument("--file", type=pathlib.Path, required=True)
    p_up.add_argument("--type", choices=["Decal", "Model", "Image"], default="Decal")
    p_up.add_argument("--name", required=True)

    sub.add_parser("capabilities", help="Report real installed tools and Ocean Flare capabilities as JSON")

    args = parser.parse_args(argv)
    if args.cmd == "texture":
        res = bake_texture(args.type, max(16, min(2048, args.size)), args.out, args.color, args.core, args.seed)
    elif args.cmd == "alpha":
        res = extract_black_alpha(args.inp, args.out, args.threshold, args.boost)
    elif args.cmd == "mesh":
        res = bake_mesh(args.shape, args.out, args.format, args.twist, args.segments, args.radius, args.height, args.color, args.seed)
    elif args.cmd == "luau":
        res = generate_luau(args.name, args.texture_id, args.mesh_id, args.color, args.flipbook, args.out)
    elif args.cmd == "upload":
        res = upload_roblox_asset(args.file, args.type, args.name)
    elif args.cmd == "capabilities":
        res = capabilities()
    else:
        return 2
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
