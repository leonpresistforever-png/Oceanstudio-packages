#!/usr/bin/env python3
"""Build an Ocean-independent OpenJDK 21 (JRE headless + JDK) from official upstream jdk21u source.

Key design guarantees:
- Compiles from official openjdk/jdk21u (pinned tag & commit SHA), FreeType, and CUPS headers.
- Targets aarch64-linux-android28 with 16 KiB ELF load-segment alignment (-Wl,-z,max-page-size=16384).
- Links C++ statically (-static-libstdc++) so there is zero libc++_shared.so vs /system/lib64/libc++.so clash.
- Does NOT depend on libandroid-shmem.so, libandroid-spawn.so, liblog.so, or any Termux library/path.
- Splits JRE-headless and JDK cleanly with disjoint ownership and invokes scripts/repair-openjdk21.py
  as a fail-closed gate verifying zero Termux paths, zero fake relocation symlinks, and clean postinst.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import stat
import struct
import subprocess
import tarfile
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "sources/openjdk-21/manifest.json"
DEFAULT_OUT = ROOT / "staging/openjdk-21-repair"
OCEAN_PREFIX = "/data/data/studio.ocean.app/files/usr"
JVM_REL = "lib/jvm/java-21-openjdk"
JRE_BINARIES = frozenset({"java", "keytool", "rmiregistry", "jwebserver"})
FORBIDDEN_NEEDED = (
    "libc++_shared.so",
    "/system/lib64/libc++.so",
    "liblog.so",
    "libandroid-shmem.so",
    "libandroid-spawn.so",
    "libc.so.6",
    "libm.so.6",
    "ld-linux-aarch64",
)


def run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run([str(c) for c in cmd], check=True, **kwargs)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download_and_extract(item: dict, work: Path) -> Path:
    archive = work / Path(item["url"]).name
    with urllib.request.urlopen(item["url"], timeout=180) as resp, archive.open("wb") as out:
        shutil.copyfileobj(resp, out)
    actual = sha256_file(archive)
    if actual != item["sha256"]:
        raise RuntimeError(f"SHA-256 mismatch for {archive.name}: expected {item['sha256']}, got {actual}")
    target = work / f"{item['name']}-{item['version']}"
    with tarfile.open(archive) as tf:
        tf.extractall(work, filter="data")
    if not target.is_dir():
        raise RuntimeError(f"Expected extracted directory not found: {target}")
    return target


def replace_once(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    count = text.count(old)
    if count != 1:
        raise RuntimeError(f"Expected exactly 1 match in {path} (found {count}): {old!r}")
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def apply_ocean_android_patches(jdk_src: Path) -> None:
    """Apply minimal, auditable Android API 28 portability edits directly to upstream jdk21u."""
    os_linux = jdk_src / "src/hotspot/os/linux/os_linux.cpp"
    replace_once(
        os_linux,
        'const char* os::get_temp_directory() { return "/tmp"; }',
        'const char* os::get_temp_directory() {\n'
        '#ifdef __ANDROID__\n'
        '  const char* tmp = ::getenv("TMPDIR");\n'
        '  return (tmp != nullptr && tmp[0] != \'\\0\') ? tmp : "'
        f'{OCEAN_PREFIX}/tmp";\n'
        '#else\n'
        '  return "/tmp";\n'
        '#endif\n'
        '}',
    )

    replace_once(
        os_linux,
        "return ::getloadavg(loadavg, nelem);",
        "#if defined(__ANDROID__) && __ANDROID_API__ < 29\n"
        "  return -1;\n"
        "#else\n"
        "  return ::getloadavg(loadavg, nelem);\n"
        "#endif",
    )

    resolver = jdk_src / "src/java.base/unix/classes/sun/net/dns/ResolverConfigurationImpl.java"
    replace_once(
        resolver,
        'new BufferedReader(new FileReader("/etc/resolv.conf"));',
        f'new BufferedReader(new FileReader(System.getProperty("ext.net.resolvPath", "{OCEAN_PREFIX}/etc/resolv.conf")));',
    )

    # Headless Android builds have no Linux ALSA daemon; skip ALSA and libjsound.
    libraries_m4 = jdk_src / "make/autoconf/libraries.m4"
    replace_once(
        libraries_m4,
        '  # Check if alsa is needed\n  if test "x$OPENJDK_TARGET_OS" = xlinux; then',
        '  # Check if alsa is needed\n  if test "x$OPENJDK_TARGET_OS" = xlinux && test "x$ENABLE_HEADLESS_ONLY" != xtrue; then',
    )
    desktop_lib = jdk_src / "make/modules/java.desktop/Lib.gmk"
    replace_once(
        desktop_lib,
        "ifeq ($(call isTargetOs, aix), false)\n",
        "ifeq ($(call isTargetOs, aix), false)\nifeq ($(ENABLE_HEADLESS_ONLY), false)\n",
    )
    replace_once(
        desktop_lib,
        "  TARGETS += $(BUILD_LIBJSOUND)\n\nendif",
        "  TARGETS += $(BUILD_LIBJSOUND)\n\nendif\nendif",
    )

    # Android Bionic <linux/elf.h> already defines ELF_ST_TYPE(x) and omits glibc ELF64_ST_TYPE.
    elf_file_hpp = jdk_src / "src/hotspot/share/utilities/elfFile.hpp"
    replace_once(
        elf_file_hpp,
        "#if !defined(_ALLBSD_SOURCE) || defined(__APPLE__)\n#define ELF_ST_TYPE ELF64_ST_TYPE\n#endif",
        "#if (!defined(_ALLBSD_SOURCE) || defined(__APPLE__)) && !defined(__ANDROID__)\n#define ELF_ST_TYPE ELF64_ST_TYPE\n#endif",
    )

    # Android Bionic omits glibc confstr(_CS_GNU_LIBC_VERSION/_CS_GNU_LIBPTHREAD_VERSION) and dlinfo().
    replace_once(
        os_linux,
        '#if !defined(_CS_GNU_LIBC_VERSION) || \\\n    !defined(_CS_GNU_LIBPTHREAD_VERSION)\n  #error "glibc too old (< 2.3.2)"\n#endif\n\n#ifdef MUSL_LIBC\n  // confstr() from musl libc returns EINVAL for\n  // _CS_GNU_LIBC_VERSION and _CS_GNU_LIBPTHREAD_VERSION\n  os::Linux::set_libc_version("musl - unknown");\n  os::Linux::set_libpthread_version("musl - unknown");\n#else',
        '#ifdef __ANDROID__\n  os::Linux::set_libc_version("bionic");\n  os::Linux::set_libpthread_version("bionic-pthread");\n#elif defined(MUSL_LIBC)\n  // confstr() from musl libc returns EINVAL for\n  // _CS_GNU_LIBC_VERSION and _CS_GNU_LIBPTHREAD_VERSION\n  os::Linux::set_libc_version("musl - unknown");\n  os::Linux::set_libpthread_version("musl - unknown");\n#else\n#if !defined(_CS_GNU_LIBC_VERSION) || \\\n    !defined(_CS_GNU_LIBPTHREAD_VERSION)\n  #error "glibc too old (< 2.3.2)"\n#endif',
    )
    replace_once(
        os_linux,
        "  int res_dli = ::dlinfo(lib, RTLD_DI_LINKMAP, &lmap);\n  if (res_dli == 0) {\n    l_path = lmap->l_name;\n  }",
        "#ifdef __ANDROID__\n  (void)lmap;\n#else\n  int res_dli = ::dlinfo(lib, RTLD_DI_LINKMAP, &lmap);\n  if (res_dli == 0) {\n    l_path = lmap->l_name;\n  }\n#endif",
    )

    # Android Bionic <sys/socket.h> does not transitively pull in <netinet/in.h> for sockaddr_in{,6}.
    net_util_md_h = jdk_src / "src/java.base/unix/native/libnet/net_util_md.h"
    replace_once(
        net_util_md_h,
        "#include <sys/socket.h>\n",
        "#include <netinet/in.h>\n#include <sys/socket.h>\n",
    )

    # Android Bionic omits glibc prstatus_t/sys/procfs.h needed by Hotspot Serviceability Agent (libsaproc).
    sa_lib_gmk = jdk_src / "make/modules/jdk.hotspot.agent/Lib.gmk"
    replace_once(
        sa_lib_gmk,
        "TARGETS += $(BUILD_LIBSA)\n",
        "# Disabled for Android API 28 Bionic (no prstatus_t)\n",
    )


def write_wrappers(work: Path, tools: Path, target: str) -> tuple[Path, Path]:
    wrap_dir = work / "wrappers"
    wrap_dir.mkdir(parents=True, exist_ok=True)
    cc_real = tools / f"{target}28-clang"
    cxx_real = tools / f"{target}28-clang++"
    for name, real, extra in (
        ("ocean-clang", cc_real, []),
        ("ocean-clang++", cxx_real, ["-static-libstdc++"]),
    ):
        wrapper = wrap_dir / name
        extra_str = " ".join(extra)
        wrapper.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            "if [ \"${1:-}\" = \"--version\" ]; then\n"
            f"  exec \"{real}\" --version\n"
            "fi\n"
            "args=()\n"
            "for a in \"$@\"; do\n"
            "  case \"$a\" in\n"
            "    -fno-var-tracking-assignments) ;;\n"
            "    *) args+=(\"$a\") ;;\n"
            "  esac\n"
            "done\n"
            f"exec \"{real}\" -Wno-unknown-warning-option {extra_str} \"${{args[@]}}\"\n",
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
    return wrap_dir / "ocean-clang", wrap_dir / "ocean-clang++"


def validate_elf_tree(root: Path, readelf: Path) -> list[dict]:
    audited = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        with path.open("rb") as fh:
            header = fh.read(6)
        if header != b"\x7fELF\x02\x01":
            continue
        out = subprocess.check_output([str(readelf), "-h", "-d", str(path)], text=True)
        if "AArch64" not in out:
            raise RuntimeError(f"Non-AArch64 ELF produced: {path}")
        for bad in FORBIDDEN_NEEDED:
            if f"[{bad}]" in out or f"({bad})" in out:
                raise RuntimeError(f"Forbidden DT_NEEDED {bad!r} in {path}")
        if "/tmp/" in out and ("(RPATH)" in out or "(RUNPATH)" in out):
            raise RuntimeError(f"Build-time RPATH/RUNPATH leaked into {path}")
        data = path.read_bytes()
        phoff = struct.unpack_from("<Q", data, 32)[0]
        phentsize, phnum = struct.unpack_from("<HH", data, 54)
        min_align = None
        for idx in range(phnum):
            off = phoff + idx * phentsize
            if struct.unpack_from("<I", data, off)[0] == 1:  # PT_LOAD
                align = struct.unpack_from("<Q", data, off + 48)[0]
                min_align = align if min_align is None else min(min_align, align)
        if min_align is not None and min_align < 16384:
            raise RuntimeError(f"ELF PT_LOAD p_align < 16384 ({min_align}) in {path}")
        audited.append({"file": str(path.relative_to(root)), "minLoadAlign": min_align})
    if not audited:
        raise RuntimeError(f"No ELF64 aarch64 binaries found under {root}")
    return audited


def package_raw_deb(stage: Path, dest: Path, name: str, version: str, depends: str, desc: str) -> None:
    debian = stage / "DEBIAN"
    debian.mkdir(parents=True, exist_ok=True)
    (debian / "control").write_text(
        f"Package: {name}\n"
        f"Version: {version}\n"
        "Architecture: aarch64\n"
        "Maintainer: OceanStudio <packages@ocean.studio>\n"
        "Section: java\n"
        "Priority: optional\n"
        + (f"Depends: {depends}\n" if depends else "")
        + "Homepage: https://github.com/openjdk/jdk21u\n"
        + f"Description: {desc}\n",
        encoding="utf-8",
    )
    run(["dpkg-deb", "--root-owner-group", "-Zxz", "-z6", "--build", str(stage), str(dest)])


def split_and_verify(jdk_image: Path, work: Path, version: str, out_dir: Path, readelf: Path) -> None:
    audited = validate_elf_tree(jdk_image, readelf)
    jre_stage = work / "pkg-jre"
    jdk_stage = work / "pkg-jdk"
    jre_jvm = jre_stage / OCEAN_PREFIX.lstrip("/") / JVM_REL
    jdk_jvm = jdk_stage / OCEAN_PREFIX.lstrip("/") / JVM_REL
    jre_jvm.mkdir(parents=True)
    jdk_jvm.mkdir(parents=True)

    # Disjoint ownership split: JRE-headless holds runtime/libs/conf/legal + runtime launchers.
    for entry in sorted(jdk_image.iterdir()):
        if entry.name == "bin":
            (jre_jvm / "bin").mkdir(exist_ok=True)
            (jdk_jvm / "bin").mkdir(exist_ok=True)
            for tool in sorted(entry.iterdir()):
                dest_dir = jre_jvm / "bin" if tool.name in JRE_BINARIES else jdk_jvm / "bin"
                shutil.copy2(tool, dest_dir / tool.name, follow_symlinks=False)
        elif entry.name in {"include", "jmods", "demo"}:
            shutil.copytree(entry, jdk_jvm / entry.name, symlinks=True)
        elif entry.name == "man":
            (jre_jvm / "man/man1").mkdir(parents=True, exist_ok=True)
            (jdk_jvm / "man/man1").mkdir(parents=True, exist_ok=True)
            man1 = entry / "man1"
            if man1.is_dir():
                for page in sorted(man1.iterdir()):
                    stem = page.name.split(".", 1)[0]
                    dest_dir = jre_jvm / "man/man1" if stem in JRE_BINARIES else jdk_jvm / "man/man1"
                    shutil.copy2(page, dest_dir / page.name, follow_symlinks=False)
        else:
            if entry.is_dir():
                shutil.copytree(entry, jre_jvm / entry.name, symlinks=True)
            else:
                shutil.copy2(entry, jre_jvm / entry.name, follow_symlinks=False)

    profile = jre_jvm / "etc/profile.d/java.sh"
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_text(
        f'export JAVA_HOME="{OCEAN_PREFIX}/{JVM_REL}"\n'
        'export PATH="$JAVA_HOME/bin:$PATH"\n',
        encoding="utf-8",
    )
    profile.chmod(stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)

    raw_jre = work / f"openjdk-21-jre-headless_{version}_aarch64.deb"
    raw_jdk = work / f"openjdk-21_{version}_aarch64.deb"
    package_raw_deb(
        jre_stage,
        raw_jre,
        "openjdk-21-jre-headless",
        version,
        "",
        "Ocean-independent OpenJDK 21 headless runtime built from upstream jdk21u source",
    )
    package_raw_deb(
        jdk_stage,
        raw_jdk,
        "openjdk-21",
        version,
        f"openjdk-21-jre-headless (= {version})",
        "Ocean-independent OpenJDK 21 development kit built from upstream jdk21u source",
    )

    # Reuse the fail-closed verifier/packager to enforce clean postinst and zero Termux contamination.
    run(["python3", str(ROOT / "scripts/repair-openjdk21.py"), "--jre", str(raw_jre), "--jdk", str(raw_jdk), "--version", version])
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "elf-audit.json").write_text(json.dumps({"auditedElfs": audited, "version": version}, indent=2) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ndk", type=Path, required=True, help="Path to Android NDK r27 root")
    parser.add_argument("--boot-jdk", type=Path, required=True, help="Path to host OpenJDK 21 installation")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 2)
    parser.add_argument("--dry-run", action="store_true", help="Validate manifest and toolchain paths without compiling")
    args = parser.parse_args()

    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    version = manifest["packageVersion"]
    tools = args.ndk.resolve() / "toolchains/llvm/prebuilt/linux-x86_64/bin"
    clang = tools / "aarch64-linux-android28-clang"
    readelf = tools / "llvm-readelf"

    if args.dry_run:
        print(json.dumps({
            "status": "dry-run-ok",
            "version": version,
            "openjdkCommit": manifest["sources"]["openjdk"]["commit"],
            "prefix": manifest["prefix"],
            "ndkPresent": clang.is_file(),
            "bootJdkPresent": (args.boot_jdk / "bin/javac").is_file(),
        }, indent=2))
        return

    if not clang.is_file():
        raise SystemExit(f"Android NDK API 28 compiler not found: {clang}")
    if not (args.boot_jdk / "bin/javac").is_file():
        raise SystemExit(f"Host boot JDK 21 javac not found under: {args.boot_jdk}")

    with tempfile.TemporaryDirectory(prefix="ocean-openjdk21-") as td:
        work = Path(td)
        freetype_src = download_and_extract(manifest["sources"]["freetype"], work)
        cups_src = download_and_extract(manifest["sources"]["cups"], work)

        # Build static FreeType for aarch64-linux-android28 so libfontmanager needs no extra .so.
        ft_install = work / "freetype-android"
        ft_env = dict(
            os.environ,
            CC=str(clang),
            AR=str(tools / "llvm-ar"),
            RANLIB=str(tools / "llvm-ranlib"),
            CFLAGS="-O2 -fPIC -fno-rtti",
            LDFLAGS="-Wl,-z,max-page-size=16384",
        )
        run(
            [
                str(freetype_src / "configure"),
                "--host=aarch64-linux-android",
                f"--prefix={ft_install}",
                "--enable-static",
                "--disable-shared",
                "--without-zlib",
                "--with-png=no",
                "--with-harfbuzz=no",
                "--with-brotli=no",
                "--with-bzip2=no",
            ],
            cwd=freetype_src,
            env=ft_env,
        )
        run(["make", f"-j{args.jobs}"], cwd=freetype_src)
        run(["make", "install"], cwd=freetype_src)

        jdk_src = work / "jdk21u"
        jdk_info = manifest["sources"]["openjdk"]
        run(["git", "init", str(jdk_src)])
        run(["git", "-C", str(jdk_src), "remote", "add", "origin", jdk_info["url"]])
        run(["git", "-C", str(jdk_src), "fetch", "--depth=1", "origin", jdk_info["commit"]])
        run(["git", "-C", str(jdk_src), "checkout", "--detach", "FETCH_HEAD"])
        actual_commit = subprocess.check_output(["git", "-C", str(jdk_src), "rev-parse", "HEAD"], text=True).strip()
        if actual_commit != jdk_info["commit"]:
            raise RuntimeError(f"OpenJDK commit mismatch: expected {jdk_info['commit']}, got {actual_commit}")

        apply_ocean_android_patches(jdk_src)

        dummy_libs = work / "dummy_libs"
        dummy_libs.mkdir()
        for lib in ("libpthread.a", "librt.a", "libthread_db.a"):
            run([str(tools / "llvm-ar"), "rcs", str(dummy_libs / lib)])

        cc_wrap, cxx_wrap = write_wrappers(work, tools, "aarch64-linux-android")
        cflags = "-O2 -D__ANDROID__ -DANDROID -DLE_STANDALONE -fPIC -Wno-error=implicit-function-declaration -Wno-error=int-conversion"
        ldflags = f"-L{dummy_libs} -static-libstdc++ -Wl,-z,max-page-size=16384 -Wl,--undefined-version"

        hdr_only = work / "host-headers-only"
        hdr_only.mkdir()
        (hdr_only / "X11").symlink_to("/usr/include/X11")
        (hdr_only / "fontconfig").symlink_to("/usr/include/fontconfig")

        build_dir = work / "jdk-build"
        build_dir.mkdir()
        run(
            [
                "bash",
                str(jdk_src / "configure"),
                "--build=x86_64-unknown-linux-gnu",
                "--openjdk-target=aarch64-linux-android",
                f"--with-boot-jdk={args.boot_jdk}",
                f"--with-sysroot={args.ndk.resolve()}/toolchains/llvm/prebuilt/linux-x86_64/sysroot",
                "--with-toolchain-type=clang",
                f"--with-vendor-name={manifest['vendor']}",
                "--with-vendor-url=https://github.com/leonpresistforever-png/Oceanstudio-packages",
                "--enable-headless-only=yes",
                "--with-jvm-variants=server",
                "--with-jvm-features=-dtrace,-zero,-vm-structs,-epsilongc",
                "--with-zlib=bundled",
                "--with-freetype=bundled",
                f"--with-cups-include={cups_src}",
                f"--with-fontconfig-include={hdr_only}",
                f"--x-includes={hdr_only}",
                f"--x-libraries={dummy_libs}",
                "--with-native-debug-symbols=none",
                "--disable-precompiled-headers",
                "--disable-warnings-as-errors",
                f"--with-extra-cflags={cflags}",
                f"--with-extra-cxxflags={cflags}",
                f"--with-extra-ldflags={ldflags}",
                f"CC={cc_wrap}",
                f"CXX={cxx_wrap}",
                f"AR={tools / 'llvm-ar'}",
                f"NM={tools / 'llvm-nm'}",
                f"RANLIB={tools / 'llvm-ranlib'}",
                f"OBJCOPY={tools / 'llvm-objcopy'}",
                f"STRIP={tools / 'llvm-strip'}",
                "BUILD_CC=/usr/bin/clang",
                "BUILD_CXX=/usr/bin/clang++",
            ],
            cwd=build_dir,
        )
        run(["make", f"JOBS={args.jobs}", "images"], cwd=build_dir)
        jdk_image = build_dir / "images/jdk"
        if not (jdk_image / "bin/java").is_file() or not (jdk_image / "bin/javac").is_file():
            raise RuntimeError(f"Expected built JDK image missing under {jdk_image}")

        split_and_verify(jdk_image, work, version, args.output, readelf)


if __name__ == "__main__":
    main()
