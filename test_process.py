import hashlib
import io
import json
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock

from PIL import Image

import chexpert
import process


def sample(fmt):
    im = Image.linear_gradient('L').resize((800, 600))
    out = io.BytesIO()
    im.save(out, fmt)
    return out.getvalue()


class TestProcess(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.src, self.dst = Mock(), Mock()
        self.client.bucket.side_effect = lambda name, **kw: {'src': self.src, 'dst': self.dst}[name]
        self.blobs = {}
        def output(name):
            if name not in self.blobs:
                b = Mock(metadata={})
                b.exists.return_value = False
                def write(payload, **kwargs):
                    self.assertEqual(kwargs['if_generation_match'], 0)
                    b.exists.return_value = True
                    b.download_as_bytes.return_value = payload if isinstance(payload, bytes) else payload.encode()
                b.upload_from_string.side_effect = write
                self.blobs[name] = b
            return self.blobs[name]
        self.dst.blob.side_effect = output
        self.files = []
        for i, fmt in enumerate(['JPEG', 'PNG']):
            blob = Mock(generation=42)
            blob.name = f'files/p10/{i}.{fmt.lower()}'
            blob.download_as_bytes.return_value = sample(fmt)
            self.files.append(blob)
        self.src.list_blobs.return_value = self.files

    def run_job(self, **kwargs):
        process.process(self.client, 'gs://src/files', 'gs://dst/small', billing_project='project', **kwargs)

    def test_conversion_resume_and_changes(self):
        self.run_job()
        self.client.bucket.assert_any_call('src', user_project='project')
        raw = self.blobs['small/part-00000.tar'].download_as_bytes()
        with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
            self.assertEqual(archive.getnames(), ['p10/0.png', 'p10/1.png', 'manifest.json'])
            with Image.open(archive.extractfile('p10/0.png')) as im:
                self.assertEqual((im.mode, im.size), ('L', (512, 384)))
        self.run_job(workers=1)
        self.files[0].download_as_bytes.assert_called_once_with(if_generation_match=42)
        self.files[0].generation += 1
        with self.assertRaises(ValueError):
            self.run_job()

    def test_check(self):
        self.run_job(check=True)
        for b in self.blobs.values():
            b.upload_from_string.assert_not_called()

    def test_failure(self):
        self.files[1].download_as_bytes.return_value = b'broken'
        with self.assertRaises(OSError):
            self.run_job()
        self.assertNotIn('small/SHA256SUMS', self.blobs)
        self.assertFalse(self.blobs['small/part-00000.tar'].exists())


    def test_chexpert_splits(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'small.zip'
            with zipfile.ZipFile(path, 'w') as z:
                for split in ('train', 'valid'):
                    z.writestr(f'CheXpert-v1.0/{split}/patient001/study2/view1_frontal.jpg', sample('JPEG'))
                    z.writestr(f'CheXpert-v1.0/{split}.csv', split.encode())
                z.writestr('__MACOSX/valid/._image.jpg', b'ignored')
            for split in ('train', 'valid'):
                chexpert.convert([path], split, self.dst, 'small/')
                base = f'small/{split}/small/'
                self.assertEqual(self.blobs[base+split+'.csv'].download_as_bytes(), split.encode())
                data = self.blobs[base+'part-00000.tar'].download_as_bytes()
                with tarfile.open(fileobj=io.BytesIO(data)) as tar:
                    self.assertEqual(tar.getnames(), [split+'/patient001/study2/view1_frontal.png', 'manifest.json'])
                self.assertEqual(hashlib.sha256(data).hexdigest(),
                                 self.blobs[base+'SHA256SUMS'].download_as_bytes().decode().split()[0])
            self.assertNotIn('small/valid/small/train.csv', self.blobs)

    def test_chexpert_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = [Path(tmp)/'a.zip', Path(tmp)/'b.zip']
            for i, path in enumerate(paths):
                with zipfile.ZipFile(path, 'w') as z:
                    z.writestr(f'batch/patient{i}/study1/view1.jpg', sample('JPEG'))
            annotation = Path(tmp)/'train.csv'
            annotation.write_bytes(b'Path,Edema\r\nexample,-1\r\n')
            def run(archives):
                chexpert.convert(archives, 'train', self.dst, 'out/', annotations=annotation)
            run(paths[:1])
            bad = self.dst.blob('out/train/b/part-00000.tar')
            write = bad.upload_from_string.side_effect
            bad.upload_from_string.side_effect = ConnectionError
            with self.assertRaises(ConnectionError):
                run(paths)
            self.assertNotIn('out/train/b/SHA256SUMS', self.blobs)
            bad.upload_from_string.side_effect = write
            run(paths[::-1])
            self.blobs['out/train/a/part-00000.tar'].upload_from_string.assert_called_once()
            self.assertEqual(self.blobs['out/train/b/train.csv'].download_as_bytes(), annotation.read_bytes())
            with zipfile.ZipFile(paths[1], 'w') as z:
                z.writestr('batch/patient1/study1/view1.jpg', sample('PNG'))
            with self.assertRaisesRegex(ValueError, 'snapshot'):
                run(paths)

    def test_chexpert_collision(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'valid.zip'
            with zipfile.ZipFile(path, 'w') as z:
                for prefix in ('a', 'b'):
                    z.writestr(prefix+'/valid/patient1/study1/view1.jpg', sample('JPEG'))
            with self.assertRaisesRegex(ValueError, 'Duplicate'):
                chexpert.convert([path], 'valid')

    def test_original_mimic_resume(self):
        self.run_job()
        header = self.blobs['small/run.json']
        original = json.loads(header.download_as_bytes())
        original['code_sha256'] = 'ef498804ad1cae1406927e5112f433391f7b48ba9ec012d1d794ee4b0e070557'
        header.download_as_bytes.return_value = json.dumps(original).encode()
        self.run_job()
        self.blobs['small/part-00000.tar'].upload_from_string.assert_called_once()


if __name__ == '__main__':
    unittest.main()
