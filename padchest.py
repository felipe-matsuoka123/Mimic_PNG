"""Convert local numbered PadChest ZIPs to the shared PNG TAR format."""
import argparse
import hashlib
import json
import re
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath

from google.cloud import storage

import process
from chexpert import Member


def index(archive, number):
    images = {}
    for info in archive.infolist():
        path = PurePosixPath(info.filename)
        if info.is_dir() or path.suffix.lower() != '.png' or '__MACOSX' in path.parts or path.name.startswith('._'):
            continue
        if path.is_absolute() or '..' in path.parts or '\\' in info.filename:
            raise ValueError('Unsafe archive path')
        # PadChest annotations use ImageDir (ZIP number) and ImageID (basename).
        name = f'{number}/{path.name}'
        if name in images:
            raise ValueError(f'Duplicate PadChest image: {name}')
        images[name] = Member(archive, info)
    if not images:
        raise ValueError('No PadChest PNGs found')
    return sorted(images.items())


def digest(data):
    return hashlib.sha256(data).hexdigest()


def convert(path, bucket=None, prefix='', edge=512, workers=4, limit=None):
    if not re.fullmatch(r'[0-9]+\.zip', path.name, re.I):
        raise ValueError('Keep the numbered PadChest filename, e.g. 0.zip')
    if limit is not None and bucket is not None:
        raise ValueError('Use --limit only with --check to avoid partial uploads')
    with zipfile.ZipFile(path) as archive:
        items = index(archive, path.stem)[:limit]
        print(path.name, len(items), 'images', flush=True)
        if bucket is None:
            with ThreadPoolExecutor(workers) as pool:
                for i in range(0, len(items), process.SHARD):
                    data = process.make_shard(items[i:i+process.SHARD], pool, edge)
                    print('Checked shard', i//process.SHARD, digest(data), flush=True)
            return
        snapshot = [(name, member.generation) for name, member in items]
        config = dict(source=path.name, count=len(items), edge=edge, shard_size=process.SHARD,
                      input_sha256=digest(json.dumps(snapshot).encode()),
                      code={p.name: digest(p.read_bytes()) for p in
                            (Path(__file__), Path(process.__file__), Path(__file__).with_name('chexpert.py'),
                             Path(__file__).with_name('requirements.txt'))})
        process.upload_shards(bucket, f'{prefix}{path.stem}/', items, edge, workers, config)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archives', type=Path, nargs='+')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--destination', help='Private gs://bucket/prefix')
    mode.add_argument('--check', action='store_true', help='Process in memory without GCS')
    parser.add_argument('--limit', type=int, help='Images per archive for --check only')
    parser.add_argument('--edge', type=int, default=512)
    parser.add_argument('--workers', type=int, default=4)
    args = parser.parse_args()
    if min(args.edge, args.workers) < 1 or (args.limit is not None and (args.limit < 1 or not args.check)):
        parser.error('Use positive settings and --limit only with --check')
    bucket, prefix = None, ''
    if args.destination:
        dst, prefix = process.location(args.destination)
        if not prefix:
            parser.error('Use a dedicated private destination prefix')
        bucket = storage.Client().bucket(dst)
    for path in args.archives:
        convert(path, bucket, prefix, args.edge, args.workers, args.limit)
