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
