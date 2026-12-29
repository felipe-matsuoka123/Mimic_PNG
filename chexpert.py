"""Process local CheXpert ZIPs without extracting their images to disk."""
import argparse
import hashlib
import io
import json
import re
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath

from google.cloud import storage

import process


class ArchiveReader(io.BufferedReader):
    """Ignore a repeated trailing ZIP64 directory footer only if identical."""
    def __init__(self, path):
        super().__init__(io.FileIO(path, 'r'))
        self.end = super().seek(0, 2)
        if self.end >= 98:
            super().seek(-98, 2)
            footer = super().read(98)
            pos = int.from_bytes(footer[64:72], 'little')
            if footer.startswith(b'PK\x06\x06') and pos + 98 < self.end:
                super().seek(pos)
                if super().read(98) == footer:
                    self.end = pos + 98
        super().seek(0)

    def seek(self, pos, whence=0):
        if whence == 2:
            return super().seek(self.end + pos)
        return super().seek(pos, whence)

    def read(self, n=-1):
        return super().read(self.end - self.tell() if n < 0 else n)


class Member:
    """Read-only input for process.make_shard. ZipFile.read verifies the CRC."""
    def __init__(self, archive, info):
        self.archive, self.info = archive, info
        self.generation = f'{info.CRC:08x}-{info.file_size}'

    def download_as_bytes(self, if_generation_match):
        return self.archive.read(self.info)


def index(archive, split):
    images, csvs = {}, {}
    for info in archive.infolist():
        path = PurePosixPath(info.filename)
        if info.is_dir() or '__MACOSX' in path.parts or path.name.startswith('._'):
            continue
        if path.is_absolute() or '..' in path.parts or '\\' in info.filename:
            raise ValueError('Unsafe archive path')
        if path.suffix.lower() == '.csv':
            name = path.name.lower()
            if name in ('train.csv', 'valid.csv', 'validation.csv'):
                if ('train' if name == 'train.csv' else 'valid') != split:
                    continue
            elif split not in [p.lower() for p in path.parts]:
                continue
            if path.name in csvs:
                raise ValueError(f'Duplicate CSV: {path.name}')
            csvs[path.name] = archive.read(info)
            continue
        if path.suffix.lower() not in ('.jpg', '.jpeg', '.png'):
            continue
        parts = path.parts
        if len(parts) < 3 or not re.fullmatch(r'patient\d+', parts[-3]) or not re.fullmatch(r'study\d+', parts[-2]):
            raise ValueError('Expected patientNN/studyNN/view image paths')
        # Shards may omit the split directory. The explicit CLI split then applies.
        dirs = [p.lower() for p in parts[:-3] if p.lower() in ('train', 'valid', 'validation', 'test')]
        if dirs and ('valid' if dirs[-1] == 'validation' else dirs[-1]) != split:
            continue
        name = '/'.join((split, *parts[-3:]))
        key = name.rsplit('.', 1)[0]
        if key in images:
            raise ValueError(f'Duplicate output path: {key}.png')
        images[key] = (name, Member(archive, info))
    if not images:
        raise ValueError(f'No {split} images found')
    return sorted(images.values()), csvs


def convert(paths, split, bucket=None, prefix='', edge=512, workers=4, annotations=None):
    if len({p.stem for p in paths}) != len(paths):
        raise ValueError('Archive names must be distinct')
    if any(p.stem in ('.', '..') or '\\' in p.stem for p in paths):
        raise ValueError('Unsafe archive name')
    seen = set()
    for path in paths:
        with ArchiveReader(path) as f, zipfile.ZipFile(f) as archive:
            items, csvs = index(archive, split)
            outputs = {name.rsplit('.', 1)[0] for name, _ in items}
            if seen.intersection(outputs):
                raise ValueError('Overlapping image paths across archives')
            seen.update(outputs)
            if annotations:
                data = annotations.read_bytes()
                if csvs.get(annotations.name, data) != data:
                    raise ValueError('Conflicting annotation files')
                csvs[annotations.name] = data
            print(path.name, split, len(items), 'images, CSVs:', sorted(csvs), flush=True)
            if bucket is None:
                with ThreadPoolExecutor(workers) as pool:
                    for i in range(0, len(items), process.SHARD):
                        payload = process.make_shard(items[i:i+process.SHARD], pool, edge)
                        print('Checked shard', i//process.SHARD, hashlib.sha256(payload).hexdigest())
                continue
            out = f'{prefix}{split}/{path.stem}/'
            snapshot = [(name, member.generation) for name, member in items]
            config = dict(source=path.name, split=split, count=len(items), edge=edge,
                          shard_size=process.SHARD,
                          input_sha256=hashlib.sha256(json.dumps(snapshot).encode()).hexdigest(),
                          code_sha256=hashlib.sha256(Path(__file__).read_bytes() +
                                                   Path(process.__file__).read_bytes()).hexdigest(),
                          deps_sha256=hashlib.sha256(Path(__file__).with_name('requirements.txt').read_bytes()).hexdigest(),
                          annotations={n: hashlib.sha256(b).hexdigest() for n, b in csvs.items()})
            process.upload_shards(bucket, out, items, edge, workers, config, csvs)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archives', type=Path, nargs='+')
    parser.add_argument('--split', required=True, choices=['train', 'valid'])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--destination', help='Private gs://bucket/prefix')
    mode.add_argument('--check', action='store_true', help='Build all selected shards in memory without GCS')
    parser.add_argument('--csv', type=Path, help='External annotation CSV for this split')
    parser.add_argument('--edge', type=int, default=512)
    parser.add_argument('--workers', type=int, default=4)
    args = parser.parse_args()
    if min(args.edge, args.workers) <= 0:
        parser.error('Use positive values for edge and workers')
    if args.csv and args.csv.name.lower() not in (['train.csv'] if args.split == 'train' else ['valid.csv', 'validation.csv']):
        parser.error('Annotation CSV must match --split')
    bucket, prefix = None, ''
    if args.destination:
        dst, prefix = process.location(args.destination)
        if not prefix:
            parser.error('Use a dedicated destination prefix')
        bucket = storage.Client().bucket(dst)
    convert(args.archives, args.split, bucket, prefix, args.edge, args.workers, args.csv)
