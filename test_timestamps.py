import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from PIL import Image

from main import SOURCE_FILENAME, SOURCE_METADATA, get_timestamp_of_media


class TimestampTests(unittest.TestCase):
    def test_dng_reads_tiff_date_before_filename_and_applies_shift(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'IMG_20200101_120000.DNG'
            # A minimal TIFF container exercises the same ExifRead path as DNG.
            Image.new('RGB', (1, 1)).save(
                path, format='TIFF', tiffinfo={306: '2024:01:01 00:15:00'})
            result = get_timestamp_of_media(str(path), shift_hours=-5.5)

            self.assertEqual(result.source, SOURCE_METADATA)
            self.assertEqual(result.value, datetime(2023, 12, 31, 18, 45))

    def test_webp_without_exif_keeps_the_filename_date_unshifted(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'IMG_20240101_001500.webp'
            Image.new('RGB', (1, 1)).save(path)
            result = get_timestamp_of_media(str(path), shift_hours=-5.5)

            self.assertEqual(result.source, SOURCE_FILENAME)
            self.assertEqual(result.value, datetime(2024, 1, 1, 0, 15))


if __name__ == '__main__':
    unittest.main()
