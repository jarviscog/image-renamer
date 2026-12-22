"""Find photos and videos in a folder that are exact copies of each other, whatever their names.

Two files count as duplicates when their bytes are identical. Files are first grouped
by size (files of different sizes can't be identical). Files that share a size have
their first and last few KB compared, and only files that still match are read in full
and hashed, so large folders and long videos are scanned quickly. Nothing is moved or
deleted unless --move is given and confirmed.
"""
import os
import sys
import hashlib
import argparse
from collections import defaultdict

IMAGE_EXTENSIONS = ('.jpg', '.jpeg', '.png', '.heic', '.heif', '.webp', '.dng',
                    '.gif', '.bmp', '.tif', '.tiff')
VIDEO_EXTENSIONS = ('.mp4', '.mov', '.m4v', '.avi', '.mkv', '.webm', '.3gp',
                    '.mts', '.m2ts', '.wmv')
MEDIA_EXTENSIONS = IMAGE_EXTENSIONS + VIDEO_EXTENSIONS

# Same folders main.py's recursive scan skips: hidden folders, Apple Photos
# libraries, and the _duplicates folder main.py moves duplicates into.
DUPLICATES_FOLDER = '_duplicates'
SKIPPED_FOLDER_SUFFIXES = ('.photoslibrary',)

CHUNK_SIZE = 1024 * 1024
# How much of the start and end of a file the quick check reads
QUICK_CHECK_SIZE = 64 * 1024


def should_skip_folder(name: str) -> bool:
    return (name.startswith('.') or name.lower().endswith(SKIPPED_FOLDER_SUFFIXES)
            or name == DUPLICATES_FOLDER)


def is_media(path: str) -> bool:
    name = os.path.basename(path)
    # Hidden files aren't photos. On network and USB drives macOS stores each file's
    # extra metadata (Finder tags, extended attributes) in a "._" file next to it:
    # ._IMG_1.jpg is a 4 KB metadata file, not an image, and many are identical.
    if name.startswith('.'):
        return False
    return os.path.splitext(name)[1].lower() in MEDIA_EXTENSIONS


def find_media(dir_path: str, recursive: bool) -> tuple[list[str], list[OSError]]:
    """Return the photos and videos found and the folders that couldn't be opened."""
    found = []
    unreadable = []
    # Symlinked folders are not followed, so a link can't cause a loop.
    # os.walk skips folders it can't open without saying so, so collect those errors.
    for root, dirs, files in os.walk(dir_path, onerror=unreadable.append):
        if recursive:
            dirs[:] = sorted(d for d in dirs if not should_skip_folder(d))
        else:
            dirs.clear()
        for file in sorted(files):
            path = os.path.join(root, file)
            # A symlink isn't a copy, it points at the same file
            if is_media(path) and not os.path.islink(path):
                found.append(path)
    return found, unreadable


PERMISSION_HINT = ("On macOS this usually means the app you're running this from (Terminal, iTerm, "
                   "PyCharm...) isn't allowed to read this drive. Allow it in System Settings > "
                   "Privacy & Security > Files & Folders (\"Network Volumes\" for a network drive, "
                   "\"Removable Volumes\" for a USB drive), or add it to Full Disk Access. "
                   "Then quit and reopen the app.")


def report_unreadable(unreadable: list[OSError], root: str):
    if not unreadable:
        return
    print(f"Could not open {len(unreadable)} folder(s), so they were not scanned:")
    for e in unreadable:
        print(f"  {os.path.relpath(e.filename, root) if e.filename else '?'}: {e.strerror or e}")
    if any(isinstance(e, PermissionError) for e in unreadable):
        print(PERMISSION_HINT)
    print()


def file_hash(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(CHUNK_SIZE), b''):
            digest.update(chunk)
    return digest.hexdigest()


