import os
import re
import struct
import argparse
import functools
import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pprint import pprint
from PIL import Image
from pillow_heif import register_heif_opener
import exifread
from find_duplicates import Progress

register_heif_opener()

FILENAME_FORMAT = '%Y%m%d_%H%M%S'

# EXIF tags. DateTimeOriginal and DateTimeDigitized live in the Exif sub-IFD,
# DateTime (the last time the file was changed) lives in the main IFD.
EXIF_IFD = 0x8769
EXIF_DATETIME_ORIGINAL = 36867
EXIF_DATETIME_DIGITIZED = 36868
EXIF_DATETIME = 306
# Fractions of a second for each of the above (also in the Exif sub-IFD)
EXIF_SUBSEC = 37520
EXIF_SUBSEC_ORIGINAL = 37521
EXIF_SUBSEC_DIGITIZED = 37522

# Where a timestamp came from
SOURCE_METADATA = 'metadata'
SOURCE_FILENAME = 'filename'
SOURCE_MTIME = 'modified time'

# Files the system creates by itself. They are never listed, counted or renamed.
# Upper and lower case are treated the same.
IGNORED_FILES = [
    'Thumbs.db',
    '.DS_Store',
]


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
    companion_files: list[str] = field(default_factory=list)
    edit_files: list[str] = field(default_factory=list)


# "2023:01:01 12:30:45", "2023-01-01T12:30:45.123+08:00", "2023-01-01T12:30"...
# The time zone is ignored: like EXIF, we keep the local wall-clock time the
# photo was taken at. Fractions of a second are kept to order burst photos.
TIMESTAMP_RE = re.compile(r'(\d{4})[:\-](\d{2})[:\-](\d{2})[ T](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?')


def _microseconds(fraction) -> int:
    """'123' (as in .123 seconds) -> 123000. Anything that isn't digits -> 0."""
    digits = str(fraction or '').strip().rstrip('\x00')
    return int(digits[:6].ljust(6, '0')) if digits.isdigit() else 0


def parse_timestamp(text, subsec=None) -> datetime | None:
    """subsec: an EXIF SubSecTime value, used when the text has no fraction of its own."""
    if text is None:
        return None
    if isinstance(text, bytes):
        text = text.decode(errors='ignore')
    m = TIMESTAMP_RE.match(str(text).strip())
    if not m:
        return None
    try:
        # Rejects empty values such as "0000:00:00 00:00:00"
        return datetime(*(int(g or 0) for g in m.groups()[:6]),
                        microsecond=_microseconds(m[7] or subsec))
    except ValueError:
        return None


def timestamp_from_pillow_exif(image: Image.Image) -> datetime | None:
    exif = image.getexif()
    if not exif:
        return None
    exif_ifd = exif.get_ifd(EXIF_IFD)
    for value, subsec in ((exif_ifd.get(EXIF_DATETIME_ORIGINAL), exif_ifd.get(EXIF_SUBSEC_ORIGINAL)),
                          (exif_ifd.get(EXIF_DATETIME_DIGITIZED), exif_ifd.get(EXIF_SUBSEC_DIGITIZED)),
                          (exif.get(EXIF_DATETIME), exif_ifd.get(EXIF_SUBSEC))):
        timestamp = parse_timestamp(value, subsec)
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


def timestamp_from_exifread(file_path: str) -> datetime | None:
    with open(file_path, 'rb') as f:
        tags = exifread.process_file(f, details=False)
    for tag, subsec_tag in (('EXIF DateTimeOriginal', 'EXIF SubSecTimeOriginal'),
                            ('EXIF DateTimeDigitized', 'EXIF SubSecTimeDigitized'),
                            ('Image DateTime', 'EXIF SubSecTime')):
        timestamp = parse_timestamp(tags.get(tag) and str(tags[tag]),
                                    tags.get(subsec_tag) and str(tags[subsec_tag]))
        if timestamp:
            return timestamp
    return None


def get_webp_timestamp(file_path: str) -> MediaTimestamp:
    # Pillow reads the EXIF chunk of most WebP files; exifread is the fallback
    with Image.open(file_path) as image:
        timestamp = timestamp_from_pillow_exif(image)
    if not timestamp:
        timestamp = timestamp_from_exifread(file_path)
    if timestamp:
        return MediaTimestamp(timestamp, SOURCE_METADATA)
    return fallback_timestamp(file_path)


