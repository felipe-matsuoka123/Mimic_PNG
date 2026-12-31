"""Convert official BRAX PNGs without applying DICOM display transforms."""
import argparse
import csv
import io
import struct
import time
from collections import Counter
from pathlib import Path

import numpy as np
from google.cloud import storage
from PIL import Image

import process
from brax.convert import encode, put, read, sha, write_shards

CSV = 'master_spreadsheet_update.csv'
COUNT = 40967
EXPECTED_EXCLUSIONS = 13
MAX_RATIO = 3
MAX_SIDE = 4096
MAX_PIXELS = 4194304
EXCLUDED = 'excluded_images.csv'


def rows(sheet):
    reader = csv.DictReader(io.StringIO(sheet.decode('utf-8-sig'), newline=''))
    if (reader.fieldnames or []).count('PngPath') != 1:
        raise ValueError('Expected exactly one PngPath column')
    for row in reader:
        path = row['PngPath'] or ''
        # Release paths are exact bucket-relative keys, never basename matches.
        if (not path.startswith('images/') or not path.endswith('.png')
                or any(p in ('', '.', '..') for p in path.split('/'))
                or '\\' in path or '\x00' in path):
            raise ValueError(f'Invalid PngPath on line {reader.line_num}')
        yield row


def indexed_items(items, sheet):
    expected = Counter(row['PngPath'] for row in rows(sheet))
    available = dict(items)
    missing = expected.keys() - available.keys()
    extra = available.keys() - expected.keys()
    duplicates = sum(expected.values()) - len(expected)
    repeated = len(items) - len(available)
    print(f'indexed={len(expected)} matched={len(expected)-len(missing)} '
          f'missing={len(missing)} duplicate_csv={duplicates} duplicate_objects={repeated} '
          f'unindexed={len(extra)} (excluded)', flush=True)
    if not expected or missing or duplicates or repeated:
        raise ValueError('Empty, missing or duplicate PNG index. Check CSV and object listing.')
    return [(name, available[name]) for name in sorted(expected)]


def geometry(items, sheet):
    """Audit the entire matched release before sampling or reading image bytes."""
    excluded = {}
    for row in rows(sheet):
        try:
            h, w = int(row['Rows']), int(row['Columns'])
            if min(h, w) <= 0 or not row['DicomPath']:
                raise ValueError
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"Invalid dimensions or DicomPath for {row['PngPath']}") from exc
        if max(h, w) > MAX_RATIO * min(h, w):
            excluded[row['PngPath']] = (row['DicomPath'], h, w, max(h, w)/min(h, w))
    eligible = [(n, b) for n, b in items if n not in excluded]
    print(f'geometric_exclusions={len(excluded)} eligible={len(eligible)}', flush=True)
    if len(items) != COUNT or len(excluded) != EXPECTED_EXCLUSIONS:
        raise ValueError('Unexpected BRAX v1.1.0 indexed or geometry exclusion count')
    buf = io.StringIO(newline='')
    writer = csv.writer(buf, lineterminator='\n')
    writer.writerow(['PngPath', 'DicomPath', 'Rows', 'Columns', 'aspect_ratio', 'exclusion_reason'])
    for path in sorted(excluded):
        writer.writerow([path, *excluded[path], f'original_aspect_ratio_gt_{MAX_RATIO}'])
    return eligible, buf.getvalue().encode()


def convert(raw):
    if len(raw) < 33 or raw[:16] != b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR':
        raise ValueError('Expected grayscale PNG with a complete IHDR')
    w, h = struct.unpack_from('>II', raw, 16)
    if (not min(w, h) or max(w, h) > MAX_SIDE or w*h > MAX_PIXELS
            or max(w, h) > 4*min(w, h)):
        raise ValueError(f'Unsafe PNG dimensions {w}x{h}')
    with Image.open(io.BytesIO(raw)) as im:
        frames = getattr(im, 'n_frames', 1)
        if (im.format != 'PNG' or im.mode != 'L' or raw[24:26] != bytes([8, 0])
                or frames != 1 or 'transparency' in im.info):
            raise ValueError(f'Expected single opaque grayscale 8-bit PNG, got '
                             f'{im.format} mode={im.mode} frames={frames} '
                             f'IHDR={raw[24:26].hex()} transparency={"transparency" in im.info}')
        # Match process.resize's float bicubic path, keeping the native L scale.
        scale = min(1, 512/max(im.size))
        size = tuple(max(1, round(n*scale)) for n in im.size)
        meta = dict(source_wh=im.size, output_wh=size)
        lo, hi = im.getextrema()
        if lo == hi:
            meta['constant'] = True
        result = im
        if size != im.size:
            resized = im.convert('F').resize(size, Image.Resampling.BICUBIC)
            pixels = np.rint(np.clip(np.asarray(resized), 0, 255))
            result = Image.fromarray(pixels.astype('uint8'))
        buf = io.BytesIO()
        result.save(buf, 'PNG', compress_level=3)
        return buf.getvalue(), meta


