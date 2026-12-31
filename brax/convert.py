"""Stream PhysioNet BRAX v1.1.0 from GCS into private PNG shards."""
import argparse
import csv
import hashlib
import io
import json
import posixpath
import tarfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pydicom
from google.cloud import storage
from PIL import Image
from pydicom.pixels import apply_modality_lut, apply_voi_lut

import process


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encode(obj):
    return json.dumps(obj, sort_keys=True, allow_nan=False).encode()


def convert(raw, edge):
    ds = pydicom.dcmread(io.BytesIO(raw))
    mono = ds.PhotometricInterpretation
    if (mono not in ('MONOCHROME1', 'MONOCHROME2') or ds.SamplesPerPixel != 1
            or int(ds.get('NumberOfFrames', 1)) != 1):
        raise ValueError('Expected single-frame monochrome DICOM')
    if ('RescaleSlope' in ds) != ('RescaleIntercept' in ds):
        raise ValueError('Incomplete rescale')
    pixels = ds.pixel_array
    pad = None
    if 'PixelPaddingValue' in ds:
        start = ds.PixelPaddingValue
        a, b = sorted((start, ds.get('PixelPaddingRangeLimit', start)))
        pad = (pixels >= a) & (pixels <= b)
    values = apply_modality_lut(pixels, ds)
    mode = 'range'
    if ds.get('VOILUTSequence'):
        mode = 'lut'
    elif ds.get('WindowCenter') is not None and ds.get('WindowWidth') is not None:
        mode = 'window'
    if mode != 'range':
        values = apply_voi_lut(values, ds, index=0, prefer_lut=True)
    values = values.astype(np.float32, copy=False)
    valid = values if pad is None else values[~pad]
    if not valid.size or not np.isfinite(valid).all() or valid.max() <= valid.min():
        raise ValueError('Empty, nonfinite or constant image after display transform')
    low, high = float(valid.min()), float(valid.max())
    del valid
    if mono == 'MONOCHROME1':
        np.subtract(high, values, out=values)
    else:
        values -= low
    if pad is not None:
        values[pad] = 0
    values *= 255 / (high - low)
    h, w = values.shape
    scale = min(1, edge / max(w, h))
    size = tuple(max(1, round(n * scale)) for n in (w, h))
    resized = Image.fromarray(values).resize(size, Image.Resampling.BICUBIC)
    result = np.rint(np.clip(np.asarray(resized), 0, 255)).astype('uint8')
    if result.min() == result.max():
        raise ValueError('Constant output')
    buf = io.BytesIO()
    Image.fromarray(result).save(buf, 'PNG', compress_level=3)
    keys = ('PatientID StudyInstanceUID SeriesInstanceUID SOPInstanceUID AccessionNumber '
            'ViewPosition Modality PhotometricInterpretation BitsStored BitsAllocated '
            'PixelRepresentation PixelSpacing ImagerPixelSpacing RescaleIntercept RescaleSlope '
            'PixelPaddingValue PixelPaddingRangeLimit WindowCenter WindowWidth VOILUTFunction '
            'PresentationLUTShape BurnedInAnnotation').split()
    tags = {k: str(ds.get(k)) for k in keys if ds.get(k) is not None}
    return buf.getvalue(), dict(tags=tags, syntax=str(ds.file_meta.TransferSyntaxUID),
                                source_wh=[w, h], output_wh=list(size), voi=mode,
                                display_range=[low, high], inverted=mono == 'MONOCHROME1')


def read(blob):
    return blob.download_as_bytes(if_generation_match=blob.generation)


def put(bucket, key, data, mime):
    blob = bucket.blob(key)
    if blob.exists():
        if blob.download_as_bytes() != data:
            raise ValueError(f'Changed {key}, use a fresh destination')
    else:
        blob.upload_from_string(data, content_type=mime, if_generation_match=0, checksum='crc32c')


def indexed_items(items, sheet):
    """Select exactly the DICOM paths in the official image-level CSV."""
    available = dict(items)
    if len(available) != len(items):
        raise ValueError('Duplicate source DICOM paths')
    reader = csv.DictReader(io.StringIO(sheet.decode('utf-8-sig')))
    if 'DicomPath' not in (reader.fieldnames or []):
        raise ValueError('Missing DicomPath in BRAX spreadsheet')
    expected = set()
    for row in reader:
        path = (row['DicomPath'] or '').strip().replace('\\', '/')
        if not path or '..' in path.split('/'):
            raise ValueError('Invalid CSV DicomPath')
        path = posixpath.normpath(path).lstrip('/')
        if not path.lower().endswith(('.dcm', '.dicom')):
            raise ValueError('Expected a DICOM path in CSV')
        if path in expected:
            raise ValueError('Duplicate CSV DicomPath')
        expected.add(path)
    if not expected:
        raise ValueError('No image rows in BRAX spreadsheet')
    missing = expected - available.keys()
    extra = available.keys() - expected
    print(f'{len(available)} DICOMs found; {len(expected)} CSV images; '
          f'{len(expected) - len(missing)} matched; {len(missing)} missing; '
          f'{len(extra)} unindexed (excluded)', flush=True)
    if missing:
        raise ValueError(f'{len(missing)} indexed DICOMs missing from source')
    selected = [(name, available[name]) for name in sorted(expected)]
    if len({name.rsplit('.', 1)[0] for name, _ in selected}) != len(selected):
        raise ValueError('Duplicate output PNG paths')
    return selected


