import os
import re
import struct
import argparse
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pprint import pprint
from random import randint
from PIL import Image
from pillow_heif import register_heif_opener
import exifread

register_heif_opener()

FILENAME_FORMAT = '%Y%m%d_%H%M%S'

# EXIF tags. DateTimeOriginal and DateTimeDigitized live in the Exif sub-IFD,
# DateTime (the last time the file was changed) lives in the main IFD.
EXIF_IFD = 0x8769
EXIF_DATETIME_ORIGINAL = 36867
EXIF_DATETIME_DIGITIZED = 36868
EXIF_DATETIME = 306

# Where a timestamp came from
SOURCE_METADATA = 'metadata'
SOURCE_FILENAME = 'filename'
SOURCE_MTIME = 'modified time'


@dataclass
class MediaTimestamp:
    value: datetime
    source: str


@dataclass
class CategorizedMedia:
    total: list[str] = field(default_factory=list)
    directories: list[str] = field(default_factory=list)
    files_to_convert: list[str] = field(default_factory=list)
    unsupported_type: list[str] = field(default_factory=list)
    completed: list[str] = field(default_factory=list)
    skipped_directories: list[str] = field(default_factory=list)


# "2023:01:01 12:30:45", "2023-01-01T12:30:45.123+08:00", "2023-01-01T12:30"...
# Anything after the seconds (fractions, time zone) is ignored: like EXIF, we
# keep the local wall-clock time the photo was taken at.
TIMESTAMP_RE = re.compile(r'(\d{4})[:\-](\d{2})[:\-](\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?')


def parse_timestamp(text) -> datetime | None:
    if text is None:
        return None
    if isinstance(text, bytes):
        text = text.decode(errors='ignore')
    m = TIMESTAMP_RE.match(str(text).strip())
    if not m:
        return None
    try:
        # Rejects empty values such as "0000:00:00 00:00:00"
        return datetime(*(int(g or 0) for g in m.groups()))
    except ValueError:
        return None


def timestamp_from_pillow_exif(image: Image.Image) -> datetime | None:
    exif = image.getexif()
    if not exif:
        return None
    exif_ifd = exif.get_ifd(EXIF_IFD)
    for value in (exif_ifd.get(EXIF_DATETIME_ORIGINAL),
                  exif_ifd.get(EXIF_DATETIME_DIGITIZED),
                  exif.get(EXIF_DATETIME)):
        timestamp = parse_timestamp(value)
        if timestamp:
            return timestamp
    return None


# IMG_20230101_123045, PHOTO-2023-11-07-22-20-46, 2023-01-01 12.30.45, 20230101123045...
FILENAME_TIMESTAMP_RE = re.compile(
    r'(?<!\d)(\d{4})([-_.:]?)(\d{2})\2(\d{2})[ _T.-]?(\d{2})([-_.:]?)(\d{2})\6(\d{2})(?!\d)')


def timestamp_from_filename(file_path: str) -> datetime | None:
    # Only look at the file's own name, not the folders it is in
    name = os.path.splitext(os.path.basename(file_path))[0]
    for m in FILENAME_TIMESTAMP_RE.finditer(name):
        year, _, month, day, hour, _, minute, second = m.groups()
        try:
            return datetime(int(year), int(month), int(day), int(hour), int(minute), int(second))
        except ValueError:
            continue
    return None


def fallback_timestamp(file_path: str) -> MediaTimestamp:
    timestamp = timestamp_from_filename(file_path)
    if timestamp:
        return MediaTimestamp(timestamp, SOURCE_FILENAME)
    # Last resort: often the date the file was copied, not when it was taken
    return MediaTimestamp(datetime.fromtimestamp(os.path.getmtime(file_path)), SOURCE_MTIME)


def get_image_timestamp(file_path: str) -> MediaTimestamp:
    with Image.open(file_path) as image:
        timestamp = timestamp_from_pillow_exif(image)
    if timestamp:
        return MediaTimestamp(timestamp, SOURCE_METADATA)
    return fallback_timestamp(file_path)


XMP_DATE_TAGS = ('photoshop:DateCreated', 'xmp:CreateDate', 'exif:DateTimeOriginal')


