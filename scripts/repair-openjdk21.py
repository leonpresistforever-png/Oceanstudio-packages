#!/usr/bin/env python3
"""Validate and package an Ocean-independent OpenJDK 21 split without binary hex-patching.

Fixes over earlier revisions:
1. Removes destructive NUL-padding prefix replacement that corrupted lib/modules
   (java.vendor Modified UTF-8 constant pool entry) and OpenJDK .so libraries,
   causing java/javac SIGSEGV on Android.
2. Removes bogus /data/data/studio.ocean.app/{bin,etc,lib,tmp,home,fonts,zoneinfo}
   relocation symlink hacks from postinst.
3. Ensures etc/profile.d, bin, and share/man/man1 exist (mkdir -p) before
   update-alternatives creates symlinks (fixes java.sh.dpkg-tmp ENOENT).
4. Fails closed if ANY com.termux path, Termux symlink, fake relocation path,
   or NUL-corrupted lib/modules entry is present. Requires clean Ocean-independent
   upstream OpenJDK 21 builds passed via --jre and --jdk.
"""
from pathlib import Path
import argparse
import hashlib
import os
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "staging/openjdk-21-repair"
OUT_POOL = OUT / "pool/main"
REPAIR_VERSION = "21.0.12-1+ocean5"
OCEAN_PREFIX = "/data/data/studio.ocean.app/files/usr"

FORBIDDEN_BYTES = (
    b"/data/data/com.termux",
    b"com.termux",
    b"TERMUX_PREFIX",
    b"packages-cf.termux",
    b"/data/data/studio.ocean.app/bin/",
    b"/data/data/studio.ocean.app/etc/",
    b"/data/data/studio.ocean.app/lib/",
    b"/data/data/studio.ocean.app/tmp",
    b"/data/data/studio.ocean.app/home",
    b"/data/data/studio.ocean.app/fonts/",
    b"/data/data/studio.ocean.app/zoneinfo",
    b"java.vendor\x08\x00<\x01\x00\x06\x00\x00\x00\x00\x00\x00",
)

POSTINST_SCRIPT = f"""#!/data/data/studio.ocean.app/files/usr/bin/sh
set -e
PREFIX="{OCEAN_PREFIX}"
if [ "$1" = 'configure' ] || [ "$1" = 'abort-upgrade' ] || [ "$1" = 'abort-deconfigure' ] || [ "$1" = 'abort-remove' ]; then
  mkdir -p "$PREFIX/bin" "$PREFIX/share/man/man1" "$PREFIX/etc/profile.d"
  if [ -x "$PREFIX/bin/update-alternatives" ]; then
    slaves=""
    for tool in jar jarsigner javac javadoc javap jcmd jconsole jdb jdeprscan jdeps jfr jhsdb jimage jinfo jlink jmap jmod jpackage jps jrunscript jshell jstack jstat jstatd jwebserver keytool rmiregistry serialver; do
      target="$PREFIX/lib/jvm/java-21-openjdk/bin/$tool"
      link="$PREFIX/bin/$tool"
      if [ -e "$target" ]; then
        slaves="$slaves --slave $link $tool $target"
      fi
    done
    for man in jar jarsigner java javac javadoc javap jcmd jconsole jdb jdeprscan jdeps jfr jhsdb jinfo jlink jmap jmod jpackage jps jrunscript jshell jstack jstat jstatd jwebserver keytool rmiregistry serialver; do
      target="$PREFIX/lib/jvm/java-21-openjdk/man/man1/$man.1.gz"
      link="$PREFIX/share/man/man1/$man.1.gz"
      if [ -e "$target" ]; then
        slaves="$slaves --slave $link $man.1.gz $target"
      fi
    done
    profile="$PREFIX/lib/jvm/java-21-openjdk/etc/profile.d/java.sh"
    if [ -e "$profile" ]; then
      slaves="$slaves --slave $PREFIX/etc/profile.d/java.sh java-profile $profile"
    fi
    if [ -e "$PREFIX/lib/jvm/java-21-openjdk/bin/java" ]; then
      "$PREFIX/bin/update-alternatives" --install "$PREFIX/bin/java" "java" "$PREFIX/lib/jvm/java-21-openjdk/bin/java" 60 $slaves || true
    fi
  fi
fi
exit 0
"""

