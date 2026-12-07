#!/usr/bin/env python3
"""Stage the pinned Linux x86_64 runtime from upstream or a local cache."""

import argparse
import hashlib
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


LOCK = Path(__file__).resolve().with_name('vendor-lock.json')
DOWNLOAD_HOSTS = {'github.com', 'files.pythonhosted.org'}
RELEASE_HOST = 'release-assets.githubusercontent.com'


class LockedRedirect(HTTPRedirectHandler):
    def __init__(self, url, release_asset):
        self.url = url
        self.release_asset = release_asset

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Only the pinned GitHub release asset may receive a signed download URL.
        parts = urlsplit(newurl)
        destination = parts._replace(query='', fragment='').geturl()
        if req.full_url != self.url or destination != self.release_asset or parts.fragment:
            raise ValueError('unexpected redirect from the locked download URL')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def validate_asset(asset):
    name = asset['name']
    url = urlsplit(asset['url'])
    if (not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.+\-]*', name)
            or url.scheme != 'https' or url.netloc not in DOWNLOAD_HOSTS
            or unquote(url.path.rsplit('/', 1)[-1]) != name or url.query or url.fragment
            or type(asset['bytes']) is not int or asset['bytes'] <= 0
            or not re.fullmatch(r'[0-9a-f]{64}', asset['sha256'])):
        raise ValueError(f'invalid runtime lock entry for {name!r}')
    if 'release_asset' in asset:
        release = urlsplit(asset['release_asset'])
        if (url.netloc != 'github.com' or release.scheme != 'https' or release.netloc != RELEASE_HOST
                or not release.path.startswith('/github-production-release-asset/')
                or release.query or release.fragment):
            raise ValueError(f'invalid release asset URL for {name}')
    if 'project' in asset:
        project = asset['project']
        version = asset['version']
        if (not re.fullmatch(r'[a-z0-9_]+', project) or not re.fullmatch(r'[0-9.]+', version)
                or not name.startswith(f'{project}-{version}-') or not name.endswith('.whl')):
            raise ValueError(f'invalid wheel requirement for {name}')


def open_asset(asset, cache):
    if cache is not None:
        path = cache / asset['name']
        if not path.is_file():
            raise ValueError(f'missing cached runtime asset {path}')
        return path.open('rb')
    url = asset['url']
    request = Request(url, headers={'Cache-Control': 'no-cache'})
    return build_opener(LockedRedirect(url, asset.get('release_asset'))).open(request, timeout=60)


def copy_asset(asset, cache, target):
    name = asset['name']
    print(f'Verifying runtime asset {name}', flush=True)
    digest = hashlib.sha256()
    size = 0
    with open_asset(asset, cache) as source, (target / name).open('xb') as output:
        for block in iter(lambda: source.read(1024 * 1024), b''):
            size += len(block)
            if size > asset['bytes']:
                raise ValueError(f'size exceeds runtime lock for {name}')
            digest.update(block)
            output.write(block)
    if size != asset['bytes'] or digest.hexdigest() != asset['sha256']:
        raise ValueError(f'size or SHA-256 differs from runtime lock for {name}')


def stage_vendor(out, cache):
    lock_bytes = LOCK.read_bytes()
    assets = json.loads(lock_bytes)
    for asset in assets:
        validate_asset(asset)
    if out.is_symlink() or (out.exists() and (not out.is_dir() or any(out.iterdir()))):
        raise ValueError(f'vendor output must be absent or an empty directory: {out}')

    out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='.pr152-vendor-', dir=out.parent) as staging:
        target = Path(staging) / 'vendor'
        target.mkdir()
        for asset in assets:
            copy_asset(asset, cache, target)
        requirements = ''.join(
            f"{asset['project']}=={asset['version']} --hash=sha256:{asset['sha256']}\n"
            for asset in assets if 'project' in asset
        )
        (target / 'requirements-hashed.txt').write_text(requirements, encoding='ascii')
        (target / LOCK.name).write_bytes(lock_bytes)
        target.rename(out)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True, help='vendor directory to populate')
    parser.add_argument('--cache', type=Path, help='directory containing all runtime assets for an offline build')
    args = parser.parse_args()
    try:
        stage_vendor(args.out, args.cache)
    except (OSError, ValueError) as error:
        parser.exit(1, f'{parser.prog}: {error}\n')


if __name__ == '__main__':
    main()