def get_dng_timestamp(file_path: str) -> MediaTimestamp:
    # DNG (raw) files are TIFF-based, but Pillow can't open them, so exifread reads the EXIF
    timestamp = timestamp_from_exifread(file_path)
    if timestamp:
        return MediaTimestamp(timestamp, SOURCE_METADATA)
    return fallback_timestamp(file_path)


# --- MP4 / MOV ---------------------------------------------------------------

QUICKTIME_EPOCH = datetime(1904, 1, 1)
APPLE_CREATION_DATE_KEY = b'com.apple.quicktime.creationdate'
APPLE_CONTENT_ID_KEY = b'com.apple.quicktime.content.identifier'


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


def _apple_metadata(f, meta_start: int, meta_end: int, wanted_key: bytes) -> bytes | None:
    """The value stored under one of Apple's com.apple.quicktime.* keys."""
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
        if f.read(key_size - 8) == wanted_key:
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
            return f.read(data[1] - data[0] - 8)
    return None


def _apple_creation_date(f, meta_start: int, meta_end: int) -> datetime | None:
    """com.apple.quicktime.creationdate: local time the video was recorded (iPhone)."""
    return parse_timestamp(_apple_metadata(f, meta_start, meta_end, APPLE_CREATION_DATE_KEY))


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
        '.heif': get_image_timestamp,
        '.avif': get_image_timestamp,
        '.png': get_png_timestamp,
        '.webp': get_webp_timestamp,
        '.dng': get_dng_timestamp,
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


# --- Live Photos --------------------------------------------------------------
#
# A Live Photo is exported as a photo and a short video with the same file name, and
# Apple stores the same content ID inside both. The ID is what proves they belong
# together: iPhones reuse numbers, so IMG_0960.HEIC and IMG_0960.MOV can be unrelated.

VIDEO_TYPES = ('.mp4', '.mov')
EXIF_MAKER_NOTE = 37500
APPLE_MAKER_NOTE_HEADER = b'Apple iOS\x00'
APPLE_CONTENT_ID_TAG = 17


def is_video(file_path: str) -> bool:
    return get_filetype(file_path) in VIDEO_TYPES


def _clean_id(value: bytes | None) -> str | None:
    return (value or b'').rstrip(b'\x00').decode('ascii', errors='ignore').strip() or None


def photo_content_id(file_path: str) -> str | None:
    if get_filetype(file_path) not in ('.heic', '.heif', '.jpg', '.jpeg'):
        return None
    with Image.open(file_path) as image:
        note = image.getexif().get_ifd(EXIF_IFD).get(EXIF_MAKER_NOTE)
    if not isinstance(note, bytes) or not note.startswith(APPLE_MAKER_NOTE_HEADER):
        return None
    # After a 14 byte header: a tag count, then 12 bytes per tag
    order = '>' if note[12:14] == b'MM' else '<'
    try:
        (count,) = struct.unpack_from(order + 'H', note, 14)
        for i in range(count):
            tag, _type, size, offset = struct.unpack_from(order + 'HHII', note, 16 + 12 * i)
            if tag == APPLE_CONTENT_ID_TAG:
                return _clean_id(note[offset:offset + size])
    except struct.error:
        pass
    return None


def video_content_id(file_path: str) -> str | None:
    with open(file_path, 'rb') as f:
        moov = _find_atom(f, 0, os.path.getsize(file_path), b'moov')
        meta = _find_atom(f, *moov, b'meta') if moov else None
        return _clean_id(_apple_metadata(f, *meta, APPLE_CONTENT_ID_KEY)) if meta else None


def find_live_photos(files: list[str]) -> tuple[dict[str, str], list[str]]:
    """Returns {photo: its video}, and files that may be a pair but couldn't be checked.

    The second list must not be renamed: doing so could separate a Live Photo.
    """
    same_name: dict[str, list[str]] = {}
    for file in files:
        same_name.setdefault(os.path.splitext(file)[0].lower(), []).append(file)

    pairs: dict[str, str] = {}
    unchecked: list[str] = []
    progress = Progress('Checking for Live Photos', len(files))
    for group in same_name.values():
        progress.step(len(group))
        videos = [f for f in group if is_video(f)]
        photos = [f for f in group if not is_video(f)]
        if not videos or not photos:
            continue
        try:
            photo_ids = {photo: photo_content_id(photo) for photo in sorted(photos)}
            for video in sorted(videos):
                content_id = video_content_id(video)
                match = next((p for p, i in photo_ids.items() if i and i == content_id and p not in pairs), None)
                if match:
                    pairs[match] = video
        except Exception as e:
            progress.clear()
            print(f"Could not check for a Live Photo: {', '.join(group)}: {e}")
            for photo in photos:
                pairs.pop(photo, None)
            unchecked += group
    progress.finish()
    return pairs, unchecked


