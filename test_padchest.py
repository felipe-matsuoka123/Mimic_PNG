import csv
import hashlib
import io
import json
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image

import padchest
import process
import test_process


class PadChestTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        buf = io.BytesIO()
        Image.fromarray(np.arange(600*300, dtype=np.uint16).reshape(600, 300)).save(buf, 'PNG')
        self.png = buf.getvalue()

    def make_zip(self, number):
        path = self.root / f'{number}.zip'
        with zipfile.ZipFile(path, 'w') as archive:
            archive.writestr('image.png', self.png)
            archive.writestr('wrapper/other.png', self.png)
            archive.writestr('._other.png', b'ignored')
            archive.writestr('README.txt', b'ignored')
        return path

    def test_archives(self):
        fake = test_process.TestProcess()
        fake.setUp()
        for n in (0, 54):
            path = self.make_zip(n)
            padchest.convert(path, fake.dst, 'pad/')
            base = f'pad/{n}/'
            raw = fake.blobs[base+'part-00000.tar'].download_as_bytes()
            sums = fake.blobs[base+'SHA256SUMS'].download_as_bytes()
            self.assertEqual(hashlib.sha256(raw).hexdigest(), sums.decode().split()[0])
            with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
                rows = json.load(tar.extractfile('manifest.json'))
                self.assertEqual([r['path'] for r in rows], [f'{n}/image.png', f'{n}/other.png'])
                self.assertEqual(rows[0]['output_wh'], [256, 512])
                self.assertEqual(tar.extractfile(rows[0]['path']).read(), process.resize(self.png, 512)[0])
            with patch('process.make_shard', side_effect=AssertionError):
                padchest.convert(path, fake.dst, 'pad/')
            with self.assertRaisesRegex(ValueError, 'snapshot'):
                padchest.convert(path, fake.dst, 'pad/', edge=384)

    def test_check_and_duplicates(self):
        path = self.make_zip(1)
        with patch('process.upload_shards', side_effect=AssertionError):
            padchest.convert(path, limit=1)
        with zipfile.ZipFile(path, 'a') as archive:
            archive.writestr('nested/image.png', self.png)
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            padchest.convert(path)

    def test_reject_only_native_constants(self):
        path = self.root / '0.zip'
        with zipfile.ZipFile(path, 'w') as archive:
            for name, value in [('black', 0), ('flat', 4200), ('subtle', 65534)]:
                a = np.full((32, 32), value, dtype=np.uint16)
                if name == 'subtle':
                    a[0, 0] += 1  # Quantizes to a constant but the source is valid.
                buf = io.BytesIO()
                Image.fromarray(a).save(buf, 'PNG')
                archive.writestr(name+'.png', buf.getvalue())
        with self.assertRaisesRegex(ValueError, 'nonconstant'):
            with zipfile.ZipFile(path) as archive:
                process.resize(archive.read('black.png'), 512)
        fake = test_process.TestProcess()
        fake.setUp()
        self.assertEqual(padchest.convert(path, fake.dst, 'pad/'), (1, 2))
        report = fake.blobs['pad/0/rejected_images.csv'].download_as_bytes()
        rows = list(csv.reader(io.StringIO(report.decode())))
        self.assertEqual(rows[1:], [
            ['0.zip', 'black.png', 'uint16', '0', '0', 'constant unsigned radiograph'],
            ['0.zip', 'flat.png', 'uint16', '4200', '4200', 'constant unsigned radiograph']])
        data = fake.blobs['pad/0/part-00000.tar'].download_as_bytes()
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            self.assertEqual(tar.getnames(), ['0/subtle.png', 'manifest.json'])
        self.assertEqual(padchest.convert(path, workers=1), (1, 2))

    @patch('process.SHARD', 2)
    def test_legacy_partial_run_and_interrupted_report(self):
        fake = test_process.TestProcess()
        fake.setUp()
        path = self.make_zip(0)
        with zipfile.ZipFile(path, 'a') as archive:
            buf = io.BytesIO()
            Image.new('L', (64, 64)).save(buf, 'PNG')
            for name in ['p.png', 'q.png']:
                archive.writestr(name, buf.getvalue())
            archive.writestr('z.png', self.png)

        def run():
            return padchest.convert(path, fake.dst, 'pad/', workers=1)

        # Original run created the header and first TAR before failing.
        with patch('padchest.build', side_effect=lambda batch, pool, edge:
                   (process.make_shard(batch, pool, edge), [])):
            with self.assertRaisesRegex(ValueError, 'nonconstant'):
                run()
        def obj(name):
            return fake.dst.blob('pad/0/'+name)
        header = obj('run.json')
        saved = json.loads(header.download_as_bytes())
        saved['code']['padchest.py'] = padchest.LEGACY
        header.download_as_bytes.return_value = json.dumps(saved).encode()
        report = obj('rejected_images.csv')
        upload = report.upload_from_string.side_effect
        report.upload_from_string.side_effect = ConnectionError
        with self.assertRaises(ConnectionError):
            run()
        self.assertFalse(obj('SHA256SUMS').exists())
        report.upload_from_string.side_effect = upload
        with patch('process.make_shard', side_effect=AssertionError):
            self.assertEqual(run(), (3, 2))
            self.assertEqual(run(), (3, 2))
        self.assertEqual(header.upload_from_string.call_count, 1)
        self.assertEqual(len(report.download_as_bytes().splitlines()), 3)
        for i, expected in enumerate([['0/image.png', '0/other.png'], [], ['0/z.png']]):
            blob = obj(f'part-{i:05d}.tar')
            blob.upload_from_string.assert_called_once()
            with tarfile.open(fileobj=io.BytesIO(blob.download_as_bytes())) as tar:
                self.assertEqual(tar.getnames(), expected + ['manifest.json'])
        saved['code']['process.py'] = 'different'
        header.download_as_bytes.return_value = json.dumps(saved).encode()
        with self.assertRaisesRegex(ValueError, 'snapshot'):
            run()
        obj('part-00000.tar').download_as_bytes.return_value = b'bad'
        with self.assertRaisesRegex(ValueError, 'Checksum'):
            padchest.resume(obj('part-00000.tar'), [])

    def test_other_errors_propagate(self):
        path = self.make_zip(1)
        with zipfile.ZipFile(path, 'a') as archive:
            archive.writestr('bad.png', b'invalid file')
        with self.assertRaises(OSError):
            padchest.convert(path)
        with patch('process.resize', side_effect=ValueError('unexpected')):
            with self.assertRaisesRegex(ValueError, 'unexpected'):
                padchest.convert(path)