PRERM_SCRIPT = f"""#!/data/data/studio.ocean.app/files/usr/bin/sh
PREFIX="{OCEAN_PREFIX}"
if [ "$1" = 'remove' ] || [ "$1" != 'upgrade' ]; then
  if [ -x "$PREFIX/bin/update-alternatives" ]; then
    if [ ! -e "$PREFIX/lib/jvm/java-21-openjdk/bin/java" ]; then
      "$PREFIX/bin/update-alternatives" --remove "java" "$PREFIX/lib/jvm/java-21-openjdk/bin/java" || true
    fi
  fi
fi
exit 0
"""


def run(*a, **kw):
    return subprocess.run(a, check=True, text=True, **kw)


def files(root: Path):
    return {
        str(p.relative_to(root)): p
        for p in root.rglob("*")
        if (p.is_file() or p.is_symlink()) and "DEBIAN" not in p.relative_to(root).parts
    }


def same(a: Path, b: Path) -> bool:
    if a.is_symlink() or b.is_symlink():
        return a.is_symlink() and b.is_symlink() and os.readlink(a) == os.readlink(b)
    return hashlib.sha256(a.read_bytes()).digest() == hashlib.sha256(b.read_bytes()).digest()


def verify_clean_tree(root: Path, label: str) -> None:
    """Fail closed if Termux paths, Termux symlinks, relocation hacks, or corrupt modules exist."""
    violations = []
    for p in root.rglob("*"):
        rel = str(p.relative_to(root))
        if rel.startswith("DEBIAN/"):
            continue
        if p.is_symlink():
            target = os.readlink(p)
            if "termux" in target.lower() or "termux" in p.name.lower():
                violations.append(f"symlink {rel} -> {target}")
            continue
        if not p.is_file():
            continue
        if "termux" in rel.lower():
            violations.append(f"path {rel}")
        data = p.read_bytes()
        for needle in FORBIDDEN_BYTES:
            if needle in data:
                violations.append(f"{rel} contains {needle!r}")
                break
    if violations:
        raise SystemExit(
            f"Refusing non-independent OpenJDK candidate ({label}):\n  "
            + "\n  ".join(violations[:25])
            + "\nRebuild OpenJDK 21 from official upstream source with Ocean prefix; do not hex-patch Termux binaries."
        )


def fix_maintainer_scripts(pkg_dir: Path) -> None:
    deb_dir = pkg_dir / "DEBIAN"
    deb_dir.mkdir(parents=True, exist_ok=True)
    preinst = deb_dir / "preinst"
    if preinst.exists():
        preinst.unlink()
    for name, script in [("postinst", POSTINST_SCRIPT), ("prerm", PRERM_SCRIPT)]:
        target = deb_dir / name
        target.write_text(script)
        target.chmod(0o755)


