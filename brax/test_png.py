import csv
import io
import struct
import json
import tarfile
import unittest
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image

import test_process
import process
from brax import compat, convert, png


def raw(im, fmt='PNG'):
    stream = io.BytesIO()
    im.save(stream, fmt)
    return stream.getvalue()


class TestPNG(unittest.TestCase):
    def test_native(self):
        a = np.arange(80, 140, dtype='uint8').reshape(10, 6)
        data, row = png.convert(raw(Image.fromarray(a)))
        self.assertEqual(row, dict(source_wh=(6, 10), output_wh=(6, 10)))
        np.testing.assert_array_equal(np.asarray(Image.open(io.BytesIO(data))), a)

    def test_constant(self):
        data, _ = png.convert(raw(Image.new("L", (1024, 768), 89)))
        self.assertEqual(Image.open(io.BytesIO(data)).getextrema(), (89, 89))

    def test_resize(self):
        for w, h, size in [(1024, 800, (512, 400)), (1024, 1082, (485, 512))]:
            im = Image.new('L', (w, h), 50)
            im.paste(120, (0, 0, w//2, h))
            data, row = png.convert(raw(im))
            self.assertEqual(row['output_wh'], size)
            self.assertEqual(data, process.resize(raw(im), 512)[0])
            out = Image.open(io.BytesIO(data))
            self.assertEqual((out.format, out.mode), ('PNG', 'L'))
            self.assertEqual((out.getpixel((0, 0)), out.getpixel((size[0]-1, 0))), (120, 50))

    def test_invalid(self):
        for mode, fmt in [('RGB','PNG'), ('1','PNG'), ('I;16','PNG'), ('L','JPEG'), ('P','PNG')]:
            with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, 'grayscale'):
                png.convert(raw(Image.new(mode, (8, 8)), fmt))

    def test_match(self):
        a, b = ('images/a.png', 1), ('images/b.png', 2)
        sheet = b'PngPath\nimages/b.png\nimages/a.png\n'
        self.assertEqual(png.indexed_items([b, a, ('images/c.png', 3)], sheet), [a, b])
        for items, csv in [([a], sheet), ([a,b,a], sheet), ([a,b], sheet+b'images/a.png\n'),
                           ([a,b], b'PngPath\nimages/../a.png\n'), ([a], b'DicomPath\na.png')]:
            with self.assertRaises(ValueError):
                png.indexed_items(items, csv)

    def test_unsafe_header_before_pillow(self):
        data = bytearray(raw(Image.new('L', (8, 8))))
        with patch.object(Image, 'open') as decoder:
            for w, h in [(1024, 237894), (0, 5), (1024, 10), (3000, 3000), (4097, 1025)]:
                struct.pack_into('>II', data, 16, w, h)
                with self.assertRaisesRegex(ValueError, 'Unsafe PNG dimensions'):
                    png.convert(data)
            with self.assertRaisesRegex(ValueError, 'IHDR'):
                png.convert(data[:25])
            decoder.assert_not_called()

    @patch.object(png, 'COUNT', 2)
    @patch.object(png, 'EXPECTED_EXCLUSIONS', 1)
    def test_geometry(self):
        items = [('images/a.png', 1), ('images/b.png', 2)]
        base = b'PngPath,DicomPath,Rows,Columns\nimages/a.png,a.dcm,100,300\nimages/b.png,b.dcm,'
        kept, manifest = png.geometry(items, base+b'301,100')
        self.assertEqual(kept, items[:1])
        row, = csv.DictReader(io.StringIO(manifest.decode()))
        self.assertEqual(row['PngPath'], 'images/b.png')
        self.assertEqual(row['aspect_ratio'], '3.01')
        for dims in (b'100,300', b'0,1', b'1,', b'x,100'):
            with self.assertRaises(ValueError):
                png.geometry(items, base+dims)

    @patch.object(png, 'COUNT', 2)
    @patch.object(png, 'EXPECTED_EXCLUSIONS', 1)
    def test_run(self):
        fake = test_process.TestProcess()
        fake.setUp()
        image, extra = fake.files
        image.name = 'images/a.png'
        extra.name = 'images/unindexed.png'
        bad = Mock(generation=23)
        bad.name = 'images/0.png'
        fake.files.append(bad)
        sheet = fake.src.get_blob.return_value
        sheet.name, sheet.generation = png.CSV, 31
        sheet.download_as_bytes.return_value = (
            b'\xef\xbb\xbfPngPath,DicomPath,Rows,Columns\r\nimages/a.png,a.dcm,900,800\r\n'
            b'images/0.png,b.dcm,2559,12\r\n')
        image.download_as_bytes.return_value = test_process.sample('PNG')
        def run(dest='brax-png-pilot', **kw):
            png.run(fake.client, 'gs://src', 'gs://dst/'+dest, 'project', limit=1, **kw)
        run(check=True)
        for dest in ['brax-512', 'brax-png-512']:
            with self.assertRaises(ValueError):
                run(dest)
        self.assertFalse(fake.blobs)
        run()
        run()
        fake.client.bucket.assert_any_call('src', user_project='project')
        extra.download_as_bytes.assert_not_called()
        bad.download_as_bytes.assert_not_called()
        cfg = json.loads(fake.blobs['brax-png-pilot/run.json'].download_as_bytes())
        for field in ['geometric_exclusion_count', 'eligible_count', 'excluded_unindexed_count']:
            self.assertEqual(cfg[field], 1)
        data = fake.blobs['brax-png-pilot/excluded_images.csv'].download_as_bytes()
        self.assertEqual(cfg['exclusion_sha256'], convert.sha(data))
        image.download_as_bytes.assert_called_with(if_generation_match=42)
        self.assertEqual(fake.blobs['brax-png-pilot/'+png.CSV].download_as_bytes(),
                         sheet.download_as_bytes.return_value)
        blob = fake.blobs['brax-png-pilot/part-00000.tar']
        blob.upload_from_string.assert_called_once()
        with tarfile.open(fileobj=io.BytesIO(blob.download_as_bytes())) as tar:
            rec, = json.load(tar.extractfile('manifest.json'))
            self.assertEqual(set(rec), {'source','path','generation','source_wh','output_wh'})
            self.assertEqual(rec['path'], 'images/a.png')
        image.generation += 1
        with self.assertRaises(ValueError):
            run()

    def test_dicom_resume_fingerprint(self):
        bucket = Mock()
        bucket.blob.return_value.download_as_bytes.return_value = convert.encode(
            {'code': {'brax/convert.py': compat.BEFORE}})
        with open(convert.__file__, 'rb') as src:
            code = {'brax/convert.py': convert.sha(src.read())}
        compat.resume_dicom(bucket, 'pilot/', {'code': code})
        self.assertEqual(code['brax/convert.py'], compat.BEFORE)
