#!/usr/bin/env python3
"""Publish only the web interface, preserving the independently produced snapshot."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tarfile
import tempfile


WEB_ASSETS = ("app.css", "app.js", "favicon.svg", "favicon.ico", "favicon-32x32.png", "apple-touch-icon.png")
WEB_FILES = ("web/index.html", *("web/" + name for name in WEB_ASSETS))
ENTRYPOINT = "deploy/activate-web-release.py"


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def read_release(archive, expected_hash, revision):
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("Invalid Git revision")
    if not re.fullmatch(r"[0-9a-f]{64}", expected_hash):
        raise ValueError("Invalid archive digest")
    archive = Path(archive)
    if archive.stat().st_size > 2 * 1024 * 1024:
        raise ValueError("Archive too large")
    content = archive.read_bytes()
    if sha256(content) != expected_hash:
        raise ValueError("Archive digest mismatch")
    prefix = "energie-web-" + revision + "/"
    allowed_files = {prefix + name for name in (*WEB_FILES, ENTRYPOINT)}
    allowed_dirs = {prefix.rstrip("/"), prefix + "web", prefix + "deploy"}
    files = {}
    seen = set()
    with tarfile.open(fileobj=io.BytesIO(content), mode="r:gz") as bundle:
        for member in bundle:
            if member.name in seen:
                raise ValueError("Duplicate archive member")
            seen.add(member.name)
            if member.isdir() and member.name.rstrip("/") in allowed_dirs:
                continue
            if member.name not in allowed_files or not member.isfile():
                raise ValueError("Unexpected archive member: " + member.name)
            if not 0 <= member.size <= 1024 * 1024:
                raise ValueError("Archive member too large")
            files[member.name[len(prefix):]] = bundle.extractfile(member).read()
    if set(files) != {*WEB_FILES, ENTRYPOINT}:
        raise ValueError("Incomplete web release")
    return files


def prepare_files(files, revision):
    html = files["web/index.html"].decode("utf-8")
    assets = {}
    for name in WEB_ASSETS:
        reference = ('src="' if name == "app.js" else 'href="') + name + '"'
        stem, extension = name.rsplit(".", 1)
        versioned = stem + "." + revision + "." + extension
        if html.count(reference) != 1:
            raise ValueError("Unexpected HTML asset reference: " + name)
        html = html.replace(reference, reference.replace(name, versioned))
        assets[versioned] = files["web/" + name]
    assets["index.html"] = html.encode("utf-8")
    manifest = {"revision": revision, "files": {name: sha256(data) for name, data in assets.items()}}
    assets["web-release.json"] = (json.dumps(manifest, sort_keys=True) + "\n").encode("utf-8")
    return assets, manifest


def atomic_write(path, data, attributes):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".energie-web-", delete=False) as handle:
        staging = Path(handle.name)
        try:
            os.fchmod(handle.fileno(), stat.S_IMODE(attributes.st_mode))
            if os.geteuid() == 0:
                os.fchown(handle.fileno(), attributes.st_uid, attributes.st_gid)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(staging, path)
        finally:
            staging.unlink(missing_ok=True)


def activate(files, revision, target, backup_parent):
    target = Path(target)
    if target.is_symlink() or not target.is_dir():
        raise ValueError("Web root must be an existing real directory")
    assets, manifest = prepare_files(files, revision)
    for name in assets:
        path = target / name
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise ValueError("Unsafe target: " + name)
        if name not in ("index.html", "web-release.json") and path.exists():
            if path.read_bytes() != assets[name]:
                raise ValueError("Immutable asset conflict: " + name)
    attributes = (target / "index.html").stat()
    previous = {name: (target / name).read_bytes() if (target / name).exists() else None
                for name in ("index.html", "web-release.json")}
    backup = Path(tempfile.mkdtemp(prefix="energie-web-" + revision[:12] + "-", dir=backup_parent))
    for name, data in previous.items():
        if data is not None:
            shutil.copy2(target / name, backup / name)
    try:
        # Immutable CSS/JS first. The HTML switches only after every asset is ready.
        for name in assets:
            if name != "index.html":
                atomic_write(target / name, assets[name], attributes)
        atomic_write(target / "index.html", assets["index.html"], attributes)
        for name, data in assets.items():
            if (target / name).read_bytes() != data:
                raise RuntimeError("Postflight mismatch: " + name)
    except Exception:
        for name, data in previous.items():
            if data is None:
                (target / name).unlink(missing_ok=True)
            else:
                atomic_write(target / name, data, attributes)
        raise
    return {**manifest, "backup": str(backup)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive")
    parser.add_argument("sha256")
    parser.add_argument("revision")
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args()
    files = read_release(args.archive, args.sha256, args.revision)
    if files[ENTRYPOINT] != Path(__file__).read_bytes():
        raise ValueError("Activation entrypoint differs from verified archive")
    if args.verify_only:
        result = prepare_files(files, args.revision)[1]
    else:
        if os.geteuid() != 0:
            raise PermissionError("Run activation with sudo")
        result = activate(files, args.revision, "/var/www/html/energie", "/var/backups")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
