#!/usr/bin/env python3
"""Build deterministic ocean-flare and ocean-mcp-server packages into staging/ocean-studio-tools."""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
PREFIX = pathlib.Path("data/data/studio.ocean.app/files/usr")
OUT_DIR = ROOT / "staging/ocean-studio-tools"
EPOCH = "1760000000"


def clamp_mtimes(root: pathlib.Path) -> None:
    ts = int(EPOCH)
    for dp, _, fns in os.walk(root, followlinks=False):
        os.utime(dp, (ts, ts), follow_symlinks=False)
        for fn in fns:
            os.utime(os.path.join(dp, fn), (ts, ts), follow_symlinks=False)


def build_deb(stage: pathlib.Path, out_path: pathlib.Path) -> str:
    clamp_mtimes(stage)
    subprocess.run(
        ["dpkg-deb", "--root-owner-group", "-Zxz", "-z6", "--build", str(stage), str(out_path)],
        check=True,
        env=dict(os.environ, SOURCE_DATE_EPOCH=EPOCH),
    )
    return hashlib.sha256(out_path.read_bytes()).hexdigest()


def main() -> None:
    sys.path.insert(0, str(ROOT / "scripts"))
    from package_quality import assess_deb

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    receipts = []

    with tempfile.TemporaryDirectory(prefix="ocean-studio-tools-") as td:
        work = pathlib.Path(td)

        # 1. ocean-flare
        flare_src = ROOT / "packages/ocean-flare"
        flare_stage = work / "ocean-flare"
        flare_bin = flare_stage / PREFIX / "bin"
        flare_share = flare_stage / PREFIX / "share/ocean-flare"
        flare_bin.mkdir(parents=True)
        flare_share.mkdir(parents=True)
        shutil.copy2(flare_src / "ocean-flare", flare_bin / "ocean-flare")
        (flare_bin / "ocean-flare").chmod(0o755)
        shutil.copy2(flare_src / "ocean-lib", flare_bin / "ocean-lib")
        (flare_bin / "ocean-lib").chmod(0o755)
        for name in ("flare_engine.py", "MeshBaker.java", "SKILL.md"):
            shutil.copy2(flare_src / name, flare_share / name)
        (flare_stage / "DEBIAN").mkdir()
        flare_ctl = (flare_src / "control").read_text(encoding="utf-8")
        (flare_stage / "DEBIAN/control").write_text(flare_ctl, encoding="utf-8")
        flare_deb = OUT_DIR / "ocean-flare_1.0.0-1+ocean1_all.deb"
        flare_sha = build_deb(flare_stage, flare_deb)
        verdict = assess_deb(flare_deb, flare_ctl)
        assert not verdict.reject, f"ocean-flare rejected: {verdict}"
        receipts.append({"package": "ocean-flare", "version": "1.0.0-1+ocean1", "deb": flare_deb.name, "sha256": flare_sha})

        # 2. ocean-mcp-server
        mcp_src = ROOT / "packages/ocean-mcp-server"
        mcp_stage = work / "ocean-mcp-server"
        mcp_bin = mcp_stage / PREFIX / "bin"
        mcp_share = mcp_stage / PREFIX / "share/ocean-mcp-server"
        mcp_bin.mkdir(parents=True)
        mcp_share.mkdir(parents=True)
        shutil.copy2(mcp_src / "ocean-mcp-server", mcp_bin / "ocean-mcp-server")
        (mcp_bin / "ocean-mcp-server").chmod(0o755)
        shutil.copy2(mcp_src / "server.mjs", mcp_share / "server.mjs")
        (mcp_stage / "DEBIAN").mkdir()
        mcp_ctl = (mcp_src / "control").read_text(encoding="utf-8")
        (mcp_stage / "DEBIAN/control").write_text(mcp_ctl, encoding="utf-8")
        mcp_deb = OUT_DIR / "ocean-mcp-server_1.0.0-1+ocean1_all.deb"
        mcp_sha = build_deb(mcp_stage, mcp_deb)
        verdict = assess_deb(mcp_deb, mcp_ctl)
        assert not verdict.reject, f"ocean-mcp-server rejected: {verdict}"
        receipts.append({"package": "ocean-mcp-server", "version": "1.0.0-1+ocean1", "deb": mcp_deb.name, "sha256": mcp_sha})

    (OUT_DIR / "build-receipts.json").write_text(json.dumps(receipts, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(receipts, indent=2))


if __name__ == "__main__":
    main()
