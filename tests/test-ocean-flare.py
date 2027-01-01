#!/usr/bin/env python3
"""End-to-end verification tests for Ocean Flare 2D/3D procedural VFX baker."""
import json
import pathlib
import struct
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
ENGINE = ROOT / "packages/ocean-flare/flare_engine.py"


class OceanFlareTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ocean-flare-test-")
        self.dir = pathlib.Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def run_flare(self, *args):
        res = subprocess.run([sys.executable, str(ENGINE), *args], check=True, capture_output=True, text=True)
        return json.loads(res.stdout)

    def test_textures_flipbook_and_alpha_extraction(self):
        for effect in ("shockwave", "slash", "orb", "ring", "fire", "smoke", "lightning"):
            out = self.dir / f"{effect}.png"
            meta = self.run_flare("texture", "--type", effect, "--size", "64", "--color", "#38BDF8", "--out", str(out))
            data = out.read_bytes()
            self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
            w, h, bit_depth, color_type = struct.unpack(">IIBB", data[16:26])
            self.assertEqual((w, h, bit_depth, color_type), (64, 64, 8, 6))
            self.assertEqual(meta["width"], 64)

        flip = self.dir / "flip.png"
        meta = self.run_flare("texture", "--type", "flipbook4x4", "--size", "128", "--out", str(flip))
        self.assertEqual(meta["frames"], 16)
        self.assertEqual(meta["layout"], "Grid4x4")
        self.assertTrue(flip.stat().st_size > 200)

        alpha_out = self.dir / "alpha.png"
        self.run_flare("alpha", "--in", str(self.dir / "orb.png"), "--out", str(alpha_out))
        self.assertEqual(alpha_out.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")

    def test_meshes_obj_and_glb(self):
        for shape in ("slash", "tornado", "dome", "lightning", "spiral", "ring", "crystal", "beam"):
            glb = self.dir / f"{shape}.glb"
            meta = self.run_flare("mesh", "--shape", shape, "--format", "glb", "--segments", "16", "--out", str(glb))
            raw = glb.read_bytes()
            magic, version, length = struct.unpack_from("<III", raw, 0)
            self.assertEqual(magic, 0x46546C67)
            self.assertEqual(version, 2)
            self.assertEqual(length, len(raw))
            self.assertGreater(meta["triangles"], 0)

        obj = self.dir / "slash.obj"
        self.run_flare("mesh", "--shape", "slash", "--format", "obj", "--segments", "16", "--out", str(obj))
        text = obj.read_text()
        self.assertIn("v ", text)
        self.assertIn("vn ", text)
        self.assertIn("f ", text)

    def test_luau_and_capabilities(self):
        luau = self.dir / "VoidSlash.luau"
        self.run_flare("luau", "--name", "VoidSlash", "--texture-id", "rbxassetid://12345", "--flipbook", "--out", str(luau))
        src = luau.read_text()
        self.assertIn("ParticleEmitter", src)
        self.assertIn("Grid4x4", src)
        self.assertIn("rbxassetid://12345", src)

        caps = self.run_flare("capabilities")
        self.assertEqual(caps["engine"], "ocean-flare")
        self.assertIn("glb", caps["builtInZeroDep"]["meshFormats"])


if __name__ == "__main__":
    unittest.main()
