import io
import json
import tarfile
import unittest

import numpy as np
from PIL import Image
from pydicom.dataset import Dataset, FileMetaDataset
from unittest.mock import Mock
from pydicom.uid import ExplicitVRLittleEndian, RLELossless, SecondaryCaptureImageStorage

import test_process
from brax import convert


def dicom(pixels, compressed=False, **tags):
    ds = Dataset()
    ds.file_meta = FileMetaDataset()
    ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds.SOPClassUID = SecondaryCaptureImageStorage
    ds.SOPInstanceUID = '2.25.123'
    ds.PhotometricInterpretation = 'MONOCHROME2'
    ds.SamplesPerPixel = 1
    ds.PixelRepresentation = 1
    ds.BitsStored = ds.BitsAllocated = 16
    ds.HighBit = 15
    ds.Rows, ds.Columns = pixels.shape
    ds.PixelData = pixels.astype('<i2').tobytes()
    for key, value in tags.items():
        setattr(ds, key, value)
    if compressed:
        ds.compress(RLELossless)
    out = io.BytesIO()
    ds.save_as(out, enforce_file_format=True)
    return out.getvalue()


class BraxTest(unittest.TestCase):
    def test_display(self):
        pixels = np.array([[-100, 0, 1], [2, 3, 4]])
        raw = dicom(pixels, compressed=True, PixelPaddingValue=-100,
                    PhotometricInterpretation='MONOCHROME1', WindowCenter=[2, 3],
                    WindowWidth=[3, 4], RescaleSlope=1, RescaleIntercept=0)
        png, row = convert.convert(raw, 512)
        self.assertEqual(row['voi'], 'window')
        self.assertEqual(row['output_wh'], [3, 2])
        self.assertEqual(list(np.asarray(Image.open(io.BytesIO(png))).flat),
                         [0, 255, 191, 64, 0, 0])

    def test_reject(self):
        for tags in [{}, {'NumberOfFrames': 2}, {'RescaleSlope': 1}]:
            with self.assertRaises(ValueError):
                convert.convert(dicom(np.ones((3, 2)), **tags), 512)

    def test_cloud(self):
        fake = test_process.TestProcess()
        fake.setUp()
        image, sheet = fake.files
        image.name = 'files/id1/Study1/Series1/image-1.dcm'
        image.download_as_bytes.return_value = dicom(np.arange(32).reshape(4, 8), PatientID='1')
        sheet.name = 'files/master_spreadsheet_update.csv'
        sheet.download_as_bytes.return_value = b'DicomPath,PatientID\r\nid1/Study1/Series1/image-1.dcm,1\r\n'
        extra = Mock(generation=42)
        extra.name = 'files/000-unindexed.dcm'
        fake.files.append(extra)
        def run(**kw):
            convert.run(fake.client, 'gs://src/files', 'gs://dst/out', limit=1, edge=4, **kw)
        run(check=True)
        self.assertFalse(fake.blobs)
        run()
        extra.download_as_bytes.assert_not_called()
        config = json.loads(fake.blobs['out/run.json'].download_as_bytes())
        self.assertEqual(config['source_dicom_count'], 2)
        self.assertEqual(config['indexed_count'], 1)
        self.assertEqual(config['excluded_unindexed_count'], 1)
        self.assertEqual(fake.blobs['out/master_spreadsheet.csv'].download_as_bytes(),
                         sheet.download_as_bytes.return_value)
        blob = fake.blobs['out/part-00000.tar']
        with tarfile.open(fileobj=io.BytesIO(blob.download_as_bytes())) as tar:
            row, = json.load(tar.extractfile('manifest.json'))
            self.assertEqual(row['tags']['PatientID'], '1')
            self.assertEqual(Image.open(tar.extractfile(row['path'])).size, (4, 2))
        run()
        blob.upload_from_string.assert_called_once()
        image.generation += 1
        with self.assertRaises(ValueError):
            run()

    def test_index_missing_and_duplicate(self):
        items = [('a.dcm', object())]
        for body, message in [
            (b'DicomPath\nmissing.dcm\n', 'missing from source'),
            (b'DicomPath\na.dcm\n./a.dcm\n', 'Duplicate CSV'),
            (b'DicomPath\n../a.dcm\n', 'Invalid CSV'),
            (b'PatientID\n1\n', 'Missing DicomPath'),
        ]:
            with self.subTest(message=message):
                with self.assertRaisesRegex(ValueError, message):
                    convert.indexed_items(items, body)

    def test_index_order_and_normalization(self):
        a, b, extra = object(), object(), object()
        self.assertEqual(
            convert.indexed_items(
                [('b.dcm', b), ('a.dcm', a), ('extra.dcm', extra)],
                b'\xef\xbb\xbfDicomPath\r\n./b.dcm\r\na.dcm\r\n',
            ),
            [('a.dcm', a), ('b.dcm', b)],
        )
