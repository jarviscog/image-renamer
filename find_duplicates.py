"""Find images in a folder that are exact copies of each other, whatever their names.

Two files count as duplicates when their bytes are identical. Files are first grouped
by size (files of different sizes can't be identical), and only files that share a
size are hashed, so large folders are scanned quickly. Nothing is moved or deleted:
the duplicates are only listed.
"""
import os
import sys
import hashlib
import argparse
from collections import defaultdict

IMAGE_EXTENSIONS = ('.jpg', '.jpeg', '.png', '.heic', '.heif', '.webp', '.dng',
                    '.gif', '.bmp', '.tif', '.tiff')

# Same folders main.py's recursive scan skips: hidden folders, Apple Photos
# libraries, and the _duplicates folder main.py moves duplicates into.
DUPLICATES_FOLDER = '_duplicates'
SKIPPED_FOLDER_SUFFIXES = ('.photoslibrary',)

CHUNK_SIZE = 1024 * 1024


def should_skip_folder(name: str) -> bool:
    return (name.startswith('.') or name.lower().endswith(SKIPPED_FOLDER_SUFFIXES)
            or name == DUPLICATES_FOLDER)


def is_image(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in IMAGE_EXTENSIONS


def find_images(dir_path: str, recursive: bool) -> list[str]:
    images = []
    # Symlinked folders are not followed, so a link can't cause a loop
    for root, dirs, files in os.walk(dir_path):
        if recursive:
            dirs[:] = sorted(d for d in dirs if not should_skip_folder(d))
        else:
            dirs.clear()
        for file in sorted(files):
            path = os.path.join(root, file)
            # A symlink isn't a copy, it points at the same file
            if is_image(path) and not os.path.islink(path):
                images.append(path)
    return images


def file_hash(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(CHUNK_SIZE), b''):
            digest.update(chunk)
    return digest.hexdigest()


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
    total = sum(len(g) for g in candidates)
    done = 0

    by_hash = defaultdict(list)
    for group in candidates:
        for path in group:
            done += 1
            if sys.stderr.isatty():
                print(f"\rComparing {done}/{total}...", end='', file=sys.stderr, flush=True)
            try:
                by_hash[file_hash(path)].append(path)
            except OSError:
                errors.append(path)
    if total and sys.stderr.isatty():
        print('\r' + ' ' * 40 + '\r', end='', file=sys.stderr)

    groups = [original_first(g) for g in by_hash.values() if len(g) > 1]
    groups.sort(key=lambda g: g[0])
    return groups, errors


def human_size(n: float) -> str:
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1024 or unit == 'GB':
            return f"{n:.0f} {unit}" if unit == 'B' else f"{n:.1f} {unit}"
        n /= 1024


def report(groups: list[list[str]], errors: list[str], scanned: int, root: str):
    print(f"Scanned {scanned} image(s)")
    if errors:
        print(f"Could not read {len(errors)} file(s):")
        for path in errors:
            print(f"  {os.path.relpath(path, root)}")

    if not groups:
        print("No duplicates found")
        return

    extra_copies = sum(len(g) - 1 for g in groups)
    wasted = sum(os.path.getsize(g[0]) * (len(g) - 1) for g in groups)
    print(f"Found {len(groups)} set(s) of identical images ({extra_copies} extra "
          f"cop{'y' if extra_copies == 1 else 'ies'}, {human_size(wasted)}):\n")
    for i, group in enumerate(groups, 1):
        print(f"[{i}] {human_size(os.path.getsize(group[0]))}")
        print(f"    {os.path.relpath(group[0], root)}  (likely original)")
        for path in group[1:]:
            print(f"    {os.path.relpath(path, root)}")
        print()


def main():
    parser = argparse.ArgumentParser(
        description='List images in a folder that are exact copies of each other, even when their '
                    'names are different. Files are compared byte for byte (by SHA-256), so an image '
                    'that was resized, re-saved or converted is not a duplicate. Nothing is changed.',
        epilog='Image types: ' + ', '.join(IMAGE_EXTENSIONS) + '. '
               'Examples: %(prog)s -d ~/Pictures/export | %(prog)s -d ~/Pictures -r')
    parser.add_argument('-d', '--directory', metavar='PATH', required=True,
                        help='folder to scan (subfolders are not included unless --recursive is given)')
    parser.add_argument('-r', '--recursive', action='store_true',
                        help='also scan every subfolder, all the way down, and find copies across '
                             'folders. Hidden folders, Apple Photos libraries (.photoslibrary) and '
                             f'{DUPLICATES_FOLDER} folders are skipped')
    args = parser.parse_args()

    if not os.path.isdir(args.directory):
        parser.error(f'not a folder: {args.directory}')

    images = find_images(args.directory, args.recursive)
    groups, errors = find_duplicates(images)
    report(groups, errors, len(images), args.directory)


if __name__ == "__main__":
    main()