def get_png_timestamp(file_path: str) -> MediaTimestamp:
    with Image.open(file_path) as image:
        image.load()
        timestamp = timestamp_from_pillow_exif(image)
        xmp = image.info.get('XML:com.adobe.xmp')
    if timestamp:
        return MediaTimestamp(timestamp, SOURCE_METADATA)

    # If the file is from Photoshop, we can try and get the date created from its XMP
    if xmp:
        if isinstance(xmp, bytes):
            xmp = xmp.decode(errors='ignore')
        for tag in XMP_DATE_TAGS:
            # Written either as an element or as an attribute
            m = re.search(rf'<{tag}>([^<]+)</{tag}>|{tag}="([^"]+)"', xmp)
            timestamp = parse_timestamp(m[1] or m[2]) if m else None
            if timestamp:
                return MediaTimestamp(timestamp, SOURCE_METADATA)

    return fallback_timestamp(file_path)


def get_webp_timestamp(file_path: str) -> MediaTimestamp:
    # Pillow reads the EXIF chunk of most WebP files; exifread is the fallback
    with Image.open(file_path) as image:
        timestamp = timestamp_from_pillow_exif(image)
    if timestamp:
        return MediaTimestamp(timestamp, SOURCE_METADATA)
    with open(file_path, 'rb') as f:
        tags = exifread.process_file(f, details=False)
    for tag in ('EXIF DateTimeOriginal', 'EXIF DateTimeDigitized', 'Image DateTime'):
        timestamp = parse_timestamp(tags.get(tag))
        if timestamp:
            return MediaTimestamp(timestamp, SOURCE_METADATA)
    return fallback_timestamp(file_path)


# --- MP4 / MOV ---------------------------------------------------------------

QUICKTIME_EPOCH = datetime(1904, 1, 1)
APPLE_CREATION_DATE_KEY = b'com.apple.quicktime.creationdate'


def _iter_atoms(f, start: int, end: int):
    """Yield (type, content_start, content_end) for each atom between start and end."""
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        header = f.read(8)
        if len(header) < 8:
            return
        size, kind = struct.unpack('>I4s', header)
        header_size = 8
        if size == 1:
            size = struct.unpack('>Q', f.read(8))[0]
            header_size = 16
        elif size == 0:
            size = end - pos
        if size < header_size:
            return
        yield kind, pos + header_size, min(pos + size, end)
        pos += size


def _find_atom(f, start: int, end: int, kind: bytes) -> tuple[int, int] | None:
    for atom_kind, content_start, content_end in _iter_atoms(f, start, end):
        if atom_kind == kind:
            return content_start, content_end
    return None


def _apple_creation_date(f, meta_start: int, meta_end: int) -> datetime | None:
    """com.apple.quicktime.creationdate: local time the video was recorded (iPhone)."""
    # A QuickTime 'meta' atom has no version/flags, an ISO one has 4 bytes of them
    f.seek(meta_start)
    if f.read(8)[4:8] != b'hdlr':
        meta_start += 4

    keys = _find_atom(f, meta_start, meta_end, b'keys')
    ilst = _find_atom(f, meta_start, meta_end, b'ilst')
    if not keys or not ilst:
        return None

    f.seek(keys[0] + 4)  # skip version/flags
    (count,) = struct.unpack('>I', f.read(4))
    key_index = None
    for i in range(1, count + 1):
        key_size, _namespace = struct.unpack('>I4s', f.read(8))
        if key_size < 8:
            return None
        if f.read(key_size - 8) == APPLE_CREATION_DATE_KEY:
            key_index = i
            break
    if key_index is None:
        return None

    for item_kind, item_start, item_end in _iter_atoms(f, *ilst):
        if struct.unpack('>I', item_kind)[0] != key_index:
            continue
        data = _find_atom(f, item_start, item_end, b'data')
        if data:
            f.seek(data[0] + 8)  # skip type and locale
            return parse_timestamp(f.read(data[1] - data[0] - 8))
    return None


def _mvhd_creation_date(f, mvhd_start: int) -> datetime | None:
    """mvhd creation time: UTC, converted to this computer's time zone."""
    f.seek(mvhd_start)
    version = f.read(4)[0]
    if version == 1:
        (seconds,) = struct.unpack('>Q', f.read(8))
    else:
        (seconds,) = struct.unpack('>I', f.read(4))
    if seconds == 0:
        return None
    utc = QUICKTIME_EPOCH + timedelta(seconds=seconds)
    if utc.year < 1971:
        return None
    return datetime.fromtimestamp((utc - datetime(1970, 1, 1)).total_seconds())


def get_video_timestamp(file_path: str) -> MediaTimestamp:
    with open(file_path, 'rb') as f:
        moov = _find_atom(f, 0, os.path.getsize(file_path), b'moov')
        if moov:
            meta = _find_atom(f, *moov, b'meta')
            timestamp = _apple_creation_date(f, *meta) if meta else None
            if not timestamp:
                mvhd = _find_atom(f, *moov, b'mvhd')
                timestamp = _mvhd_creation_date(f, mvhd[0]) if mvhd else None
            if timestamp:
                return MediaTimestamp(timestamp, SOURCE_METADATA)
    return fallback_timestamp(file_path)


