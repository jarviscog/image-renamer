## About
Renames images according to the time created in their metadata
  
  Pass in a folder/file, and after confirming it will rename to follow this standard: YYYYMMDD_HHMMSS.heic

## Motivation

When exporting and backing up images from an iPhone, image filenames take the form IMG_XXXX.heic.
  
  This is annoying for a few reasons, so I wanted to convert them to follow the Android standard.

## Setup

Use Python 3.10 or newer. In a virtual environment, install the renamer's dependencies and check that it starts.

```
python -m pip install -r requirements.txt
python main.py --help
```

The standalone `find_duplicates.py` script only uses the standard library.

## Usage

```
python main.py -f path/to/IMG_1234.heic
python main.py -d path/to/folder
python main.py -d path/to/folder --shift 13
python main.py -d path/to/folder --recursive
```

`--recursive` (`-r`) also renames files in every subfolder. Each file stays in its own folder. Hidden folders, Apple Photos libraries (`.photoslibrary`) and `_duplicates` folders are skipped, and symlinked folders are not followed.

## Live Photos

iPhones export a Live Photo as a photo and a short video (`IMG_1234.HEIC` + `IMG_1234.MOV`). Both halves always get the same name, based on the photo's date, and are numbered, moved or deleted together. If one half can't be renamed, neither is.

- Two files are treated as a Live Photo when they have the same name, are in the same folder, and contain the same Apple content ID. This is the ID [Immich](https://immich.app) uses to link them, and renaming doesn't change it.
- A photo and video that share a name but not an ID are unrelated, so they get their own dates and never end up with the same name.
- Wait until an export has finished copying before renaming it. Otherwise a photo can be renamed before its video arrives.

## iPhone edit files (.aae)

An `.AAE` file lists the edits made to a photo or video. It is renamed, moved or deleted together with its photo: `IMG_1234.AAE` becomes `20240101_104001.aae`, and `IMG_O1234.AAE` becomes `20240101_104001_O.aae`. If no photo matches, or several unrelated files share its name, the edit file is left as it is and listed.

## Name clashes and duplicates

Every new name is worked out before the preview, so the preview shows exactly what will happen. Nothing is ever overwritten.

- When a name is already taken, the next number is added: `20231113_135055.jpg`, `20231113_135055_1.jpg`, `20231113_135055_2.jpg`...
- Photos taken in the same second (bursts) are numbered in the order they were taken, using the fractions of a second stored in their EXIF.
- If a file is byte-for-byte identical to a file that has, or will get, the same name, it's a duplicate. You're asked what to do with duplicates: leave them as they are, rename them too (numbered), move them into a `_duplicates` folder next to them, delete them, or decide for each file. When two copies have the same date, the one with the shorter name is treated as the original (`IMG_1.JPG` over `IMG_1 copy.JPG`).

Supported: jpg, jpeg, png, heic, heif, avif, webp, dng (raw), mp4, mov. The date is taken from the file's metadata, then from a date in its filename (e.g. `IMG_20230101_123045`, `PHOTO-2023-11-07-22-20-46`), then from the file's modified time. The preview shows which one was used for each file.

## Finding duplicate photos and videos

`find_duplicates.py` lists photos and videos that are exact copies of each other, even when their names are different. By default it only reports them. It needs no extra packages.

```
python find_duplicates.py -d path/to/folder
python find_duplicates.py -d path/to/folder --recursive
python find_duplicates.py -d path/to/folder --recursive --move
```

`--move` (`-m`) asks after the list, and only a `y` goes ahead. It then moves every copy except the likely original into a `_duplicates` folder next to that copy, so you can check them before deleting them yourself. Nothing is deleted or overwritten: a name already taken in `_duplicates` gets `_1`, `_2`... Because `_duplicates` folders are skipped, a later scan won't list the moved copies again.

- Files are compared byte for byte (SHA-256). A photo or video that was resized, re-saved, trimmed or converted to another format is not a duplicate.
- Only files that share a size are compared. Their first and last 64 KB are checked first, and only files that still match are read in full, so big folders and long videos are quick to scan, even on a network drive.
- `--recursive` (`-r`) also finds copies across subfolders. It skips the same folders as the renamer (hidden folders, `.photoslibrary`, `_duplicates`).
- In each set, the copy listed first is the likely original: the one with the oldest modified time, then the shortest name.
- Hard links and symlinks are not counted as copies, because they point at the same file.
- Hidden files are ignored, including the `._` files macOS creates next to each file on network and USB drives.

Photo types: jpg, jpeg, png, heic, heif, webp, dng, gif, bmp, tif, tiff.
Video types: mp4, mov, m4v, avi, mkv, webm, 3gp, mts, m2ts, wmv.

## Time zones

Timezones are really funny. I have used this tool to convert images from my DSLR while in Hong Kong, and the time in the metadata followed Canada.
  
  If the camera's clock was set to the wrong time zone, use `--shift <hours>` to correct the dates read from metadata (e.g. `--shift 13`, `--shift -5.5`). Dates from filenames and modified times are not shifted.

  Video dates come from the iPhone's `com.apple.quicktime.creationdate` (local time) when present; otherwise from the video's UTC creation time, converted to this computer's time zone.
