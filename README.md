## About
Renames images according to the time created in their metadata
  
  Pass in a folder/file, and after confirming it will rename to follow this standard: YYYYMMDD_HHMMSS.heic

## Motivation

When exporting and backing up images from an iPhone, image filenames take the form IMG_XXXX.heic.
  
  This is annoying for a few reasons, so I wanted to convert them to follow the Android standard.

## Usage

```
python main.py -f path/to/IMG_1234.heic
python main.py -d path/to/folder
python main.py -d path/to/folder --shift 13
python main.py -d path/to/folder --recursive
```

`--recursive` (`-r`) also renames files in every subfolder. Each file stays in its own folder. Hidden folders and Apple Photos libraries (`.photoslibrary`) are skipped, and symlinked folders are not followed.

Supported: jpg, jpeg, png, heic, webp, mp4, mov. The date is taken from the file's metadata, then from a date in its filename (e.g. `IMG_20230101_123045`, `PHOTO-2023-11-07-22-20-46`), then from the file's modified time. The preview shows which one was used for each file.

## Time zones

Timezones are really funny. I have used this tool to convert images from my DSLR while in Hong Kong, and the time in the metadata followed Canada.
  
  If the camera's clock was set to the wrong time zone, use `--shift <hours>` to correct the dates read from metadata (e.g. `--shift 13`, `--shift -5.5`). Dates from filenames and modified times are not shifted.

  Video dates come from the iPhone's `com.apple.quicktime.creationdate` (local time) when present; otherwise from the video's UTC creation time, converted to this computer's time zone.