# -----------------------------------------------------------------------------

TIMESTAMP_FUNCTIONS = {
        '.jpg': get_image_timestamp,
        '.jpeg': get_image_timestamp,
        '.heic': get_image_timestamp,
        '.png': get_png_timestamp,
        '.webp': get_webp_timestamp,
        '.mp4': get_video_timestamp,
        '.mov': get_video_timestamp,
        }


def get_filetype(filepath: str) -> str:
    return str(os.path.splitext(filepath)[-1]).lower()


def is_supported(filetype: str) -> bool:
    return filetype in TIMESTAMP_FUNCTIONS.keys()


def get_timestamp_of_media(file_path: str, shift_hours: float = 0) -> MediaTimestamp | None:
    ex = get_filetype(file_path)
    if not is_supported(ex):
        print(f"Filetype not supported: {file_path}")
        return None
    timestamp = TIMESTAMP_FUNCTIONS[ex](file_path)
    # Only metadata comes from the camera's clock, so only it gets corrected
    if shift_hours and timestamp.source == SOURCE_METADATA:
        timestamp.value += timedelta(hours=shift_hours)
    return timestamp


def timestamp_to_filename(timestamp: datetime) -> str:
    return timestamp.strftime(FILENAME_FORMAT)


def new_path_for(file_path: str, timestamp: datetime) -> str:
    return os.path.join(os.path.dirname(file_path), timestamp_to_filename(timestamp) + get_filetype(file_path))


def rename_file(old_name: str, new_name: str):
    try_name = new_name
    (new_name_base, ex) = os.path.splitext(new_name)
    while os.path.exists(try_name):
        ri = str(randint(100, 199))
        try_name = new_name_base + "_" + ri + ex
    print("Rename: ", old_name, " -> ", try_name)
    os.rename(old_name, try_name)


# Folders a recursive scan never goes into: renaming files inside an Apple Photos
# library would break it, and hidden folders (.git, .Trashes...) aren't photo folders.
SKIPPED_FOLDER_SUFFIXES = ('.photoslibrary',)


def should_skip_folder(name: str) -> bool:
    return name.startswith('.') or name.lower().endswith(SKIPPED_FOLDER_SUFFIXES)


def get_image_list(dir_path: str, recursive: bool = False) -> CategorizedMedia | None:
    if dir_path is None:
        return None

    media = CategorizedMedia()

    # Symlinked folders are not followed, so a link can't cause a loop
    for root, dirs, files in os.walk(dir_path):
        dirs.sort()
        for d in dirs:
            full_path = os.path.join(root, d)
            media.total.append(full_path)
            if recursive and should_skip_folder(d):
                media.skipped_directories.append(full_path)
            else:
                media.directories.append(full_path)
        if recursive:
            dirs[:] = [d for d in dirs if not should_skip_folder(d)]
        else:
            dirs.clear()

        # Grab all files and find the status of them
        for file in sorted(files):
            full_path = os.path.join(root, file)
            media.total.append(full_path)

            if not is_supported(get_filetype(full_path)):
                media.unsupported_type.append(full_path)
                continue
            if re.match(pattern="[0-9]{8}_[0-9]{6}.*", string=file):  # Pattern: YYYYMMDD_HHMMSS. We don't want to touch these
                media.completed.append(full_path)
                continue

            media.files_to_convert.append(full_path)

    return media


def describe(timestamp: MediaTimestamp) -> str:
    return f"{timestamp.value.strftime('%Y:%m:%d %H:%M:%S')} (from {timestamp.source})"


MTIME_WARNING = ("Warning: no date found in the metadata or filename, so the file's modified time was used. "
                 "That is often when the file was copied, not when it was taken.")