def run(client, source, destination, billing_project, workers=2, limit=None, check=False):
    started = time.monotonic()
    src, prefix = process.location(source)
    dst, out = process.location(destination)
    if not billing_project or workers < 1 or (limit is not None and limit < 1):
        raise ValueError('Provide billing project and positive workers/limit')
    if src == dst or not out or not out.rstrip('/').split('/')[-1].startswith('brax-png-'):
        raise ValueError('Use a dedicated brax-png- prefix in a separate bucket')
    if limit and not check and out in ('brax-png-512/', 'brax-png-512-qc1/'):
        raise ValueError('Use a separate pilot destination with --limit')
    reader = client.bucket(src, user_project=billing_project)
    csv_blob = reader.get_blob(prefix+CSV)
    if csv_blob is None:
        raise ValueError(f'Missing {CSV}')
    sheet = read(csv_blob)
    objects = [(b.name[len(prefix):], b) for b in reader.list_blobs(
        prefix=prefix+'images/', fields='items(name,generation),nextPageToken')
        if b.name.lower().endswith('.png')]
    items = indexed_items(objects, sheet)
    indexed_count = len(items)
    items, excluded = geometry(items, sheet)
    count = len(items)

    def load(item):
        name, blob = item
        try:
            png, meta = convert(read(blob))
        except Exception as exc:
            raise ValueError(f'Failed {name}: {exc}') from exc
        if meta.get('constant'):
            print(f'Constant PNG: {name}', flush=True)
        return png, dict(meta, source=name, generation=str(blob.generation), path=name)

    if check:
        n = min(limit or 1, count)
        for i in range(n):
            _, meta = load(items[i*(count-1)//max(n-1, 1)])
            print(meta['source_wh'], '->', meta['output_wh'])
        return
    items = items[:limit]
    root = Path(__file__).resolve().parent.parent
    config = dict(source=source, adapter='brax-png', count=len(items), edge=512,
                  shard_size=process.SHARD, source_png_count=len(objects), indexed_count=indexed_count,
                  qc_policy=dict(source='Rows,Columns', exclude_ratio_gt=MAX_RATIO,
                                 max_png_side=MAX_SIDE, max_png_pixels=MAX_PIXELS,
                                 max_png_ratio=4),
                  geometric_exclusion_count=indexed_count-count, eligible_count=count,
                  exclusion_manifest=EXCLUDED, exclusion_sha256=sha(excluded),
                  excluded_unindexed_count=len(objects)-indexed_count,
                  input_sha256=sha(encode([(n, b.generation) for n, b in items])),
                  spreadsheet_sha256=sha(sheet), spreadsheet_source=csv_blob.name,
                  spreadsheet_generation=str(csv_blob.generation),
                  code={p: sha((root/p).read_bytes()) for p in
                        ['brax/png.py', 'brax/convert.py', 'brax/requirements.txt',
                         'requirements.txt', 'process.py']})
    indexed = time.monotonic()
    bucket = client.bucket(dst)
    # Validate ownership before adding any sidecar to a previously used prefix.
    put(bucket, out+'run.json', encode(config), 'application/json')
    put(bucket, out+EXCLUDED, excluded, 'text/csv')
    written, size = write_shards(bucket, out, config, sheet, items, load, workers, CSV)
    elapsed = time.monotonic() - indexed
    print(f'New images={written} TAR bytes={size} indexing={indexed-started:.2f}s '
          f'write phase={elapsed:.2f}s')
    if written:
        print(f'{written/elapsed:.2f} images/s, rough full run '
              f'{(indexed-started+count*elapsed/written)/60:.1f} min including indexing')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source')
    parser.add_argument('destination')
    parser.add_argument('--billing-project', required=True)
    parser.add_argument('--workers', type=int, default=2)
    parser.add_argument('--limit', type=int)
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    run(storage.Client(project=args.billing_project), **vars(args))
