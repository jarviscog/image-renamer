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


def plan_renames(entries: list[tuple[str, MediaTimestamp]]) -> list[PlannedRename]:
    """Pick every file's final name before anything is renamed, so the preview is exact.

    Files are numbered in the order they were taken (fractions of a second included),
    so burst photos get _1, _2... in order. When two files have the same time, the one
    with the shorter name comes first: IMG_1.JPG is the original, IMG_1 copy.JPG the copy.
    """
    plans = [PlannedRename(old, timestamp) for old, timestamp in
             sorted(entries, key=lambda e: (e[1].value, len(os.path.basename(e[0])), e[0]))]

    # For each folder: lowercased file name -> the file that has it now, or will get it.
    # Lowercased because macOS and Windows treat IMG.JPG and img.jpg as the same name.
    names_by_folder: dict[str, dict[str, str]] = {}

    for plan in plans:
        folder = os.path.dirname(plan.old)
        if folder not in names_by_folder:
            names_by_folder[folder] = {n.lower(): os.path.join(folder, n) for n in os.listdir(folder or '.')}
        taken = names_by_folder[folder]

        base = timestamp_to_filename(plan.timestamp.value)
        ext = get_filetype(plan.old)
        n = 0
        while True:
            name = numbered_name(base, ext, n)
            holder = taken.get(name.lower())
            if holder is None or holder == plan.old:
                break
            if plan.duplicate_of is None and same_content(holder, plan.old):
                plan.duplicate_of = holder
            n += 1
        plan.new = os.path.join(folder, name)
        taken[name.lower()] = plan.old

    return plans


def free_path(folder: str, file_name: str) -> str:
    base, ext = os.path.splitext(file_name)
    n = 0
    while os.path.exists(path := os.path.join(folder, numbered_name(base, ext, n))):
        n += 1
    return path


def apply_plan(plan: PlannedRename, root: str):
    old = os.path.relpath(plan.old, root)
    try:
        if plan.action == ACTION_RENAME:
            if plan.new == plan.old:
                return
            # Never overwrite: only possible if the folder changed since the preview
            if os.path.exists(plan.new):
                print(f"Not renamed: {old}, because {os.path.relpath(plan.new, root)} now exists")
                return
            os.rename(plan.old, plan.new)
            print(f"Renamed: {old} -> {os.path.relpath(plan.new, root)}")
        elif plan.action == ACTION_MOVE:
            folder = os.path.join(os.path.dirname(plan.old), DUPLICATES_FOLDER)
            os.makedirs(folder, exist_ok=True)
            target = free_path(folder, os.path.basename(plan.old))
            os.rename(plan.old, target)
            print(f"Moved duplicate: {old} -> {os.path.relpath(target, root)}")
        elif plan.action == ACTION_DELETE:
            os.remove(plan.old)
            print(f"Deleted duplicate: {old}")
    except OSError as e:
        print(f"Failed: {old}: {e}")


# Folders a recursive scan never goes into: renaming files inside an Apple Photos
# library would break it, hidden folders (.git, .Trashes...) aren't photo folders,
# and _duplicates holds duplicates this tool moved aside.
SKIPPED_FOLDER_SUFFIXES = ('.photoslibrary',)


def should_skip_folder(name: str) -> bool:
    return (name.startswith('.') or name.lower().endswith(SKIPPED_FOLDER_SUFFIXES)
            or name == DUPLICATES_FOLDER)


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
        print(f"  {os.path.relpath(plan.old, root)}  is identical to  {os.path.relpath(plan.duplicate_of, root)}")
    print("What should happen to the duplicates?")
    for letter, (_, text) in DUPLICATE_CHOICES.items():
        print(f"  [{letter}] {text}")
    print("  [e] decide for each file")
    choice = ask("Choice [s/k/m/d/e] (default s): ", 'skmde', 's')

    for plan in duplicates:
        if choice == 'e':
            letter = ask(f"{os.path.relpath(plan.old, root)}: [s]kip, [k]eep, [m]ove or [d]elete? (default s): ",
                         'skmd', 's')
        else:
            letter = choice
        plan.action = DUPLICATE_CHOICES[letter][0]


def review_and_rename(entries: list[tuple[str, MediaTimestamp]], root: str):
    """Work out the new names, settle duplicates, show the preview, and rename after a yes."""
    if not entries:
        print("No files to convert")
        return

    plans = plan_renames(entries)
    duplicates = [p for p in plans if p.duplicate_of]
    if duplicates:
        ask_about_duplicates(duplicates, root)
        print('')
        # Skipped, moved and deleted duplicates free up their names, so number the rest again
        set_aside = [p for p in plans if p.action != ACTION_RENAME]
        kept = {p.old for p in plans if p.action == ACTION_RENAME}
        plans = plan_renames([e for e in entries if e[0] in kept]) + set_aside

    renames = [p for p in plans if p.action == ACTION_RENAME]
    unchanged = [p for p in renames if p.new == p.old]
    renames = [p for p in renames if p.new != p.old]

    print('Files to rename: ')
    for plan in renames:
        # Show the path from the chosen folder, so files in subfolders can be told apart
        note = f"(from {plan.timestamp.source}" + (
            f", copy of {os.path.relpath(plan.duplicate_of, root)})" if plan.duplicate_of else ")")
        print("{:<40} -> {:<25} {}".format(os.path.relpath(plan.old, root), os.path.basename(plan.new), note))
    if not renames:
        print("  (none)")
    for plan in unchanged:
        print(f"Already named correctly: {os.path.relpath(plan.old, root)}")

    set_aside = [p for p in plans if p.action != ACTION_RENAME]
    if set_aside:
        print('Duplicates: ')
        for plan in set_aside:
            what = {ACTION_SKIP: 'left as it is',
                    ACTION_MOVE: f'moved to {DUPLICATES_FOLDER}/',
                    ACTION_DELETE: 'DELETED permanently'}[plan.action]
            print(f"  {os.path.relpath(plan.old, root):<40} {what}")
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
        for plan in changes:
            apply_plan(plan, root)


def main():

    parser = argparse.ArgumentParser(
        description='Rename photos and videos to YYYYMMDD_HHMMSS.ext using the date they were taken. '
                    'The date comes from the file\'s metadata, then a date in its filename, then its '
                    'modified time. You are shown a preview and asked before anything is renamed. '
                    'Names that are already taken get _1, _2... in the order the photos were taken, and '
                    'you are asked what to do with files that are exact duplicates.',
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
        review_and_rename([(args.file, timestamp)], os.path.dirname(args.file) or '.')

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
        entries: list[tuple[str, MediaTimestamp]] = []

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
            entries.append((file, timestamp))

        print('Failed files: ')
        pprint(error)

        print('Unsupported filetypes: ')
        pprint(media_lists.unsupported_type)
        print('')

        review_and_rename(entries, args.directory)

    else:
        parser.print_help()


if __name__ == "__main__":
    main()