def live_photo_timestamp(photo: MediaTimestamp, video: MediaTimestamp) -> MediaTimestamp:
    """The photo's date, unless only the video has a date in its metadata."""
    if photo.source != SOURCE_METADATA and video.source == SOURCE_METADATA:
        return video
    return photo


# --- iPhone edit files (.aae) -------------------------------------------------
#
# An .aae file lists the edits made to a photo or video. It has no date of its own, so
# it takes the new name of the file it belongs to: IMG_1234.AAE and IMG_O1234.AAE both
# belong to IMG_1234.HEIC. The second kind gets _O added, to keep the two apart.

EDIT_FILE_TYPE = '.aae'


def is_edit_file(file_path: str) -> bool:
    return get_filetype(file_path) == EDIT_FILE_TYPE


def edit_file_owner(file_path: str) -> tuple[str, str]:
    """(path without extension of the file it belongs to, in lower case; suffix for the new name)"""
    folder, name = os.path.split(os.path.splitext(file_path)[0].lower())
    m = re.fullmatch(r'img_o(\d.*)', name)
    return (os.path.join(folder.lower(), f'img_{m[1]}'), '_O') if m else (os.path.join(folder, name), '')


def find_edit_files(edit_files: list[str], files: list[str],
                    live_photos: dict[str, str]) -> tuple[dict[str, list[tuple[str, str]]], list[str]]:
    """Returns {photo or video: [(its edit file, suffix)]}, and edit files without a clear owner."""
    videos = set(live_photos.values())
    owners: dict[str, list[str]] = {}
    for file in files:
        if file not in videos:  # the photo stands for the whole Live Photo
            owners.setdefault(os.path.splitext(file)[0].lower(), []).append(file)

    found: dict[str, list[tuple[str, str]]] = {}
    unmatched = []
    for edit_file in sorted(edit_files):
        stem, suffix = edit_file_owner(edit_file)
        candidates = owners.get(stem, [])
        if len(candidates) == 1:
            found.setdefault(candidates[0], []).append((edit_file, suffix))
        else:
            unmatched.append(edit_file)
    return found, unmatched


# --- Naming and renaming ------------------------------------------------------

ACTION_RENAME = 'rename'
ACTION_SKIP = 'skip'
ACTION_MOVE = 'move'
ACTION_DELETE = 'delete'
DUPLICATES_FOLDER = '_duplicates'


@dataclass
class PlannedRename:
    old: str
    timestamp: MediaTimestamp
    new: str = ''
    duplicate_of: str | None = None  # an identical file that has, or will get, the same date name
    action: str = ACTION_RENAME
    # Files that always get the same name and action as this one: the video half of a
    # Live Photo, and iPhone edit files. Each has a suffix to add to the shared name.
    attached: list[tuple[str, str]] = field(default_factory=list)
    new_attached: list[str] = field(default_factory=list)

    def files(self) -> list[str]:
        return [self.old] + [path for path, _ in self.attached]

    def new_files(self) -> list[str]:
        return [self.new] + self.new_attached

    def label(self, root: str) -> str:
        return ' + '.join([os.path.relpath(self.old, root)] + [os.path.splitext(p)[1] for p, _ in self.attached])

    def new_label(self) -> str:
        return ' + '.join([os.path.basename(self.new)] + [s + get_filetype(p) for p, s in self.attached])