def main():

    parser = argparse.ArgumentParser(
        description='Rename photos and videos to YYYYMMDD_HHMMSS.ext using the date they were taken. '
                    'The date comes from the file\'s metadata, then a date in its filename, then its '
                    'modified time. You are shown a preview and asked before anything is renamed.',
        epilog='Supported types: ' + ', '.join(TIMESTAMP_FUNCTIONS) + '. '
               'Examples: %(prog)s -f IMG_1234.heic | %(prog)s -d ~/Pictures/export --shift 13')
    parser.add_argument('-f', '--file', metavar='PATH', type=str,
                        help='rename a single file. It stays in its folder and keeps its extension '
                             '(lowercased), e.g. IMG_1234.HEIC -> 20230804_224512.heic')
    parser.add_argument('-d', '--directory', metavar='PATH', type=str,
                        help='rename every supported file in this folder (subfolders are not included). '
                             'Files already named YYYYMMDD_HHMMSS are skipped, and other file types are '
                             'left alone')
    parser.add_argument('-r', '--recursive', action='store_true',
                        help='with --directory, also rename files in every subfolder, all the way down. '
                             'Files keep their folders. Hidden folders and Apple Photos libraries '
                             '(.photoslibrary) are skipped')
    parser.add_argument('-s', '--shift', metavar='HOURS', type=float, default=0,
                        help='hours to add to dates read from metadata, to correct a camera clock '
                             'set to the wrong time zone (e.g. --shift 13 or --shift -5.5)')
    args = parser.parse_args()
    if args.recursive and not args.directory:
        parser.error('--recursive only works with --directory')

    if args.file:
        try:
            timestamp = get_timestamp_of_media(args.file, args.shift)
        except Exception as e:
            print(f"Could not read {args.file}: {e}")
            return
        if not timestamp:
            print(f"Could not get datetime of {args.file}")
            return
        print(f"Datetime is: {describe(timestamp)}")
        if timestamp.source == SOURCE_MTIME:
            print(MTIME_WARNING)
        new_path = new_path_for(args.file, timestamp.value)
        print("{:<20} -> {:<20}".format(os.path.basename(args.file), os.path.basename(new_path)))
        ans = input("Would you like to rename the file? (y/n)")
        if ans == "y":
            rename_file(args.file, new_path)
        else:
            return

    elif args.directory:
        # Index all of the files in the filepath
        media_lists = get_image_list(args.directory, args.recursive)
        if not media_lists:
            raise NotImplementedError

        # Stats about what was found
        print(f"Total: {len(media_lists.total)}")
        print(f"Directories: {len(media_lists.directories)}" + (" (searched)" if args.recursive else " (not searched, use --recursive)"))
        if media_lists.skipped_directories:
            print(f"Skipped directories: {len(media_lists.skipped_directories)}")
            pprint(media_lists.skipped_directories)
        print(f"Files to convert: {len(media_lists.files_to_convert)}")
        print(f"Unsupported filetype: {len(media_lists.unsupported_type)}")
        print(f"Already completed files: {len(media_lists.completed)}")
        if args.shift:
            print(f"Shifting dates from metadata by {args.shift:+g} hours")

        error = []
        new_filenames: list[tuple[str, str, MediaTimestamp]] = []

        print("")
        for file in media_lists.files_to_convert:
            try:
                timestamp = get_timestamp_of_media(file, args.shift)
            except Exception as e:
                print(f"Could not read {file}: {e}")
                timestamp = None
            if timestamp is None:
                error.append(file)
                continue
            new_filenames.append((file, new_path_for(file, timestamp.value), timestamp))

        print('Files to rename: ')
        sorted_filenames = sorted(new_filenames, key=lambda x: x[2].value)
        for old_filename, new_filename, timestamp in sorted_filenames:
            # Show the path from the chosen folder, so files in subfolders can be told apart
            print("{:<40} -> {:<25} {}".format(os.path.relpath(old_filename, args.directory), os.path.basename(new_filename),
                                               f"(from {timestamp.source})"))

        print('Failed files: ')
        pprint(error)

        print('Unsupported filetypes: ')
        pprint(media_lists.unsupported_type)
        print('')

        if len(sorted_filenames) == 0:
            print("No files to convert")
            return

        from_mtime = [old for old, _, timestamp in sorted_filenames if timestamp.source == SOURCE_MTIME]
        if from_mtime:
            print(f"{len(from_mtime)} file(s) used the modified time. " + MTIME_WARNING.split('. ', 1)[1])
            print('')

        oldest_timestamp = sorted_filenames[0][2].value
        newest_timestamp = sorted_filenames[-1][2].value
        print(f"Time range of files: {oldest_timestamp.strftime('%a %d %b %Y, %I:%M%p')} -> {newest_timestamp.strftime('%a %d %b %Y, %I:%M%p')}")

        ans = input("Would you like to rename the files? (y/n)")
        if ans == "y":
            for (old_filename, new_filename, _) in sorted_filenames:
                rename_file(old_filename, new_filename)
        else:
            return

    else:
        parser.print_help()


if __name__ == "__main__":
    main()