def quick_hash(path: str, size: int) -> str:
    """Hash just the start and end of a file. Different results mean different files;
    the same result means the file has to be read in full to be sure."""
    digest = hashlib.sha256()
    with open(path, 'rb') as f:
        digest.update(f.read(QUICK_CHECK_SIZE))
        if size > 2 * QUICK_CHECK_SIZE:
            f.seek(size - QUICK_CHECK_SIZE)
            digest.update(f.read(QUICK_CHECK_SIZE))
    return digest.hexdigest()


class Progress:
    """A "Comparing 12/345..." line, only when someone is watching the terminal.
    Without a total it only counts: "Finding files 12..."."""
    def __init__(self, label: str, total: int | None = None):
        self.label, self.total, self.done = label, total, 0
        self.shown = total != 0 and sys.stderr.isatty()

    def step(self, count: int = 1):
        self.done += count
        if self.shown:
            of_total = '' if self.total is None else f"/{self.total}"
            print(f"\r{self.label} {self.done}{of_total}...", end='', file=sys.stderr, flush=True)

    def clear(self):
        """Remove the line, so something else can be printed. The next step shows it again."""
        if self.shown:
            print('\r' + ' ' * 60 + '\r', end='', file=sys.stderr, flush=True)

    def finish(self):
        self.clear()


def group_by(groups: list[list[str]], key, label: str, errors: list[str]) -> list[list[str]]:
    """Split every group by key(path), keeping only the parts with 2+ files."""
    progress = Progress(label, sum(len(g) for g in groups))
    result = []
    for group in groups:
        parts = defaultdict(list)
        for path in group:
            progress.step()
            try:
                parts[key(path)].append(path)
            except OSError:
                errors.append(path)
        result.extend(p for p in parts.values() if len(p) > 1)
    progress.finish()
    return result


def original_first(paths: list[str]) -> list[str]:
    """List the likely original first: the oldest modified time (copying usually
    gives the copy a newer one), then the shortest name, since Finder's Duplicate
    keeps the time (IMG_1.JPG before IMG_1 copy.JPG), then by path."""
    def key(p):
        try:
            mtime = int(os.path.getmtime(p))
        except OSError:
            mtime = 0
        return mtime, len(os.path.basename(p)), p
    return sorted(paths, key=key)


def find_duplicates(paths: list[str]) -> tuple[list[list[str]], list[str]]:
    """Return groups of identical files (each with 2+ files) and files that couldn't be read."""
    errors = []
    by_size = defaultdict(list)
    seen_inodes = set()
    for path in paths:
        try:
            stat = os.stat(path)
        except OSError:
            errors.append(path)
            continue
        # Hard links are the same file on disk, not copies of it
        inode = (stat.st_dev, stat.st_ino)
        if inode in seen_inodes:
            continue
        seen_inodes.add(inode)
        by_size[stat.st_size].append(path)

    candidates = [group for size, group in by_size.items() if len(group) > 1 and size > 0]
    # Most same-size files already differ in their first or last few KB, so only the
    # rest are read in full: this matters for videos, especially on a network drive
    candidates = group_by(candidates, lambda p: quick_hash(p, os.path.getsize(p)),
                          'Quick check', errors)
    candidates = group_by(candidates, file_hash, 'Comparing', errors)

    groups = [original_first(g) for g in candidates]
    groups.sort(key=lambda g: g[0])
    return groups, errors


def human_size(n: float) -> str:
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1024 or unit == 'GB':
            return f"{n:.0f} {unit}" if unit == 'B' else f"{n:.1f} {unit}"
        n /= 1024


def report(groups: list[list[str]], errors: list[str], scanned: int, root: str):
    print(f"Scanned {scanned} photo(s) and video(s)")
    if errors:
        print(f"Could not read {len(errors)} file(s):")
        for path in errors:
            print(f"  {os.path.relpath(path, root)}")

    if not groups:
        print("No duplicates found")
        return

    extra_copies = sum(len(g) - 1 for g in groups)
    wasted = sum(os.path.getsize(g[0]) * (len(g) - 1) for g in groups)
    print(f"Found {len(groups)} set(s) of identical files ({extra_copies} extra "
          f"cop{'y' if extra_copies == 1 else 'ies'}, {human_size(wasted)}):\n")
    for i, group in enumerate(groups, 1):
        print(f"[{i}] {human_size(os.path.getsize(group[0]))}")
        print(f"    {os.path.relpath(group[0], root)}  (likely original)")
        for path in group[1:]:
            print(f"    {os.path.relpath(path, root)}")
        print()


