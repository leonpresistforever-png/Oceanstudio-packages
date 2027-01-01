#!/usr/bin/env python3
"""Cross-compile real Ocean-independent Android aarch64 (API 28) native packages from pinned upstream sources."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "sources/real-native-batch/manifest.json"
PREFIX_REL = "data/data/studio.ocean.app/files/usr"
PREFIX_ABS = "/" + PREFIX_REL
EPOCH = "1760000000"


def run(cmd, cwd=None, env=None):
    print("+", " ".join(str(c) for c in cmd), flush=True)
    subprocess.run([str(c) for c in cmd], cwd=cwd, env=env, check=True)


def fetch(url: str, sha256: str, cache: pathlib.Path) -> pathlib.Path:
    cache.mkdir(parents=True, exist_ok=True)
    dest = cache / url.rsplit("/", 1)[-1]
    if not dest.is_file():
        req = urllib.request.Request(url, headers={"User-Agent": "OceanStudio/1.0"})
        with urllib.request.urlopen(req, timeout=60) as r:
            dest.write_bytes(r.read())
    actual = hashlib.sha256(dest.read_bytes()).hexdigest()
    if actual != sha256:
        raise RuntimeError(f"SHA-256 mismatch for {dest.name}: {actual} != {sha256}")
    return dest


def extract(archive: pathlib.Path, work: pathlib.Path) -> pathlib.Path:
    target = work / archive.name.split(".tar")[0]
    target.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive) as tf:
        tf.extractall(target, filter="data")
    entries = list(target.iterdir())
    return entries[0] if len(entries) == 1 and entries[0].is_dir() else target


def check_elf_dir(root: pathlib.Path, readelf: pathlib.Path) -> list[dict]:
    found = []
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.is_symlink():
            continue
        with p.open("rb") as fh:
            hdr = fh.read(6)
        if hdr != b"\x7fELF\x02\x01":
            continue
        out = subprocess.check_output([str(readelf), "-h", "-d", str(p)], text=True)
        if "AArch64" not in out:
            raise RuntimeError(f"Non-AArch64 ELF: {p}")
        data = p.read_bytes()
        if b"com.termux" in data.lower():
            raise RuntimeError(f"Forbidden Termux string in {p}")
        phoff = struct.unpack_from("<Q", data, 32)[0]
        phentsize, phnum = struct.unpack_from("<HH", data, 54)
        min_align = None
        for i in range(phnum):
            off = phoff + i * phentsize
            if struct.unpack_from("<I", data, off)[0] == 1:
                al = struct.unpack_from("<Q", data, off + 48)[0]
                min_align = al if min_align is None else min(min_align, al)
        if min_align is not None and min_align < 16384:
            raise RuntimeError(f"PT_LOAD p_align < 16384 ({min_align}) in {p}")
        found.append({"file": p.relative_to(root).as_posix(), "size": p.stat().st_size, "minLoadAlign": min_align})
    if not found:
        raise RuntimeError(f"No ELF64 aarch64 outputs found in {root}")
    return found


def clamp_mtimes(root: pathlib.Path) -> None:
    ts = int(EPOCH)
    for dp, _, fns in os.walk(root, followlinks=False):
        os.utime(dp, (ts, ts), follow_symlinks=False)
        for fn in fns:
            os.utime(os.path.join(dp, fn), (ts, ts), follow_symlinks=False)


def pack_deb(stage: pathlib.Path, out_dir: pathlib.Path, meta: dict, readelf: pathlib.Path, assess_deb) -> dict:
    prefix_root = stage / PREFIX_REL
    elfs = check_elf_dir(prefix_root, readelf)
    debian = stage / "DEBIAN"
    debian.mkdir(parents=True, exist_ok=True)
    ctrl = (
        f"Package: {meta['name']}\n"
        f"Version: {meta['version']}\n"
        "Architecture: aarch64\n"
        "Maintainer: OceanStudio <packages@ocean.studio>\n"
        f"Section: {meta['section']}\n"
        "Priority: optional\n"
        f"Homepage: {meta['homepage']}\n"
        f"Description: {meta['description']}\n"
        " Compiled cleanly from pinned official upstream source for Ocean Studio Android API 28.\n"
    )
    (debian / "control").write_text(ctrl, encoding="utf-8")
    safe_ver = meta["version"].split(":", 1)[-1]
    out_deb = out_dir / f"{meta['name']}_{safe_ver}_aarch64.deb"
    clamp_mtimes(stage)
    run(
        ["dpkg-deb", "--root-owner-group", "-Zxz", "-z6", "--build", str(stage), str(out_deb)],
        env=dict(os.environ, SOURCE_DATE_EPOCH=EPOCH),
    )
    verdict = assess_deb(out_deb, ctrl)
    if verdict.reject:
        raise RuntimeError(f"{out_deb.name} rejected: {verdict}")
    return {
        "package": meta["name"],
        "version": meta["version"],
        "deb": out_deb.name,
        "size": out_deb.stat().st_size,
        "sha256": hashlib.sha256(out_deb.read_bytes()).hexdigest(),
        "replaces": meta["replaces"],
        "elfCount": len(elfs),
        "elfs": elfs[:8],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ndk", type=pathlib.Path, required=True)
    parser.add_argument("--output", type=pathlib.Path, default=ROOT / "staging/real-native-batch")
    parser.add_argument("--cache", type=pathlib.Path, default=pathlib.Path("/tmp/ocean-native-cache"))
    parser.add_argument("--jobs", type=int, default=4)
    args = parser.parse_args()

    sys.path.insert(0, str(ROOT / "scripts"))
    from package_quality import assess_deb

    tools = args.ndk.resolve() / "toolchains/llvm/prebuilt/linux-x86_64/bin"
    cc = tools / "aarch64-linux-android28-clang"
    cxx = tools / "aarch64-linux-android28-clang++"
    ar = tools / "llvm-ar"
    ranlib = tools / "llvm-ranlib"
    strip = tools / "llvm-strip"
    readelf = tools / "llvm-readelf"
    ldflags = "-Wl,-z,max-page-size=16384"
    cflags = "-O2 -fPIC"

    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    args.output.mkdir(parents=True, exist_ok=True)
    receipts = []

    with tempfile.TemporaryDirectory(prefix="ocean-native-batch-") as td:
        work = pathlib.Path(td)
        for meta in manifest["packages"]:
            name = meta["name"]
            print(f"\n=== Building real {name} {meta['version']} ===", flush=True)
            archive = fetch(meta["url"], meta["sha256"], args.cache)
            src = extract(archive, work)
            stage = work / f"stage-{name}"
            dst_prefix = stage / PREFIX_REL
            dst_prefix.mkdir(parents=True, exist_ok=True)
            (dst_prefix / "bin").mkdir(exist_ok=True)

            try:
                if name == "lua":
                    run(
                        [
                            "make", "-C", src / "src", f"-j{args.jobs}", "linux",
                            f"CC={cc}", f"AR={ar} rcu", f"RANLIB={ranlib}",
                            f"MYCFLAGS={cflags} -DLUA_USE_POSIX -DLUA_USE_DLOPEN",
                            f"MYLDFLAGS={ldflags}",
                            "MYLIBS=-ldl -lm",
                        ]
                    )
                    for b in ("lua", "luac"):
                        shutil.copy2(src / "src" / b, dst_prefix / "bin" / b)
                        run([strip, dst_prefix / "bin" / b])
                        (dst_prefix / "bin" / b).chmod(0o755)
                    (dst_prefix / "lib").mkdir(exist_ok=True)
                    shutil.copy2(src / "src/liblua.a", dst_prefix / "lib/liblua.a")
                    (dst_prefix / "include").mkdir(exist_ok=True)
                    for h in ("lua.h", "luaconf.h", "lualib.h", "lauxlib.h", "lua.hpp"):
                        shutil.copy2(src / "src" / h, dst_prefix / "include" / h)

                elif name == "tree":
                    run(
                        [
                            "make", "-C", src, f"-j{args.jobs}",
                            f"CC={cc}",
                            f"CFLAGS={cflags} -Wall -DLINUX -D_LARGEFILE64_SOURCE -D_FILE_OFFSET_BITS=64",
                            f"LDFLAGS={ldflags}",
                        ]
                    )
                    shutil.copy2(src / "tree", dst_prefix / "bin/tree")
                    run([strip, dst_prefix / "bin/tree"])
                    (dst_prefix / "bin/tree").chmod(0o755)

                elif name == "dash":
                    sys_h = src / "src/system.h"
                    stxt = sys_h.read_text(encoding="utf-8")
                    if "sigsetmask(0);" in stxt:
                        sys_h.write_text(
                            stxt.replace(
                                "sigsetmask(0);",
                                "{ sigset_t _ocean_m; sigemptyset(&_ocean_m); sigprocmask(SIG_SETMASK, &_ocean_m, NULL); }",
                                1,
                            ),
                            encoding="utf-8",
                        )
                    jobs_c = src / "src/jobs.c"
                    jtxt = jobs_c.read_text(encoding="utf-8")
                    if "wait3(status, flags, NULL)" in jtxt:
                        jobs_c.write_text(
                            jtxt.replace("wait3(status, flags, NULL)", "wait4(-1, status, flags, NULL)", 1),
                            encoding="utf-8",
                        )
                    run(["./autogen.sh"], cwd=src)
                    env = dict(
                        os.environ,
                        CC=str(cc), AR=str(ar), RANLIB=str(ranlib), STRIP=str(strip),
                        CFLAGS=f"{cflags} -D__ANDROID__",
                        LDFLAGS=ldflags,
                    )
                    run(
                        [
                            "./configure",
                            "--host=aarch64-linux-android",
                            f"--prefix={PREFIX_ABS}",
                            "--disable-fnmatch",
                        ],
                        cwd=src,
                        env=env,
                    )
                    run(["make", f"-j{args.jobs}"], cwd=src, env=env)
                    shutil.copy2(src / "src/dash", dst_prefix / "bin/dash")
                    run([strip, dst_prefix / "bin/dash"])
                    (dst_prefix / "bin/dash").chmod(0o755)

                elif name == "libzopfli":
                    bdir = work / "build-zopfli"
                    run(
                        [
                            "cmake", "-S", src, "-B", bdir, "-G", "Ninja",
                            "-DCMAKE_SYSTEM_NAME=Android",
                            "-DCMAKE_ANDROID_ARCH_ABI=arm64-v8a",
                            "-DCMAKE_SYSTEM_VERSION=28",
                            f"-DCMAKE_ANDROID_NDK={args.ndk.resolve()}",
                            "-DCMAKE_BUILD_TYPE=Release",
                            "-DZOPFLI_BUILD_SHARED=ON",
                            f"-DCMAKE_INSTALL_PREFIX={PREFIX_ABS}",
                            f"-DCMAKE_SHARED_LINKER_FLAGS={ldflags}",
                            f"-DCMAKE_EXE_LINKER_FLAGS={ldflags}",
                        ]
                    )
                    run(["cmake", "--build", bdir, f"-j{args.jobs}"])
                    run(["cmake", "--install", bdir], env=dict(os.environ, DESTDIR=str(stage)))

                elif name == "fmt":
                    bdir = work / "build-fmt"
                    run(
                        [
                            "cmake", "-S", src, "-B", bdir, "-G", "Ninja",
                            "-DCMAKE_SYSTEM_NAME=Android",
                            "-DCMAKE_ANDROID_ARCH_ABI=arm64-v8a",
                            "-DCMAKE_SYSTEM_VERSION=28",
                            f"-DCMAKE_ANDROID_NDK={args.ndk.resolve()}",
                            "-DCMAKE_BUILD_TYPE=Release",
                            "-DBUILD_SHARED_LIBS=ON",
                            "-DFMT_TEST=OFF",
                            "-DFMT_DOC=OFF",
                            f"-DCMAKE_INSTALL_PREFIX={PREFIX_ABS}",
                            f"-DCMAKE_SHARED_LINKER_FLAGS={ldflags}",
                            "-DCMAKE_CXX_FLAGS=-fPIC",
                        ]
                    )
                    run(["cmake", "--build", bdir, f"-j{args.jobs}"])
                    run(["cmake", "--install", bdir], env=dict(os.environ, DESTDIR=str(stage)))

                elif name == "tinycc":
                    run(
                        [
                            "./configure",
                            f"--prefix={PREFIX_ABS}",
                            "--cpu=aarch64",
                            f"--cc={cc}",
                            f"--ar={ar}",
                            f"--strip={strip}",
                            f"--extra-cflags={cflags}",
                            f"--extra-ldflags={ldflags}",
                        ],
                        cwd=src,
                    )
                    run(["make", f"-j{args.jobs}", "tcc", "libtcc.a"], cwd=src)
                    shutil.copy2(src / "tcc", dst_prefix / "bin/tcc")
                    run([strip, dst_prefix / "bin/tcc"])
                    (dst_prefix / "bin/tcc").chmod(0o755)
                    (dst_prefix / "lib").mkdir(exist_ok=True)
                    shutil.copy2(src / "libtcc.a", dst_prefix / "lib/libtcc.a")
                    (dst_prefix / "include").mkdir(exist_ok=True)
                    shutil.copy2(src / "libtcc.h", dst_prefix / "include/libtcc.h")

                elif name == "luau":
                    bdir = work / "build-luau"
                    run(
                        [
                            "cmake", "-S", src, "-B", bdir, "-G", "Ninja",
                            "-DCMAKE_SYSTEM_NAME=Android",
                            "-DCMAKE_ANDROID_ARCH_ABI=arm64-v8a",
                            "-DCMAKE_SYSTEM_VERSION=28",
                            f"-DCMAKE_ANDROID_NDK={args.ndk.resolve()}",
                            "-DCMAKE_BUILD_TYPE=Release",
                            "-DLUAU_BUILD_TESTS=OFF",
                            "-DCMAKE_CXX_FLAGS=-fPIC -O2",
                            f"-DCMAKE_EXE_LINKER_FLAGS=-static-libstdc++ {ldflags}",
                        ]
                    )
                    run(["cmake", "--build", bdir, "--target", "Luau.Repl.CLI", "Luau.Analyze.CLI", f"-j{args.jobs}"])
                    for src_name, dst_name in (("luau", "luau"), ("luau-analyze", "luau-analyze")):
                        found = next((p for p in (bdir / src_name, bdir / "bin" / src_name) if p.is_file()), None)
                        if found is None:
                            raise RuntimeError(f"Built Luau binary {src_name} not found under {bdir}")
                        shutil.copy2(found, dst_prefix / "bin" / dst_name)
                        run([strip, dst_prefix / "bin" / dst_name])
                        (dst_prefix / "bin" / dst_name).chmod(0o755)

                r = pack_deb(stage, args.output, meta, readelf, assess_deb)
                receipts.append(r)
                print(f"SUCCESS {name} {meta['version']} ({r['size']}B, {r['elfCount']} ELFs)", flush=True)
            except Exception as exc:
                print(f"FAILED {name}: {exc}", flush=True)
                receipts.append({"package": name, "version": meta["version"], "error": str(exc)})

    (args.output / "build-receipts.json").write_text(json.dumps(receipts, indent=2) + "\n", encoding="utf-8")
    ok = [r for r in receipts if "sha256" in r]
    bad = [r for r in receipts if "error" in r]
    print(f"\nSummary: {len(ok)} succeeded, {len(bad)} failed")
    if bad:
        print("Failures:", [b["package"] for b in bad])


if __name__ == "__main__":
    main()
