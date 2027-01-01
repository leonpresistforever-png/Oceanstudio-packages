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
        for script_name in ("postinst", "preinst", "prerm", "postrm", "config"):
            sp = debian / script_name
            if sp.is_file():
                sp.chmod(0o755)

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


def replace_all_termux_str(obj):
    if isinstance(obj, str):
        return (
            obj.replace("/home/builder/.termux-build/python/src", f"{OCEAN_PREFIX}/src/python")
               .replace("/home/builder/.termux-build/python/build", f"{OCEAN_PREFIX}/src/python/build")
               .replace("/home/builder/.termux-build/_cache/android-r29-api-24-v4", f"{OCEAN_PREFIX}/share/ocean/ndk")
               .replace("/home/builder/.termux-build", f"{OCEAN_PREFIX}/share/ocean/build")
               .replace(".termux-build", "ocean-build")
               .replace("com.termux", "studio.ocean.app")
               .replace("termux", "ocean")
               .replace("Termux", "Ocean OS")
        )
    if isinstance(obj, list):
        return [replace_all_termux_str(v) for v in obj]
    if isinstance(obj, dict):
        return {k: replace_all_termux_str(v) for k, v in obj.items()}
    return obj


def patch_python(stage: pathlib.Path) -> list[str]:
    changes = []
    sc_path = stage / OCEAN_PREFIX.lstrip("/") / "lib/python3.14/_sysconfig_vars__android_aarch64-linux-android.json"
    if not sc_path.is_file():
        raise RuntimeError(f"Missing {sc_path}")
    orig_data = json.loads(sc_path.read_text(encoding="utf-8"))
    orig_keys = list(orig_data.keys())
    patched = replace_all_termux_str(orig_data)
    assert list(patched.keys()) == orig_keys, "JSON key set must remain identical"
    serialized = json.dumps(patched, indent=2) + "\n"
    if "termux" in serialized.lower():
        raise RuntimeError("Leftover termux reference remains in _sysconfig_vars JSON")
    sc_path.write_text(serialized, encoding="utf-8")
    changes.append(f"patched _sysconfig_vars JSON ({len(orig_keys)} keys preserved, 0 termux refs)")

    py3c = stage / OCEAN_PREFIX.lstrip("/") / "bin/py3compile"
    if py3c.is_file():
        txt = py3c.read_text(encoding="utf-8")
        new_txt = txt.replace("Termux package name", "Ocean OS package name").replace("termux", "ocean")
        if new_txt != txt:
            py3c.write_text(new_txt, encoding="utf-8")
            py3c.chmod(0o755)
            changes.append("py3compile help text -> Ocean OS")
    return changes


def patch_alternatives_comment(stage: pathlib.Path) -> list[str]:
    changes = []
    debian = stage / "DEBIAN"
    for name in ("postinst", "prerm", "preinst", "postrm"):
        p = debian / name
        if p.is_file():
            txt = p.read_text(encoding="utf-8")
            new_txt = txt.replace("termux_step_create_alternatives", "ocean_step_create_alternatives")
            if new_txt != txt:
                p.write_text(new_txt, encoding="utf-8")
                p.chmod(0o755)
                changes.append(f"{name}: termux_step_create_alternatives -> ocean_step_create_alternatives")
    return changes


