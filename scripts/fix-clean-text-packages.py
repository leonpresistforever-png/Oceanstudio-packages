#!/usr/bin/env python3
"""Rebuild unzip and apt with clean Ocean Studio paths/sources, preserving real ARM64 binaries."""
from __future__ import annotations

import hashlib
import io
import json
import os
import pathlib
import subprocess
import sys
import tarfile
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "staging/ocean-termux-clean"
EPOCH = "1760000000"
OCEAN_PREFIX = "/data/data/studio.ocean.app/files/usr"
OCEAN_APT_REPO = "https://raw.githubusercontent.com/leonpresistforever-png/Oceanstudio-packages/main/apt"


def clamp_mtimes(root: pathlib.Path) -> None:
    ts = int(EPOCH)
    for dp, dns, fns in os.walk(root, followlinks=False):
        os.utime(dp, (ts, ts), follow_symlinks=False)
        for name in fns:
            os.utime(os.path.join(dp, name), (ts, ts), follow_symlinks=False)
        for name in dns:
            full = os.path.join(dp, name)
            if os.path.islink(full):
                os.utime(full, (ts, ts), follow_symlinks=False)


def repack_deb(src_deb: pathlib.Path, out_deb: pathlib.Path, new_version: str, patch_fn, dep_replace: tuple[str, str] | None = None) -> dict:
    with tempfile.TemporaryDirectory(prefix="ocean-clean-") as td:
        stage = pathlib.Path(td) / "pkg"
        stage.mkdir()
        # Extract data and control safely without changing host ownership.
        subprocess.run(["dpkg-deb", "-x", str(src_deb), str(stage)], check=True)
        debian = stage / "DEBIAN"
        debian.mkdir()
        ctrl_tar = subprocess.check_output(["dpkg-deb", "--ctrl-tarfile", str(src_deb)])
        with tarfile.open(fileobj=io.BytesIO(ctrl_tar)) as tf:
            tf.extractall(debian, filter="data")

        changes = patch_fn(stage)
        ctrl_path = debian / "control"
        lines = []
        replaced = False
        for line in ctrl_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("Version:"):
                lines.append(f"Version: {new_version}")
                replaced = True
            elif dep_replace and line.startswith("Depends:") and dep_replace[0] in line:
                lines.append(line.replace(dep_replace[0], dep_replace[1]))
                changes.append(f"Depends: {dep_replace[0]} -> {dep_replace[1]}")
            else:
                lines.append(line)
        if not replaced:
            raise RuntimeError(f"No Version field in {src_deb}")
        ctrl_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        clamp_mtimes(stage)
        subprocess.run(
            ["dpkg-deb", "--root-owner-group", "-Zxz", "-z6", "--build", str(stage), str(out_deb)],
            check=True,
            env=dict(os.environ, SOURCE_DATE_EPOCH=EPOCH),
        )
        ctrl_text = "\n".join(lines) + "\n"
        sys.path.insert(0, str(ROOT / "scripts"))
        from package_quality import assess_deb
        verdict = assess_deb(out_deb, ctrl_text)
        if verdict.reject:
            raise RuntimeError(f"{out_deb.name} rejected by package_quality: {verdict}")
        return {
            "source": src_deb.relative_to(ROOT).as_posix(),
            "output": out_deb.relative_to(ROOT).as_posix(),
            "version": new_version,
            "sha256": hashlib.sha256(out_deb.read_bytes()).hexdigest(),
            "changes": changes,
        }


def patch_unzip(stage: pathlib.Path) -> list[str]:
    zg = stage / OCEAN_PREFIX.lstrip("/") / "bin/zipgrep"
    if not zg.is_file():
        raise RuntimeError(f"Missing {zg}")
    text = zg.read_text(encoding="utf-8")
    old = "#!/data/data/com.termux/files/usr/bin/sh"
    new = f"#!{OCEAN_PREFIX}/bin/sh"
    if old not in text:
        raise RuntimeError("Expected Termux shebang not found in zipgrep")
    zg.write_text(text.replace(old, new, 1), encoding="utf-8")
    zg.chmod(0o755)
    return [f"zipgrep shebang -> {new}"]


def patch_apt(stage: pathlib.Path) -> list[str]:
    sources = stage / OCEAN_PREFIX.lstrip("/") / "etc/apt/sources.list"
    if not sources.is_file():
        raise RuntimeError(f"Missing {sources}")
    sources.write_text(
        "# Official Ocean Studio signed APT repository\n"
        f"deb [signed-by={OCEAN_PREFIX}/etc/apt/trusted.gpg.d/ocean.gpg] {OCEAN_APT_REPO} stable main\n",
        encoding="utf-8",
    )
    return [f"etc/apt/sources.list -> {OCEAN_APT_REPO}"]


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    receipts = []
    receipts.append(
        repack_deb(
            ROOT / "apt/pool/main/unzip_6.0-10_aarch64.deb",
            OUT_DIR / "unzip_6.0-10+ocean1_aarch64.deb",
            "6.0-10+ocean1",
            patch_unzip,
        )
    )
    receipts.append(
        repack_deb(
            ROOT / "apt/pool/main/apt_2.8.1-2_aarch64.deb",
            OUT_DIR / "apt_2.8.1-2+ocean1_aarch64.deb",
            "2.8.1-2+ocean1",
            patch_apt,
        )
    )
    receipts.append(
        repack_deb(
            ROOT / "apt/pool/main/apt-ftparchive_2.8.1-2_aarch64.deb",
            OUT_DIR / "apt-ftparchive_2.8.1-2+ocean1_aarch64.deb",
            "2.8.1-2+ocean1",
            lambda _stage: [],
            dep_replace=("apt (= 2.8.1-2)", "apt (= 2.8.1-2+ocean1)"),
        )
    )
    receipts.append(
        repack_deb(
            ROOT / "apt/pool/main/apt-transport-tor_2.8.1-2_all.deb",
            OUT_DIR / "apt-transport-tor_2.8.1-2+ocean1_all.deb",
            "2.8.1-2+ocean1",
            lambda _stage: [],
            dep_replace=("apt (= 2.8.1-2)", "apt (= 2.8.1-2+ocean1)"),
        )
    )
    (OUT_DIR / "text-clean-receipts.json").write_text(json.dumps(receipts, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(receipts, indent=2))


if __name__ == "__main__":
    main()
