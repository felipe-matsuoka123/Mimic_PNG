"""Compare two BRAX pilot TARs by spreadsheet identifiers, without extracting them."""
import argparse
import csv
import json
import tarfile
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

from brax.png import rows


def index(tar):
    records = json.load(tar.extractfile('manifest.json'))
    result = {r['source']: r for r in records}
    if len(result) != len(records):
        raise ValueError('Duplicate manifest source')
    return result


def image(tar, record, prefix, stats):
    with Image.open(tar.extractfile(record['path'])) as im:
        im.load()
        if im.mode != 'L' or list(im.size) != record['output_wh']:
            raise ValueError('Unexpected image mode or dimensions')
        pixels = np.asarray(im)
        stats[prefix+'_source_wh'] = 'x'.join(map(str, record['source_wh']))
        stats[prefix+'_output_wh'] = 'x'.join(map(str, im.size))
        for key, value in zip(('min', 'p01', 'median', 'p99', 'max', 'mean', 'sd'),
                              [*np.percentile(pixels, [0, 1, 50, 99, 100]),
                               pixels.mean(), pixels.std()]):
            stats[prefix+'_'+key] = round(float(value), 3)
        return im.copy()


def compare(png, dicom, sheet, dest):
    dest.mkdir(parents=True, exist_ok=True)
    stats = []
    with tarfile.open(png) as pt, tarfile.open(dicom) as dt:
        pi, di = index(pt), index(dt)
        mapping = {}
        seen = set()
        for row in rows(sheet.read_bytes()):
            p, d = row['PngPath'], row['DicomPath'].removeprefix('./').lstrip('/')
            if p in mapping or d in seen:
                raise ValueError('Ambiguous CSV mapping')
            mapping[p] = d
            seen.add(d)
        pairs = [(p, mapping[p]) for p in sorted(pi) if mapping[p] in di]
        print(f'Matched {len(pairs)}, PNG only {len(pi)-len(pairs)}, DICOM only {len(di)-len(pairs)}')
        if not pairs:
            raise ValueError('No matched images')
        for i, (p, d) in enumerate(pairs):
            if i % 8 == 0:
                canvas = Image.new('L', (1280, 1380))
                draw = ImageDraw.Draw(canvas)
            record = dict(pair=i+1, png_source=p, dicom_source=d)
            for j, (tar, entry, label) in enumerate([(pt, pi[p], 'PNG'), (dt, di[d], 'DICOM')]):
                im = image(tar, entry, label, record)
                im.thumbnail((316, 316))
                x, y = (i%2)*640+j*320, (i%8//2)*345
                canvas.paste(im, (x+160-im.width//2, y+160-im.height//2))
                draw.text((x+8, y+321), f'{i+1:02}  {label}  '+record[label+'_output_wh'], fill=255)
            stats.append(record)
            if i%8 == 7 or i == len(pairs)-1:
                canvas.save(dest/f'pairs-{i//8+1:02}.png')
    with (dest/'comparison.csv').open('w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=list(stats[0]))
        writer.writeheader()
        writer.writerows(stats)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ('png', 'dicom', 'sheet', 'dest'):
        parser.add_argument(arg, type=Path)
    compare(**vars(parser.parse_args()))