def build_ocean_ffmpeg_deb(out_deb: pathlib.Path) -> dict:
    """Replace broken glibc ffmpeg 8.1.2 with Ocean-native Android Bionic wrappers + isolated lib dir.

    Isolating ONLY libav*/libsw*/libmbed* symlinks in $PREFIX/lib/ocean-ffmpeg avoids putting
    $PREFIX/lib/liblzma.so into LD_LIBRARY_PATH, eliminating the Android libunwindstack
    'cannot locate symbol Xzs_Construct' linker collision while preserving all commands.
    """
    libs = [
        "libavdevice.so",
        "libavfilter.so",
        "libavformat.so",
        "libavcodec.so",
        "libswresample.so",
        "libswscale.so",
        "libavutil.so",
        "libmbedtls.so",
        "libmbedx509.so",
        "libmbedcrypto.so",
    ]
    with tempfile.TemporaryDirectory(prefix="ocean-ffmpeg-pkg-") as td:
        stage = pathlib.Path(td) / "pkg"
        prefix = stage / OCEAN_PREFIX.lstrip("/")
        bin_dir = prefix / "bin"
        iso_dir = prefix / "lib/ocean-ffmpeg"
        debian = stage / "DEBIAN"
        bin_dir.mkdir(parents=True)
        iso_dir.mkdir(parents=True)
        debian.mkdir(parents=True)

        for lib in libs:
            (iso_dir / lib).symlink_to(f"../{lib}")

        for tool, target in (("ffmpeg", "ocean-ffmpeg"), ("ffprobe", "ocean-ffprobe")):
            w = bin_dir / tool
            w.write_text(
                f"#!{OCEAN_PREFIX}/bin/bash\n"
                "set -euo pipefail\n"
                f'PREFIX="${{PREFIX:-{OCEAN_PREFIX}}}"\n'
                'ISO="$PREFIX/lib/ocean-ffmpeg"\n'
                'if [[ -n "${HOME:-}" && -d "$HOME/.local/lib" ]]; then\n'
                '  export LD_LIBRARY_PATH="$ISO:$HOME/.local/lib"\n'
                "else\n"
                '  export LD_LIBRARY_PATH="$ISO"\n'
                "fi\n"
                f'exec "$PREFIX/bin/{target}" "$@"\n',
                encoding="utf-8",
            )
            w.chmod(0o755)

        ctrl = (
            "Package: ffmpeg\n"
            "Version: 8.1.2-1+ocean2\n"
            "Architecture: aarch64\n"
            "Maintainer: OceanStudio <packages@ocean.studio>\n"
            "Section: utils\n"
            "Priority: optional\n"
            "Depends: ocean-ffmpeg-native (= 8.1.2-1+ocean2), libavdevice, libavcodec, libavfilter, libavformat, libavutil, libswresample, libswscale, libmbedtls, libmbedx509, libmbedcrypto\n"
            "Homepage: https://ffmpeg.org/\n"
            "Description: Complete Android Bionic FFmpeg 8.1.2 media toolkit for Ocean Studio\n"
            " Routes ffmpeg and ffprobe to ocean-ffmpeg-native with an isolated runtime lib\n"
            " search path so Android system liblzma.so is never shadowed.\n"
        )
        (debian / "control").write_text(ctrl, encoding="utf-8")
        clamp_mtimes(stage)
        subprocess.run(
            ["dpkg-deb", "--root-owner-group", "-Zxz", "-z6", "--build", str(stage), str(out_deb)],
            check=True,
            env=dict(os.environ, SOURCE_DATE_EPOCH=EPOCH),
        )
        sys.path.insert(0, str(ROOT / "scripts"))
        from package_quality import assess_deb
        verdict = assess_deb(out_deb, ctrl)
        if verdict.reject:
            raise RuntimeError(f"{out_deb.name} rejected by package_quality: {verdict}")
        return {
            "source": "ocean-ffmpeg-native (= 8.1.2-1+ocean2)",
            "output": out_deb.relative_to(ROOT).as_posix(),
            "version": "8.1.2-1+ocean2",
            "sha256": hashlib.sha256(out_deb.read_bytes()).hexdigest(),
            "changes": [
                "replaced glibc ffmpeg 8.1.2 with Android Bionic ocean-ffmpeg-native wrappers",
                "added full libav*/libsw*/libmbed* Depends metadata",
                "isolated $PREFIX/lib/ocean-ffmpeg symlinks to prevent Xzs_Construct liblzma shadowing",
            ],
        }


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
    receipts.append(
        repack_deb(
            ROOT / "apt/pool/main/coding-ecosystem-suite_1.0.0-1_all.deb",
            OUT_DIR / "coding-ecosystem-suite_1.0.0-1+ocean1_all.deb",
            "1.0.0-1+ocean1",
            lambda _stage: [],
            dep_replace=("invoke (= 1.0.0-1)", "invoke (= 3.0.4-1+ocean1)"),
        )
    )
    receipts.append(
        repack_deb(
            ROOT / "apt/pool/main/ocean-ai-dev-superpack_1.0.0-1_all.deb",
            OUT_DIR / "ocean-ai-dev-superpack_1.0.0-1+ocean1_all.deb",
            "1.0.0-1+ocean1",
            lambda _stage: [],
            dep_replace=("coding-ecosystem-suite (= 1.0.0-1)", "coding-ecosystem-suite (= 1.0.0-1+ocean1)"),
        )
    )
    receipts.append(build_ocean_ffmpeg_deb(OUT_DIR / "ffmpeg_8.1.2-1+ocean2_aarch64.deb"))
    receipts.append(
        repack_deb(
            ROOT / "apt/pool/main/python_3.14.6-1_aarch64.deb",
            OUT_DIR / "python_3.14.6-1+ocean1_aarch64.deb",
            "3.14.6-1+ocean1",
            patch_python,
        )
    )
    for pkg, arch in (
        ("python-ensurepip-wheels", "all"),
        ("python-static", "aarch64"),
        ("python-tkinter", "aarch64"),
    ):
        receipts.append(
            repack_deb(
                ROOT / f"apt/pool/main/{pkg}_3.14.6-1_{arch}.deb",
                OUT_DIR / f"{pkg}_3.14.6-1+ocean1_{arch}.deb",
                "3.14.6-1+ocean1",
                lambda _stage: [],
                dep_replace=("python (= 3.14.6-1)", "python (= 3.14.6-1+ocean1)"),
            )
        )
    for pkg, old_ver, new_ver in (
        ("coreutils", "9.11-1", "9.11-1+ocean1"),
        ("less", "704", "704+ocean1"),
        ("lua54", "5.4.8-10", "5.4.8-10+ocean1"),
        ("micro", "2.0.15-2", "2.0.15-2+ocean1"),
        ("nano", "9.2-1", "9.2-1+ocean1"),
        ("util-linux", "2.42.1-4", "2.42.1-4+ocean1"),
        ("vim", "9.2.1000", "9.2.1000+ocean1"),
    ):
        receipts.append(
            repack_deb(
                ROOT / f"apt/pool/main/{pkg}_{old_ver}_aarch64.deb",
                OUT_DIR / f"{pkg}_{new_ver}_aarch64.deb",
                new_ver,
                patch_alternatives_comment,
            )
        )
    for pkg, base_pkg, old_ver, new_ver in (
        ("lua54-static", "lua54", "5.4.8-10", "5.4.8-10+ocean1"),
        ("util-linux-static", "util-linux", "2.42.1-4", "2.42.1-4+ocean1"),
    ):
        receipts.append(
            repack_deb(
                ROOT / f"apt/pool/main/{pkg}_{old_ver}_aarch64.deb",
                OUT_DIR / f"{pkg}_{new_ver}_aarch64.deb",
                new_ver,
                lambda _stage: [],
                dep_replace=(f"{base_pkg} (= {old_ver})", f"{base_pkg} (= {new_ver})"),
            )
        )
    (OUT_DIR / "text-clean-receipts.json").write_text(json.dumps(receipts, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(receipts, indent=2))


if __name__ == "__main__":
    main()