def update_control_version(ctl_path: Path, new_version: str, new_deps=None, replaces=None, breaks=None) -> None:
    lines = ctl_path.read_text().splitlines()
    v_done = False
    for i, l in enumerate(lines):
        if l.startswith("Version:"):
            lines[i] = f"Version: {new_version}"
            v_done = True
        elif l.startswith("Depends:") and new_deps:
            lines[i] = f"Depends: {new_deps}"
        elif l.startswith("Replaces:") and replaces:
            lines[i] = f"Replaces: {replaces}"
            replaces = None
        elif l.startswith("Breaks:") and breaks:
            lines[i] = f"Breaks: {breaks}"
            breaks = None
    if not v_done:
        lines.insert(2, f"Version: {new_version}")
    if replaces:
        lines.append(f"Replaces: {replaces}")
    if breaks:
        lines.append(f"Breaks: {breaks}")
    ctl_path.write_text("\n".join(lines) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jre", type=Path, required=True, help="Clean Ocean-independent openjdk-21-jre-headless .deb")
    parser.add_argument("--jdk", type=Path, required=True, help="Clean Ocean-independent openjdk-21 .deb")
    parser.add_argument("--version", default=REPAIR_VERSION)
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="ocean-openjdk-verify-") as td:
        t = Path(td)
        jr, jd = t / "jre", t / "jdk"
        run("dpkg-deb", "-R", str(args.jre), str(jr))
        run("dpkg-deb", "-R", str(args.jdk), str(jd))

        # Fail closed BEFORE modifying anything: never hex-patch Termux binaries or lib/modules.
        verify_clean_tree(jr, "jre")
        verify_clean_tree(jd, "jdk")

        jf, df = files(jr), files(jd)
        overlap = sorted(set(jf) & set(df))
        differing = [p for p in overlap if not same(jf[p], df[p])]
        if differing:
            raise SystemExit("Refusing destructive split: overlapping paths differ: " + repr(differing[:20]))

        for p in overlap:
            df[p].unlink()

        for d in sorted((p for p in jd.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
            if d.name != "DEBIAN":
                try:
                    d.rmdir()
                except OSError:
                    pass

        fix_maintainer_scripts(jr)
        fix_maintainer_scripts(jd)

        update_control_version(
            jr / "DEBIAN/control",
            args.version,
            replaces=f"openjdk-21 (<< {args.version})",
            breaks=f"openjdk-21 (<< {args.version})",
        )
        jdk_lines = (jd / "DEBIAN/control").read_text().splitlines()
        orig_deps = []
        for l in jdk_lines:
            if l.startswith("Depends:"):
                orig_deps = [
                    x.strip()
                    for x in l[8:].split(",")
                    if x.strip() and not x.strip().startswith("openjdk-21-jre-headless")
                ]
                break
        dep_str = ", ".join([f"openjdk-21-jre-headless (= {args.version})"] + orig_deps)
        update_control_version(jd / "DEBIAN/control", args.version, dep_str)

        for stage in (jr, jd):
            for p in stage.rglob("*"):
                if p.is_dir():
                    p.chmod(0o755)
                os.utime(p, (0, 0), follow_symlinks=False)
            os.utime(stage, (0, 0))

        shutil.rmtree(OUT, ignore_errors=True)
        OUT_POOL.mkdir(parents=True, exist_ok=True)
        cand_jre = OUT_POOL / f"openjdk-21-jre-headless_{args.version}_aarch64.deb"
        cand_jdk = OUT_POOL / f"openjdk-21_{args.version}_aarch64.deb"
        run("dpkg-deb", "-Zxz", "-z6", "--root-owner-group", "--build", str(jr), str(cand_jre))
        run("dpkg-deb", "-Zxz", "-z6", "--root-owner-group", "--build", str(jd), str(cand_jdk))

        chk_jre, chk_jdk = t / "chk_jre", t / "chk_jdk"
        run("dpkg-deb", "-x", str(cand_jre), str(chk_jre))
        run("dpkg-deb", "-x", str(cand_jdk), str(chk_jdk))
        residual = sorted(set(files(chk_jre)) & set(files(chk_jdk)))
        if residual:
            raise SystemExit("Residual ownership overlap: " + repr(residual[:20]))

        report = OUT / "repair-report.txt"
        report.write_text(
            f"status=VERIFIED_INDEPENDENT_CANDIDATE\nversion={args.version}\n"
            f"overlap_removed={len(overlap)}\ndiffering_overlap=0\nresidual_overlap=0\n"
            f"binary_hex_patch=false\ntermux_paths=0\ntermux_symlinks=0\n"
            f"relocation_symlink_hack=false\npostinst_mkdir_profile_d=true\n"
            f"jre_sha256={hashlib.sha256(cand_jre.read_bytes()).hexdigest()}\n"
            f"jdk_sha256={hashlib.sha256(cand_jdk.read_bytes()).hexdigest()}\n"
        )
        print(report.read_text())


if __name__ == "__main__":
    main()