def run(client, source, destination, billing_project=None, edge=512, workers=2,
        limit=None, check=False):
    src, prefix = process.location(source)
    dst, out = process.location(destination)
    if not out or src == dst:
        raise ValueError('Use a private output prefix in a separate bucket')
    if min(edge, workers, limit if limit is not None else 1) < 1:
        raise ValueError('Use positive settings')
    reader = client.bucket(src, user_project=billing_project)
    items, sheets = [], []
    for blob in reader.list_blobs(prefix=prefix, fields='items(name,generation),nextPageToken'):
        name = blob.name[len(prefix):]
        if name.lower().endswith(('.dcm', '.dicom')):
            if any(p in ('', '.', '..') for p in name.split('/')) or '\\' in name:
                raise ValueError('Unsafe source path')
            items.append((name, blob))
        elif name.split('/')[-1].lower() in ('master_spreadsheet.csv',
                                             'master_spreadsheet_update.csv'):
            sheets.append(blob)
    if len(sheets) != 1 or not items:
        raise ValueError('Expected one BRAX spreadsheet and DICOMs')
    sheet = read(sheets[0])
    source_count = len(items)
    items = indexed_items(items, sheet)
    indexed_count = len(items)
    if not limit and not check and indexed_count != 40967:
        raise ValueError('Unexpected BRAX v1.1.0 indexed count, check source')

    def load(item):
        name, blob = item
        try:
            png, meta = convert(read(blob), edge)
        except Exception as exc:
            raise ValueError(f'Failed converting {name}') from exc
        return png, dict(meta, source=name, generation=str(blob.generation),
                         path=name.rsplit('.', 1)[0] + '.png')

    if check:
        for i in np.linspace(0, len(items)-1, min(limit or 1, len(items)), dtype=int):
            _, meta = load(items[i])
            print(meta['source_wh'], meta['output_wh'], meta['voi'], meta['inverted'])
        return
    items = items[:limit]
    bucket = client.bucket(dst)
    root = Path(__file__).resolve().parent.parent
    config = dict(source=source, count=len(items), edge=edge, shard_size=process.SHARD,
                  source_dicom_count=source_count, indexed_count=indexed_count,
                  excluded_unindexed_count=source_count-indexed_count,
                  input_sha256=sha(encode([(n, b.generation) for n, b in items])),
                  spreadsheet_sha256=sha(sheet), spreadsheet_source=sheets[0].name,
                  code={p: sha((root/p).read_bytes()) for p in
                        ['brax/convert.py', 'brax/requirements.txt', 'requirements.txt', 'process.py']})
    from brax.compat import resume_dicom
    resume_dicom(bucket, out, config)
    write_shards(bucket, out, config, sheet, items, load, workers)


def write_shards(bucket, out, config, sheet, items, load, workers,
                 csv_name='master_spreadsheet.csv'):
    """Write immutable shards and return the number and size of new TARs."""
    written = total = 0
    put(bucket, out+'run.json', encode(config), 'application/json')
    put(bucket, out+csv_name, sheet, 'text/csv')
    hashes = [sha(sheet)+'  '+csv_name+'\n']
    with ThreadPoolExecutor(workers) as pool:
        for start in range(0, len(items), process.SHARD):
            name = f'part-{start//process.SHARD:05d}.tar'
            blob = bucket.blob(out+name)
            if blob.exists():
                blob.reload()
                if blob.metadata.get('run') != sha(encode(config)):
                    raise ValueError('Unrelated shard in output')
                digest = blob.metadata['sha256']
            else:
                stream = io.BytesIO()
                records = []
                with tarfile.open(fileobj=stream, mode='w') as tar:
                    def add(path, data):
                        info = tarfile.TarInfo(path)
                        info.size = len(data)
                        tar.addfile(info, io.BytesIO(data))
                    for png, record in pool.map(load, items[start:start+process.SHARD]):
                        add(record['path'], png)
                        records.append(record)
                    add('manifest.json', encode(records))
                payload = stream.getvalue()
                written += len(records)
                total += len(payload)
                digest = sha(payload)
                blob.metadata = dict(sha256=digest, run=sha(encode(config)))
                blob.upload_from_string(payload, content_type='application/x-tar',
                                        if_generation_match=0, checksum='crc32c')
            hashes.append(f'{digest}  {name}\n')
            print(name, digest, flush=True)
    put(bucket, out+'SHA256SUMS', ''.join(hashes).encode(), 'text/plain')
    return written, total


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source')
    parser.add_argument('destination')
    parser.add_argument('--billing-project')
    parser.add_argument('--workers', type=int, default=2)
    parser.add_argument('--edge', type=int, default=512)
    parser.add_argument('--limit', type=int)
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    run(storage.Client(project=args.billing_project), **vars(args))
