import io
import tarfile
import unittest
from unittest.mock import Mock

from PIL import Image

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


if __name__ == '__main__':
    unittest.main()
