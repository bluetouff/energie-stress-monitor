#!/usr/bin/env python3
"""Publish only the web interface, preserving the independently produced snapshot."""
import argparse
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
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


def retain_verified_web(result, args):
    helper = '/usr/local/sbin/zen-retain-verified-package'
    if not os.access(helper, os.X_OK):
        print('Énergie active. Lanceur de rétention absent.', file=sys.stderr)
        return
    command = ['/usr/bin/curl', '--disable', '--proto', '=https', '--fail', '--silent',
               '--show-error', '--max-time', '10', '--max-filesize', str(1024 * 1024)]
    base = 'https://energie.l0g.fr/'
    manifest = {'revision': result['revision'], 'files': result['files']}
    latest = json.loads(subprocess.check_output([*command, base + 'web-release.json'], timeout=12))
    if latest != manifest:
        raise ValueError('Manifeste HTTPS différent du déploiement')
    for name, digest in manifest['files'].items():
        body = subprocess.check_output([*command, base + name], timeout=12)
        if sha256(body) != digest:
            raise ValueError('Ressource HTTPS différente du déploiement')
    old_manifest = Path(result['backup']) / 'web-release.json'
    previous = '-'
    if old_manifest.is_file():
        value = json.loads(old_manifest.read_bytes()).get('revision')
        if isinstance(value, str) and re.fullmatch(r'[0-9a-f]{40}', value):
            previous = value
    subprocess.run([helper, 'energie-web', args.revision, previous,
                    str(Path(args.archive).absolute()), args.sha256], check=True, timeout=90)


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
        lock_path = '/run/energie-web-deploy.lock'
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(lock_path, flags, 0o600), 'r+b') as lock:
            info = os.fstat(lock.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
                    or stat.S_IMODE(info.st_mode) != 0o600):
                raise ValueError('Verrou de déploiement inattendu')
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = activate(files, args.revision, "/var/www/html/energie", "/var/backups")
            try:
                retain_verified_web(result, args)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                print(f'Énergie active. Rétention reportée : {error}', file=sys.stderr)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
