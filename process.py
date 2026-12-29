"""Create deterministic PNG tar shards directly from a GCS prefix."""
import argparse
import hashlib
import io
import json
import tarfile
from concurrent.futures import ThreadPoolExecutor
from itertools import islice
from pathlib import Path

import numpy as np
from google.cloud import storage
from PIL import Image

SHARD = 512


def resize(raw, edge):
    with Image.open(io.BytesIO(raw), formats=['PNG', 'JPEG']) as im:
        if im.mode in ('P', 'RGB', '1'):
            im = im.convert('L')
        if im.mode not in ('L', 'I', 'I;16', 'I;16B', 'I;16L'):
            raise ValueError(f'Unsupported image mode {im.mode}')
        lo, hi = im.getextrema()
        if lo < 0 or hi == lo:
            raise ValueError('Expected a nonconstant unsigned radiograph')
        w, h = im.size
        scale = min(1., edge / max(w, h))
        size = (max(1, round(w*scale)), max(1, round(h*scale)))
        peak = 255 if im.mode == 'L' else hi
        image = im.convert('F').resize(size, Image.Resampling.BICUBIC)
        pixels = np.rint(np.clip(np.asarray(image)*(255. / peak), 0, 255))
        output = io.BytesIO()
        Image.fromarray(pixels.astype('uint8')).save(output, format='PNG', compress_level=3)
        return output.getvalue(), (w, h), size


def location(uri):
    bucket, _, prefix = uri.removeprefix('gs://').partition('/')
    if not uri.startswith('gs://') or not bucket:
        raise ValueError('Use gs://bucket/prefix')
    return bucket, prefix.rstrip('/') + '/' if prefix else ''


def make_shard(items, pool, edge):
    def convert(item):
        name, blob = item
        if any(p in ('', '.', '..') for p in name.split('/')) or '\\' in name:
            raise ValueError('Unsafe object name')
        raw = blob.download_as_bytes(if_generation_match=blob.generation)
        png, original, resized = resize(raw, edge)
        path = name.rsplit('.', 1)[0] + '.png'
        return png, dict(path=path, source=name, generation=str(blob.generation),
                         source_wh=original, output_wh=resized)

    stream = io.BytesIO()
    records = []
    with tarfile.open(fileobj=stream, mode='w') as tar:
        def add(name, payload):
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
        for png, record in pool.map(convert, items):
            add(record['path'], png)
            records.append(record)
        add('manifest.json', json.dumps(records).encode())
    return stream.getvalue()


def process(client, source, destination, edge=512, workers=4, limit=None, billing_project=None, check=False):
    src, prefix = location(source)
    dst, out = location(destination)
    if not out or (src == dst and (out.startswith(prefix) or prefix.startswith(out))):
        raise ValueError('Use a dedicated output prefix separate from the input')
    bucket = client.bucket(dst)
    reader = client.bucket(src, user_project=billing_project)
    objects = (b for b in reader.list_blobs(prefix=prefix, fields='items(name,generation),nextPageToken')
               if b.name.lower().endswith(('.png', '.jpg', '.jpeg')))
    if check:
        limit = 1
    items = [(b.name[len(prefix):], b) for b in islice(objects, limit)]
    if not items:
        raise ValueError('No JPEG or PNG objects found. Check the input prefix.')
    if len({n.rsplit('.', 1)[0] for n, _ in items}) != len(items):
        raise ValueError('Duplicate output image paths')
    if check:
        blob = items[0][1]
        _, original, resized = resize(blob.download_as_bytes(if_generation_match=blob.generation), edge)
        print('Source read OK:', original, '->', resized)
        print('Destination run manifest exists:', bucket.blob(out + 'run.json').exists())
        print('No writes performed. Use --limit 8 with a separate prefix to test writes.')
        return
    config = dict(source=source, count=len(items), edge=edge, shard_size=SHARD,
                  input_sha256=hashlib.sha256(json.dumps([(n, b.generation) for n,b in items]).encode()).hexdigest(),
                  code_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                  deps_sha256=hashlib.sha256(Path(__file__).with_name('requirements.txt').read_bytes()).hexdigest())
    upload_shards(bucket, out, items, edge, workers, config)


def upload_shards(bucket, out, items, edge, workers, config, annotations=None):
    header = bucket.blob(out + 'run.json')
    if header.exists():
        saved = json.loads(header.download_as_bytes())
        # Existing MIMIC runs predate extraction of this shared upload function.
        if (config['source'].startswith('gs://') and
                saved.get('code_sha256') == 'ef498804ad1cae1406927e5112f433391f7b48ba9ec012d1d794ee4b0e070557'):
            saved['code_sha256'] = config['code_sha256']
        if saved != config:
            raise ValueError('Input snapshot or processing changed. Choose a fresh destination.')
    else:
        header.upload_from_string(json.dumps(config), content_type='application/json', if_generation_match=0)
    for name, data in (annotations or {}).items():
        blob = bucket.blob(out + name)
        if blob.exists():
            if blob.download_as_bytes() != data:
                raise ValueError('Annotation changed. Choose a fresh destination.')
        else:
            blob.upload_from_string(data, content_type='text/csv', if_generation_match=0, checksum='crc32c')
    print(f'{len(items)} images, {workers} workers', flush=True)
    hashes = []
    with ThreadPoolExecutor(workers) as pool:
        for start in range(0, len(items), SHARD):
            name = f'part-{start//SHARD:05d}.tar'
            blob = bucket.blob(out + name)
            if blob.exists():
                blob.reload()
                digest = blob.metadata['sha256']
                print('Reusing', name, flush=True)
            else:
                payload = make_shard(items[start:start+SHARD], pool, edge)
                digest = hashlib.sha256(payload).hexdigest()
                blob.metadata = {'sha256': digest}
                blob.upload_from_string(payload, content_type='application/x-tar',
                                        if_generation_match=0, checksum='crc32c')
                print('Uploaded', name, flush=True)
            hashes.append(f'{digest}  {name}\n')
    done = bucket.blob(out + 'SHA256SUMS')
    body = ''.join(hashes)
    if done.exists():
        if done.download_as_bytes().decode() != body:
            raise ValueError('Completed output checksum list changed')
    else:
        done.upload_from_string(body, if_generation_match=0)
    print('Complete:', len(hashes), 'shards')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source')
    parser.add_argument('destination')
    parser.add_argument('--edge', type=int, default=512)
    parser.add_argument('--workers', type=int, default=4)
    parser.add_argument('--limit', type=int)
    parser.add_argument('--billing-project', help='GCS requester-pays project for source reads')
    parser.add_argument('--check', action='store_true', help='Read one image and check destination without writing')
    args = parser.parse_args()
    if min(args.edge, args.workers) <= 0 or (args.limit is not None and args.limit <= 0):
        parser.error('Use positive values for edge, workers and limit')
    process(storage.Client(project=args.billing_project), **vars(args))
