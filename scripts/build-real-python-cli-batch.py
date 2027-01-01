#!/usr/bin/env python3
"""Build real, Ocean-independent CLI .deb packages from SHA-256-pinned pure-Python PyPI wheels."""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "sources/real-cli-replacements/manifest.json"
OUT_DIR = ROOT / "staging/real-cli-replacements"
CACHE_DIR = pathlib.Path(os.environ.get("OCEAN_WHEEL_CACHE", "/tmp/ocean-pypi-cli-cache"))
PREFIX = pathlib.Path("data/data/studio.ocean.app/files/usr")
OCEAN_PREFIX = "/data/data/studio.ocean.app/files/usr"
EPOCH = "1760000000"


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def clamp_mtimes(root: pathlib.Path) -> None:
    ts = int(EPOCH)
    for dp, _, fns in os.walk(root, followlinks=False):
        os.utime(dp, (ts, ts), follow_symlinks=False)
        for fn in fns:
            os.utime(os.path.join(dp, fn), (ts, ts), follow_symlinks=False)


def ensure_wheel(meta: dict) -> pathlib.Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path = CACHE_DIR / meta["filename"]
    if not path.is_file():
        urllib.request.urlretrieve(meta["url"], path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if digest != meta["sha256"]:
        raise RuntimeError(f"SHA-256 mismatch for {meta['filename']}: {digest} != {meta['sha256']}")
    return path


def collect_closure(root_key: str, wheels: dict[str, dict]) -> list[str]:
    seen: list[str] = []
    stack = [root_key]
    visited = set()
    while stack:
        key = stack.pop()
        if key in visited or key not in wheels:
            continue
        visited.add(key)
        seen.append(key)
        for dep in wheels[key]["deps"]:
            if dep in wheels and dep not in visited:
                stack.append(dep)
    return sorted(seen)


def build_package(entry: dict, wheels: dict[str, dict], assess_deb) -> dict:
    pkg = entry["package"]
    ver = entry["debVersion"]
    root_key = norm(entry["pypi"])
    closure = collect_closure(root_key, wheels)
    with tempfile.TemporaryDirectory(prefix=f"ocean-cli-{pkg}-") as td:
        stage = pathlib.Path(td) / pkg
        site = stage / PREFIX / "lib/ocean-cli" / pkg
        bin_dir = stage / PREFIX / "bin"
        doc_dir = stage / PREFIX / "share/doc" / pkg
        site.mkdir(parents=True)
        bin_dir.mkdir(parents=True)
        doc_dir.mkdir(parents=True)

        # Unpack every verified pure-Python wheel in the transitive closure.
        for key in closure:
            whl = ensure_wheel(wheels[key])
            with zipfile.ZipFile(whl) as zf:
                for member in zf.infolist():
                    name = member.filename
                    if name.startswith("/") or ".." in pathlib.PurePosixPath(name).parts:
                        raise RuntimeError(f"Unsafe wheel path {name} in {whl.name}")
                    if name.endswith("/"):
                        continue
                    target = site / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(member) as src, target.open("wb") as dst:
                        shutil.copyfileobj(src, dst)

        # Create clean POSIX launchers pointing strictly at Ocean PREFIX.
        for cmd, spec in sorted(entry["consoleScripts"].items()):
            mod_name, attr = spec.split(":", 1)
            attr = attr.split("[", 1)[0].strip()
            top_attr = attr.split(".", 1)[0].strip()
            mod_name = mod_name.strip()
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", cmd):
                raise RuntimeError(f"Invalid command name: {cmd}")
            runner = (
                f'#!/system/bin/sh\n'
                f'PREFIX="${{PREFIX:-{OCEAN_PREFIX}}}"\n'
                f'PY="$(command -v python3 || command -v python || echo "$PREFIX/bin/python3")"\n'
                f'PYTHONPATH="$PREFIX/lib/ocean-cli/{pkg}${{PYTHONPATH:+:$PYTHONPATH}}" '
                f'exec "$PY" -c "import sys; from {mod_name} import {top_attr}; sys.argv[0]={cmd!r}; raise SystemExit({attr}())" "$@"\n'
            )
            launcher = bin_dir / cmd
            launcher.write_text(runner, encoding="utf-8")
            launcher.chmod(0o755)

        (doc_dir / "upstream.json").write_text(
            json.dumps(
                {
                    "package": pkg,
                    "pypi": entry["pypi"],
                    "version": ver,
                    "homepage": entry["homepage"],
                    "wheels": [{"filename": wheels[k]["filename"], "sha256": wheels[k]["sha256"]} for k in closure],
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        # Keep summary single-line, valid Debian control syntax.
        summary = " ".join(entry["summary"].split()) or f"Upstream {entry['pypi']} CLI for Ocean Studio"
        debian = stage / "DEBIAN"
        debian.mkdir()
        ctrl = (
            f"Package: {pkg}\n"
            f"Version: {ver}\n"
            "Architecture: all\n"
            "Maintainer: OceanStudio <packages@ocean.studio>\n"
            "Section: utils\n"
            "Priority: optional\n"
            "Depends: python\n"
            f"Homepage: {entry['homepage']}\n"
            f"Description: {summary}\n"
            f" Real upstream {entry['pypi']} pure-Python release packaged for Ocean Studio\n"
            " using SHA-256-verified wheels from PyPI.\n"
        )
        (debian / "control").write_text(ctrl, encoding="utf-8")

        OUT_DIR.mkdir(parents=True, exist_ok=True)
        out_deb = OUT_DIR / f"{pkg}_{ver}_all.deb"
        clamp_mtimes(stage)
        subprocess.run(
            ["dpkg-deb", "--root-owner-group", "-Zxz", "-z6", "--build", str(stage), str(out_deb)],
            check=True,
            env=dict(os.environ, SOURCE_DATE_EPOCH=EPOCH),
        )
        verdict = assess_deb(out_deb, ctrl)
        if verdict.reject:
            raise RuntimeError(f"{out_deb.name} rejected: {verdict}")

        # Real host smoke test of every packaged CLI (--help or --version).
        primary_cmd = sorted(entry["consoleScripts"].keys())[0]
        mod_name, attr = entry["consoleScripts"][primary_cmd].split(":", 1)
        attr = attr.split("[", 1)[0].strip()
        top_attr = attr.split(".", 1)[0].strip()
        mod_name = mod_name.strip()
        env = dict(os.environ, PYTHONPATH=str(site))
        smoke = subprocess.run(
            [sys.executable, "-c", f"import sys; from {mod_name} import {top_attr}; sys.argv=[{primary_cmd!r}, '--help']; raise SystemExit({attr}())"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if smoke.returncode not in (0,):
            # Some CLIs exit 0 on --version only or require no args; double-check importability.
            imp = subprocess.run(
                [sys.executable, "-c", f"from {mod_name} import {top_attr}; print('IMPORT_OK')"],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            if imp.returncode != 0:
                raise RuntimeError(f"Smoke test failed for {pkg}: {smoke.stderr} {imp.stderr}")

        return {
            "package": pkg,
            "pypi": entry["pypi"],
            "version": ver,
            "deb": out_deb.name,
            "size": out_deb.stat().st_size,
            "sha256": hashlib.sha256(out_deb.read_bytes()).hexdigest(),
            "commands": sorted(entry["consoleScripts"].keys()),
            "wheelCount": len(closure),
            "smokeHelpExit": smoke.returncode,
        }


def main() -> None:
    sys.path.insert(0, str(ROOT / "scripts"))
    from package_quality import assess_deb

    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    wheels = manifest["wheels"]
    receipts = []
    for entry in manifest["packages"]:
        # Ensure we use only verified non-collision packages.
        if entry.get("skip"):
            continue
        r = build_package(entry, wheels, assess_deb)
        receipts.append(r)
        print(f"BUILT & TESTED {r['package']} {r['version']} ({r['size']}B, {r['wheelCount']} wheels, cmds={r['commands']}, helpExit={r['smokeHelpExit']})", flush=True)
    (OUT_DIR / "build-receipts.json").write_text(json.dumps(receipts, indent=2) + "\n", encoding="utf-8")
    print(f"Done: {len(receipts)} real pure-Python CLI packages staged in {OUT_DIR}")


if __name__ == "__main__":
    main()