@functools.cache
def _file_hash(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def same_content(a: str, b: str) -> bool:
    try:
        return os.path.getsize(a) == os.path.getsize(b) and _file_hash(a) == _file_hash(b)
    except OSError:
        return False


def numbered_name(base: str, ext: str, n: int) -> str:
    """20231113_135055.jpg, then 20231113_135055_1.jpg, 20231113_135055_2.jpg..."""
    return f"{base}{ext}" if n == 0 else f"{base}_{n}{ext}"


def plan_renames(entries: list[tuple[str, MediaTimestamp]],
                 attached: dict[str, list[tuple[str, str]]]) -> list[PlannedRename]:
    """Pick every file's final name before anything is renamed, so the preview is exact.

    Files are numbered in the order they were taken (fractions of a second included),
    so burst photos get _1, _2... in order. When two files have the same time, the one
    with the shorter name comes first: IMG_1.JPG is the original, IMG_1 copy.JPG the copy.

    A photo and a video only ever share a name when they are a Live Photo, and nothing
    else shares a name with a file that has an edit file.
    """
    plans = [PlannedRename(old, timestamp, attached=attached.get(old, [])) for old, timestamp in
             sorted(entries, key=lambda e: (e[1].value, -len(attached.get(e[0], [])), len(os.path.basename(e[0])), e[0]))]

    # For each folder: lowercased file name -> the file that has it now, or will get it.
    # Lowercased because macOS and Windows treat IMG.JPG and img.jpg as the same name.
    names_by_folder: dict[str, dict[str, str]] = {}
    # For each folder: names (without extension) used by photos, and by videos
    photo_stems: dict[str, set[str]] = {}
    video_stems: dict[str, set[str]] = {}
    # ...and names that nothing else may share, because an edit file goes with them
    reserved: dict[str, set[str]] = {}

    def add_stem(folder: str, name: str):
        stem, ext = os.path.splitext(name.lower())
        if is_supported(ext):
            (video_stems if is_video(name) else photo_stems)[folder].add(stem)
        elif ext == EDIT_FILE_TYPE:
            reserved[folder].add(stem)

    progress = Progress('Choosing names', len(plans))
    for plan in plans:
        progress.step()
        folder = os.path.dirname(plan.old)
        if folder not in names_by_folder:
            names = os.listdir(folder or '.')
            names_by_folder[folder] = {n.lower(): os.path.join(folder, n) for n in names}
            photo_stems[folder], video_stems[folder], reserved[folder] = set(), set(), set()
            for name in names:
                if not is_companion_file(name):
                    add_stem(folder, name)
        taken = names_by_folder[folder]

        base = timestamp_to_filename(plan.timestamp.value)
        files = plan.files()
        n = 0
        while True:
            stem = numbered_name(base, '', n)
            names = [stem + get_filetype(plan.old)] + [stem + suffix + get_filetype(f) for f, suffix in plan.attached]
            holders = [taken.get(name.lower()) for name in names]
            if holders == files:
                break  # already has the right name
            in_use = any(holders) or stem in reserved[folder]
            if plan.attached:
                in_use = in_use or stem in photo_stems[folder] or stem in video_stems[folder]
            else:
                in_use = in_use or stem in (photo_stems if is_video(plan.old) else video_stems)[folder]
            if not in_use:
                break
            # Only a duplicate if everything that goes with it (video, edits) is identical too
            if plan.duplicate_of is None and all(h and same_content(h, f) for h, f in zip(holders, files)):
                plan.duplicate_of = holders[0]
            n += 1

        plan.new = os.path.join(folder, names[0])
        plan.new_attached = [os.path.join(folder, name) for name in names[1:]]
        if any(is_edit_file(f) for f in files):
            reserved[folder].add(stem)
        for name, file in zip(names, files):
            taken[name.lower()] = file
            add_stem(folder, name)

    progress.finish()
    return plans


def free_paths(folder: str, files: list[str]) -> list[str]:
    """Paths in folder for these files, with the same number added to all if any name is taken."""
    parts = [os.path.splitext(os.path.basename(f)) for f in files]
    n = 0
    while True:
        paths = [os.path.join(folder, numbered_name(base, ext, n)) for base, ext in parts]
        if not any(os.path.exists(path) for path in paths):
            return paths
        n += 1


def rename_together(files: list[str], targets: list[str]):
    """Rename all the files, or none: if one fails, the ones already renamed are put back."""
    done = []
    try:
        for old, new in zip(files, targets):
            # Never overwrite: only possible if the folder changed since the preview
            if os.path.exists(new):
                raise FileExistsError(f"{new} now exists")
            os.rename(old, new)
            done.append((old, new))
    except BaseException:
        for old, new in reversed(done):
            try:
                os.rename(new, old)
            except OSError as e:
                print(f"WARNING: files that belong together were separated. Could not change {new} back to {old}: {e}")
        raise


def apply_plan(plan: PlannedRename, root: str):
    files = plan.files()
    label = plan.label(root)
    try:
        if plan.action == ACTION_RENAME:
            rename_together(files, plan.new_files())
            print(f"Renamed: {label} -> {os.path.join(os.path.dirname(os.path.relpath(plan.old, root)), plan.new_label())}")
        elif plan.action == ACTION_MOVE:
            folder = os.path.join(os.path.dirname(plan.old), DUPLICATES_FOLDER)
            os.makedirs(folder, exist_ok=True)
            targets = free_paths(folder, files)
            rename_together(files, targets)
            print(f"Moved duplicate: {label} -> {os.path.relpath(targets[0], root)}")
        elif plan.action == ACTION_DELETE:
            for file in files:
                os.remove(file)
            print(f"Deleted duplicate: {label}")
    except OSError as e:
        print(f"Failed: {label}: {e}")


# Folders a recursive scan never goes into: renaming files inside an Apple Photos
# library would break it, hidden folders (.git, .Trashes...) aren't photo folders,
# and _duplicates holds duplicates this tool moved aside.
SKIPPED_FOLDER_SUFFIXES = ('.photoslibrary',)


def should_skip_folder(name: str) -> bool:
    return (name.startswith('.') or name.lower().endswith(SKIPPED_FOLDER_SUFFIXES)
            or name == DUPLICATES_FOLDER)


def is_companion_file(file_path: str) -> bool:
    """macOS "._IMG_1.JPG" files: extra info about IMG_1.JPG on network drives, not photos."""
    return os.path.basename(file_path).startswith('._')


def is_ignored_file(file_path: str) -> bool:
    return os.path.basename(file_path).lower() in {name.lower() for name in IGNORED_FILES}


def get_image_list(dir_path: str, recursive: bool = False) -> CategorizedMedia | None:
    if dir_path is None:
        return None

    media = CategorizedMedia()
    progress = Progress('Finding files')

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
            if is_ignored_file(file):
                continue
            full_path = os.path.join(root, file)
            media.total.append(full_path)
            progress.step()

            if is_companion_file(file):
                media.companion_files.append(full_path)
                continue
            if not is_supported(get_filetype(full_path)) and not is_edit_file(file):
                media.unsupported_type.append(full_path)
                continue
            if re.match(pattern="[0-9]{8}_[0-9]{6}.*", string=file):  # Pattern: YYYYMMDD_HHMMSS. We don't want to touch these
                media.completed.append(full_path)
                continue

            (media.edit_files if is_edit_file(file) else media.files_to_convert).append(full_path)

    progress.finish()
    return media


def describe(timestamp: MediaTimestamp) -> str:
    return f"{timestamp.value.strftime('%Y:%m:%d %H:%M:%S')} (from {timestamp.source})"


MTIME_WARNING = ("Warning: no date found in the metadata or filename, so the file's modified time was used. "
                 "That is often when the file was copied, not when it was taken.")


def ask(prompt: str, choices: str, default: str) -> str:
    """Ask until one of the single-letter choices is given. Enter (or no input at all) picks the default."""
    while True:
        try:
            answer = input(prompt).strip().lower() or default
        except EOFError:
            print()
            return default
        if answer in choices:
            return answer
        print(f"Please answer one of: {', '.join(choices)}")


DUPLICATE_CHOICES = {
    's': (ACTION_SKIP, 'skip: leave them as they are, with their current names'),
    'k': (ACTION_RENAME, 'keep: rename them too, numbered like any other clash (_1, _2...)'),
    'm': (ACTION_MOVE, f'move them into a "{DUPLICATES_FOLDER}" folder next to them'),
    'd': (ACTION_DELETE, 'delete them permanently'),
}


def ask_about_duplicates(duplicates: list[PlannedRename], root: str):
    print(f"Found {len(duplicates)} exact duplicate(s): same content as a file that has, or will get, the same name.")
    for plan in duplicates:
        print(f"  {plan.label(root)}  is identical to  {os.path.relpath(plan.duplicate_of, root)}")
    print("What should happen to the duplicates?")
    for letter, (_, text) in DUPLICATE_CHOICES.items():
        print(f"  [{letter}] {text}")
    print("  [e] decide for each file")
    choice = ask("Choice [s/k/m/d/e] (default s): ", 'skmde', 's')

    for plan in duplicates:
        if choice == 'e':
            letter = ask(f"{plan.label(root)}: [s]kip, [k]eep, [m]ove or [d]elete? (default s): ",
                         'skmd', 's')
        else:
            letter = choice
        plan.action = DUPLICATE_CHOICES[letter][0]


def attached_files(live_photos: dict[str, str],
                   edits: dict[str, list[tuple[str, str]]]) -> dict[str, list[tuple[str, str]]]:
    """Everything that has to be renamed along with each file."""
    attached = {photo: [(video, '')] for photo, video in live_photos.items()}
    for file, edit_files in edits.items():
        attached[file] = attached.get(file, []) + edit_files
    return attached


def review_and_rename(entries: list[tuple[str, MediaTimestamp]], attached: dict[str, list[tuple[str, str]]], root: str):
    """Work out the new names, settle duplicates, show the preview, and rename after a yes."""
    if not entries:
        print("No files to convert")
        return

    plans = plan_renames(entries, attached)
    duplicates = [p for p in plans if p.duplicate_of]
    if duplicates:
        ask_about_duplicates(duplicates, root)
        print('')
        # Skipped, moved and deleted duplicates free up their names, so number the rest again
        set_aside = [p for p in plans if p.action != ACTION_RENAME]
        kept = {p.old for p in plans if p.action == ACTION_RENAME}
        plans = plan_renames([e for e in entries if e[0] in kept], attached) + set_aside

    renames = [p for p in plans if p.action == ACTION_RENAME]
    unchanged = [p for p in renames if p.new == p.old]
    renames = [p for p in renames if p.new != p.old]

    print('Files to rename: ')
    for plan in renames:
        # Show the path from the chosen folder, so files in subfolders can be told apart
        note = f"(from {plan.timestamp.source}" + (
            f", copy of {os.path.relpath(plan.duplicate_of, root)})" if plan.duplicate_of else ")")
        print("{:<40} -> {:<25} {}".format(plan.label(root), plan.new_label(), note))
    if not renames:
        print("  (none)")
    for plan in unchanged:
        print(f"Already named correctly: {plan.label(root)}")

    set_aside = [p for p in plans if p.action != ACTION_RENAME]
    if set_aside:
        print('Duplicates: ')
        for plan in set_aside:
            what = {ACTION_SKIP: 'left as it is',
                    ACTION_MOVE: f'moved to {DUPLICATES_FOLDER}/',
                    ACTION_DELETE: 'DELETED permanently'}[plan.action]
            print(f"  {plan.label(root):<40} {what}")
    print('')

    from_mtime = [p for p in renames if p.timestamp.source == SOURCE_MTIME]
    if from_mtime:
        print(f"{len(from_mtime)} file(s) used the modified time. " + MTIME_WARNING.split('. ', 1)[1])
        print('')

    if len(renames) > 1:
        oldest_timestamp = renames[0].timestamp.value
        newest_timestamp = renames[-1].timestamp.value
        print(f"Time range of files: {oldest_timestamp.strftime('%a %d %b %Y, %I:%M%p')} -> {newest_timestamp.strftime('%a %d %b %Y, %I:%M%p')}")

    changes = renames + [p for p in set_aside if p.action != ACTION_SKIP]
    if not changes:
        print("Nothing to change")
        return
    deleting = sum(p.action == ACTION_DELETE for p in changes)
    question = "Would you like to rename the files" + (f" and delete {deleting} duplicate(s)" if deleting else "")
    if ask(question + "? (y/n) ", 'yn', 'n') == 'y':
        # Each file gets its own line, with the progress kept below the last one
        progress = Progress('Renaming', len(changes))
        for plan in changes:
            progress.clear()
            apply_plan(plan, root)
            progress.step()
        progress.finish()


def main():

    parser = argparse.ArgumentParser(
        description='Rename photos and videos to YYYYMMDD_HHMMSS.ext using the date they were taken. '
                    'The date comes from the file\'s metadata, then a date in its filename, then its '
                    'modified time. You are shown a preview and asked before anything is renamed. '
                    'Names that are already taken get _1, _2... in the order the photos were taken, and '
                    'you are asked what to do with files that are exact duplicates. '
                    'The photo and video of a Live Photo always get the same name.',
        epilog='Supported types: ' + ', '.join(TIMESTAMP_FUNCTIONS) + ', and .aae edit files along with their photo. '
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
        if is_ignored_file(args.file):
            print(f"Not a photo or video, but a system file: {args.file}")
            return
        if is_companion_file(args.file):
            print(f"Not a photo or video, but a macOS companion file: {args.file}")
            return
        if is_edit_file(args.file):
            print(f"Edit files are renamed with their photo or video. Choose that file instead of {args.file}")
            return
        # If this is half of a Live Photo, the other half has to be renamed with it
        folder = os.path.dirname(args.file)
        stem = os.path.splitext(os.path.basename(args.file))[0].lower()
        try:
            siblings = [os.path.join(folder, n) for n in os.listdir(folder or '.') if not is_companion_file(n)]
            same_name = [f for f in siblings
                         if os.path.splitext(os.path.basename(f))[0].lower() == stem and is_supported(get_filetype(f))]
            # Use the name exactly as it is on disk, however it was typed
            args.file = next((f for f in same_name if os.path.samefile(f, args.file)), args.file)
            live_photos, unchecked = find_live_photos(same_name)
            if unchecked:
                print("Not renamed, because it could separate a Live Photo")
                return
            edits, _ = find_edit_files([f for f in siblings if is_edit_file(f)], same_name, live_photos)
            live_photos = {photo: video for photo, video in live_photos.items()
                           if any(os.path.samefile(args.file, f) for f in (photo, video))}
            timestamp = get_timestamp_of_media(args.file, args.shift)
            for photo, video in live_photos.items():
                print(f"Live Photo: {os.path.basename(photo)} + {os.path.basename(video)}")
                args.file = photo
                timestamp = live_photo_timestamp(get_timestamp_of_media(photo, args.shift),
                                                 get_timestamp_of_media(video, args.shift))
        except Exception as e:
            print(f"Could not read {args.file}: {e}")
            return
        if not timestamp:
            print(f"Could not get datetime of {args.file}")
            return
        print(f"Datetime is: {describe(timestamp)}")
        if timestamp.source == SOURCE_MTIME:
            print(MTIME_WARNING)
        review_and_rename([(args.file, timestamp)], attached_files(live_photos, edits), os.path.dirname(args.file) or '.')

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
        if media_lists.companion_files:
            print(f"Ignored macOS companion files (._*): {len(media_lists.companion_files)}")
        if args.shift:
            print(f"Shifting dates from metadata by {args.shift:+g} hours")

        live_photos, error = find_live_photos(media_lists.files_to_convert)
        print(f"Live Photos (photo + video): {len(live_photos)}")
        edits, lone_edits = find_edit_files(media_lists.edit_files, media_lists.files_to_convert, live_photos)
        if media_lists.edit_files:
            print(f"Edit files (.aae): {len(media_lists.edit_files)}")
        photo_of = {video: photo for photo, video in live_photos.items()}

        print("")
        timestamps: dict[str, MediaTimestamp] = {}
        unchecked = set(error)
        progress = Progress('Reading dates', len(media_lists.files_to_convert))
        for file in media_lists.files_to_convert:
            progress.step()
            if file in unchecked:
                continue
            try:
                timestamp = get_timestamp_of_media(file, args.shift)
            except Exception as e:
                progress.clear()
                print(f"Could not read {file}: {e}")
                timestamp = None
            if timestamp is None:
                error.append(file)
                continue
            timestamps[file] = timestamp
        progress.finish()

        entries: list[tuple[str, MediaTimestamp]] = []
        for file, timestamp in timestamps.items():
            partner = live_photos.get(file) or photo_of.get(file)
            if partner and partner not in timestamps:
                error.append(file)  # the other half couldn't be read, so keep them together
            elif file in live_photos:
                entries.append((file, live_photo_timestamp(timestamp, timestamps[partner])))
            elif file not in photo_of:
                entries.append((file, timestamp))

        print('Failed files: ')
        pprint(error)

        if lone_edits:
            print('Edit files left as they are, because no single photo or video matches: ')
            pprint(lone_edits)

        print('Unsupported filetypes: ')
        pprint(media_lists.unsupported_type)
        print('')

        review_and_rename(entries, attached_files(live_photos, edits), args.directory)

    else:
        parser.print_help()


if __name__ == "__main__":
    main()
