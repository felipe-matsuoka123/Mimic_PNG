"""Convert local numbered PadChest ZIPs to the shared PNG TAR format."""
import argparse
import csv
import hashlib
import io
import json
import re
import tarfile
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath

import numpy as np
from PIL import Image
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


# The production run before PadChest-only rejection handling. All other
# fingerprints, input generations, counts and settings must still match.
LEGACY = '13d24948279a5e8aba30f98251523328769b7d57d3b4dc7d9888bdea0321a17c'


def rejection(item):
    name, member = item
    with Image.open(io.BytesIO(member.download_as_bytes(member.generation)), formats=['PNG']) as im:
        pixels = np.asarray(im)
        # Inspect native values, never a quantized or grayscale-converted copy.
        if pixels.ndim != 2 or pixels.dtype.kind != 'u' or im.mode not in ('L', 'I;16', 'I;16B', 'I;16L'):
            return None
        low, high = int(pixels.min()), int(pixels.max())
        if low != high:
            return None
        return (PurePosixPath(name).name, str(pixels.dtype), low, high, 'constant unsigned radiograph')


def build(batch, pool, edge):
    try:
        return process.make_shard(batch, pool, edge), []
    except ValueError as exc:
        if str(exc) != 'Expected a nonconstant unsigned radiograph':
            raise
        # Only rescan a failed shard. Any other error still aborts the run.
        checks = list(pool.map(rejection, batch))
        rejected = [r for r in checks if r is not None]
        if not rejected:
            raise
    valid = [item for item, reason in zip(batch, checks) if reason is None]
    return process.make_shard(valid, pool, edge), rejected


def resume(blob, batch):
    blob.reload()
    data = blob.download_as_bytes(if_generation_match=blob.generation)
    sha = digest(data)
    if sha != blob.metadata['sha256']:
        raise ValueError(f'Checksum mismatch for {blob.name}')
    with tarfile.open(fileobj=io.BytesIO(data), mode='r:') as tar:
        rows = json.load(tar.extractfile('manifest.json'))
        if tar.getnames() != [r['path'] for r in rows] + ['manifest.json']:
            raise ValueError('TAR contents differ from manifest')
    # A crash may have occurred after this shard and before the final CSV.
    present = {r['source'] for r in rows}
    expected = [(name, member.generation) for name, member in batch if name in present]
    if expected != [(r['source'], r['generation']) for r in rows]:
        raise ValueError('Shard does not match input snapshot')
    rejected = []
    for item in batch:
        if item[0] not in present:
            reason = rejection(item)
            if reason is None:
                raise ValueError(f'Valid image missing from shard: {item[0]}')
            rejected.append(reason)
    return sha, rejected


def put_once(blob, data, content_type):
    if blob.exists():
        if blob.download_as_bytes() != data:
            raise ValueError(f'Existing {blob.name} differs from this run')
    else:
        blob.upload_from_string(data, content_type=content_type, if_generation_match=0, checksum='crc32c')


def run(items, config, workers, bucket, out):
    if bucket is not None:
        header = bucket.blob(out + 'run.json')
        if header.exists():
            saved = json.loads(header.download_as_bytes())
            legacy = dict(config, code={**config['code'], 'padchest.py': LEGACY})
            if saved not in (config, legacy):
                raise ValueError('Input snapshot or processing changed. Choose a fresh destination.')
        else:
            header.upload_from_string(json.dumps(config), content_type='application/json', if_generation_match=0)

    report = io.StringIO(newline='')
    writer = csv.writer(report, lineterminator='\n')
    writer.writerow(['zip_filename', 'image_id', 'dtype', 'minimum', 'maximum', 'reason'])
    hashes, count = [], 0
    with ThreadPoolExecutor(workers) as pool:
        for start in range(0, len(items), process.SHARD):
            batch = items[start:start+process.SHARD]
            name = f'part-{start//process.SHARD:05d}.tar'
            blob = bucket.blob(out + name) if bucket is not None else None
            if blob is not None and blob.exists():
                sha, rejected = resume(blob, batch)
                print('Verified and reused', name, flush=True)
            else:
                data, rejected = build(batch, pool, config['edge'])
                sha = digest(data)
                if blob is not None:
                    blob.metadata = {'sha256': sha}
                    blob.upload_from_string(data, content_type='application/x-tar',
                                            if_generation_match=0, checksum='crc32c')
                print('Uploaded' if blob is not None else 'Checked', name, sha, flush=True)
            hashes.append(f'{sha}  {name}\n')
            for row in rejected:
                writer.writerow([config['source'], *row])
                print('Rejected', config['source'], *row, flush=True)
            count += len(rejected)
    if bucket is not None:
        put_once(bucket.blob(out + 'rejected_images.csv'), report.getvalue().encode(), 'text/csv')
        put_once(bucket.blob(out + 'SHA256SUMS'), ''.join(hashes).encode(), 'text/plain')
    print(f"{config['source']}: processed={len(items)-count} rejected={count} total={len(items)}", flush=True)
    return len(items)-count, count


def convert(path, bucket=None, prefix='', edge=512, workers=4, limit=None):
    if not re.fullmatch(r'[0-9]+\.zip', path.name, re.I):
        raise ValueError('Keep the numbered PadChest filename, e.g. 0.zip')
    if limit is not None and bucket is not None:
        raise ValueError('Use --limit only with --check to avoid partial uploads')
    with zipfile.ZipFile(path) as archive:
        items = index(archive, path.stem)[:limit]
        print(path.name, len(items), 'images', flush=True)
        snapshot = [(name, member.generation) for name, member in items]
        config = dict(source=path.name, count=len(items), edge=edge, shard_size=process.SHARD,
                      input_sha256=digest(json.dumps(snapshot).encode()),
                      code={p.name: digest(p.read_bytes()) for p in
                            (Path(__file__), Path(process.__file__), Path(__file__).with_name('chexpert.py'),
                             Path(__file__).with_name('requirements.txt'))})
        return run(items, config, workers, bucket, f'{prefix}{path.stem}/')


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