def free_path(folder: str, file_name: str) -> str:
    """A path in folder that doesn't exist yet: name.jpg, then name_1.jpg, name_2.jpg..."""
    base, ext = os.path.splitext(file_name)
    path = os.path.join(folder, file_name)
    n = 0
    while os.path.exists(path):
        n += 1
        path = os.path.join(folder, f"{base}_{n}{ext}")
    return path


def confirm(prompt: str) -> bool:
    """Only an explicit yes counts. Enter, or no input at all, is a no."""
    try:
        return input(prompt).strip().lower() in ('y', 'yes')
    except EOFError:
        print()
        return False


def move_duplicates(groups: list[list[str]], root: str):
    """Move every copy except the likely original into a _duplicates folder next to it."""
    extras = [(group[0], path) for group in groups for path in group[1:]]
    if not extras:
        return
    if not confirm(f"Move the {len(extras)} extra cop{'y' if len(extras) == 1 else 'ies'} "
                   f"(every file not marked as the likely original) into a "
                   f"\"{DUPLICATES_FOLDER}\" folder next to each one? [y/N]: "):
        print("Nothing was moved")
        return

    moved = 0
    for original, path in extras:
        rel = os.path.relpath(path, root)
        try:
            # Only possible if the folder changed since the scan
            if not os.path.exists(original) or os.path.getsize(path) != os.path.getsize(original):
                print(f"Not moved: {rel}, because it or its original changed since the scan")
                continue
            folder = os.path.join(os.path.dirname(path), DUPLICATES_FOLDER)
            os.makedirs(folder, exist_ok=True)
            target = free_path(folder, os.path.basename(path))
            os.rename(path, target)
            moved += 1
            print(f"Moved: {rel} -> {os.path.relpath(target, root)}")
        except OSError as e:
            print(f"Failed: {rel}: {e}")
    print(f"Moved {moved} of {len(extras)} file(s)")


def main():
    parser = argparse.ArgumentParser(
        description='List photos and videos in a folder that are exact copies of each other, even when their '
                    'names are different. Files are compared byte for byte (by SHA-256), so a photo or video '
                    'that was resized, re-saved or converted is not a duplicate. Nothing is changed.',
        epilog='Types: ' + ', '.join(MEDIA_EXTENSIONS) + '. '
               'Examples: %(prog)s -d ~/Pictures/export | %(prog)s -d ~/Pictures -r')
    parser.add_argument('-d', '--directory', metavar='PATH', required=True,
                        help='folder to scan (subfolders are not included unless --recursive is given)')
    parser.add_argument('-r', '--recursive', action='store_true',
                        help='also scan every subfolder, all the way down, and find copies across '
                             'folders. Hidden folders, Apple Photos libraries (.photoslibrary) and '
                             f'{DUPLICATES_FOLDER} folders are skipped')
    parser.add_argument('-m', '--move', action='store_true',
                        help=f'after listing the duplicates, ask, then move every copy except the likely '
                             f'original into a {DUPLICATES_FOLDER} folder next to it. Nothing is deleted '
                             f'or overwritten')
    args = parser.parse_args()

    if not os.path.isdir(args.directory):
        parser.error(f'not a folder: {args.directory}')

    files, unreadable = find_media(args.directory, args.recursive)
    report_unreadable(unreadable, args.directory)
    groups, errors = find_duplicates(files)
    report(groups, errors, len(files), args.directory)
    if args.move:
        move_duplicates(groups, args.directory)


if __name__ == "__main__":
    main()
