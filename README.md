# release-check

DistroKid-ready album release validator for **Quell**.

Given a folder of numbered WAV tracks plus one cover image, elease_check.py runs read-only fprobe / FFmpeg loudnorm checks and prints a prep sheet.

## Requirements

- Python 3.9+
- [FFmpeg](https://ffmpeg.org/) (fmpeg and fprobe on PATH)

## Usage

`ash
python release_check.py path/to/album_folder
`

### Expected folder layout

`
album_folder/
  01 Track Title.wav
  02 Another Song.wav
  cover.jpg          # or .png — exactly one
`

## What it checks

- WAV 16-bit PCM (flags 24-bit / float — convert before upload)
- Identical sample rate across tracks
- Per-track duration
- Integrated loudness (LUFS) and true peak via loudnorm
- Flags tracks > 1.5 dB from album median loudness
- Flags true peak above -0.3 dBFS
- Cover must be exactly 3000×3000 px

**Never modifies any file.**

## Fixed DistroKid fields

| Field | Value |
|-------|-------|
| Artist | Quell |
| Genre | Rock / Alternative |
| Songwriter | Samuel Watts |
| Explicit | No |

## License

MIT
