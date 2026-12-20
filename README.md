# Videos for the Audi A4 B9 MMI system

`audimux.py` converts the videos in `youtube` to files playable on the MMI, and stores them in `audi`.

## Setup

`audimux.py` needs the programs below, but no python packages. The ones needed by a command are checked when it starts.

| Program | Version | Used for |
|---|---|---|
| python3 | 3.9 or later | running the script |
| ffmpeg, ffprobe | 6.0 or later, with libx264 | converting the videos |
| rsgain | 3.4 or later | measuring the loudness |
| yt-dlp, deno | as new as possible | optional, only for the `download` command; yt-dlp needs deno for youtube |

### macOS

With [Homebrew](https://brew.sh):

    brew install ffmpeg rsgain yt-dlp

### Windows

Windows 10 or later, with [Scoop](https://scoop.sh). In PowerShell:

```powershell
# install Scoop, skip this if you have it
Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope CurrentUser
Invoke-RestMethod -Uri https://get.scoop.sh | Invoke-Expression

scoop install git
scoop bucket add extras
scoop install python ffmpeg yt-dlp deno extras/rsgain
```

- Start the script with `python`, e.g., `python audimux.py mux` instead of `./audimux.py mux`.
- If Chinese, Japanese or Korean names cause an error or are not shown correctly, run `$env:PYTHONUTF8=1` first.
- Windows does not allow `< > : " / \ | ? *` in file names. Replace them, e.g., with the full-width `：` and `？`.

### Linux

Debian 13, Ubuntu 24.04, or later:

```sh
sudo apt install python3 ffmpeg rsgain pipx
pipx ensurepath                             # then open a new terminal
pipx install "yt-dlp[default,deno]"         # newer than the one of apt, update it with "pipx upgrade yt-dlp"
```

Fedora (its own ffmpeg package has no libx264, so the one of [RPM Fusion](https://rpmfusion.org) is needed):

```sh
sudo dnf install https://mirrors.rpmfusion.org/free/fedora/rpmfusion-free-release-$(rpm -E %fedora).noarch.rpm
sudo dnf install --allowerasing ffmpeg
sudo dnf install python3 rsgain pipx
pipx ensurepath                             # then open a new terminal
pipx install "yt-dlp[default,deno]"
```

Arch Linux (rsgain is in the AUR, here installed with `yay`):

```sh
sudo pacman -S python ffmpeg yt-dlp deno
yay -S rsgain
```

Ubuntu 22.04 and Debian 12 are too old: their ffmpeg is older than 6.0.

### Check the installation

    ffmpeg -version
    rsgain --version
    ./audimux.py scan

`scan` changes nothing. If a program is missing, does not work, or ffmpeg is too old, the script says so and quits
before doing anything.

## File names

    source: youtube/歌手_曲名_專輯名(NNNN)_youtubeCode.<ext>
            youtube/artist_trackTitle_albumTitle(NNNN)_youtubeCode
            (singer_title_album(NNNN)_youtubeCode, NNNN = the year the song was published)
    audio:  raw_audio/<source name>.m4a or .opus
    output: audi/<source name>_XXXp.mp4                    (XXX = height of the output video)

For example:

    youtube/韋禮安 WeiBird_如果可以_電影「月老」主題曲(2021)_8MG--WuNW1Y.mp4
    raw_audio/韋禮安 WeiBird_如果可以_電影「月老」主題曲(2021)_8MG--WuNW1Y.m4a
    audi/韋禮安 WeiBird_如果可以_電影「月老」主題曲(2021)_8MG--WuNW1Y_406p.mp4

- Sources can be .mp4, .mkv or .webm.
- The singer, title and album become the artist, title and album tags of the output.
  The (NNNN) at the end of the album is removed from the album tag. Names without a year are also fine.
  No other tags are written, and those of the source are dropped.

## Directories

- `youtube` - the videos downloaded from youtube, and renamed. Never changed by the script.
- `downloads` - new videos from the `download` command, until you move them to `youtube`
- `raw_audio` - the audio extracted from `youtube`, with replaygain tags added
- `audi` - the output videos, to be copied to the car

**Keep the sources in `youtube`**: if a source is removed or renamed (other than its year, see below), its files in `raw_audio`
and `audi` are listed for deletion in the next run.

## Usage

1. Run `./audimux.py download 'youtube-URL'` to download a video to `downloads`.
2. Check its name, correct it as above, and move it to `youtube`.
3. Run `./audimux.py mux`. It will
    1. check names and tags, and ask before renaming files or updating tags
    2. scan `youtube` and show a summary
    3. ask before deleting files in `audi` and `raw_audio` that have no source in `youtube`
       (they are deleted permanently)
    4. ask before creating videos: extract audio, add replaygain tags, scale video and merge audio

The questions are independent, and the default answer is no. Finished videos are skipped,
so the script can be stopped and run again.

Commands (usage is shown if no command is given):

    ./audimux.py download URL...   download youtube videos to downloads, with a suggested name
    ./audimux.py list [DIR]   show video and audio info of the files in DIR (default: youtube)
    ./audimux.py loudness [PATH]   measure the loudness of files or directories (default: audi)
    ./audimux.py scan         only show what would be done, nothing is changed
    ./audimux.py mux          the entire pipeline, as described above
    ./audimux.py audio        only update the audio (loudness) of existing videos in audi (asks first)
    ./audimux.py check        warn about names in a wrong format, then rename files and update tags
                              to match the names in youtube (asks first)
    ./audimux.py delete       only delete files in audi and raw_audio that have no source (asks first)
    ./audimux.py rsgain       only add replaygain tags to files in raw_audio without them (asks first)

`download` accepts one or more links or 11-character codes. Put links in quotes, the shell treats `?` and `&` as special:

    ./audimux.py download 'https://www.youtube.com/watch?v=8MG--WuNW1Y'
    ./audimux.py download --quality 720 8MG--WuNW1Y     # at most 720p, the default is the highest available

- The suggested name ends with the youtube code. The singer and title are guessed from the title of the video, so
  always check them. If youtube does not provide the album or year, `albumTitle` or `(NNNN)` is used: replace it.
- Videos whose code is already in a name in `youtube` or `downloads` are skipped, use `--force` to download them again.
- Playlists are not downloaded. For a video in a playlist, only the video is.
- If downloading stops working, update yt-dlp first.
- Only download videos that you have the right to use.

This command is optional, and the only one that needs yt-dlp. Videos downloaded by any other tool work as well: name them
as described above, and place them in `youtube`.

`check` lists the names in `youtube` that are not in the format above: wrong number of parts, no valid
youtube code (11 characters, with or without []), `albumTitle` not replaced, no year, or a year not written as (NNNN).
These are only warnings, such videos are still converted. `scan` and `mux` only show the number of them.

To add, change or remove the year of a song, rename only the file in `youtube`, then run `check` or `mux`:

- the files in `raw_audio` and `audi` are renamed, and are not created again
- artist, title and album tags in `audi` are updated if they do not match the filename. This is done
  in place, do not interrupt it. If a video is damaged, create it again with `mux --force --only TEXT`.
- `delete` keeps the old files of a renamed song until `check` or `mux` has renamed them

Any other change of the name makes it a new song: it is created again, and the old files are listed for deletion.

`list` includes sub-directories, and accepts more than one DIR.

Options are placed after the command, see `./audimux.py COMMAND -h`:

    -y, --yes        mux, audio, check, rsgain: do not ask (deleting always asks)
    --only TEXT      scan, mux, audio, check, rsgain, loudness: only process files whose name contains TEXT (nothing is deleted)
    --force          scan, mux: convert again even if the output exists
                     rsgain: scan all files again, even if already tagged
                     download: download again even if the video exists
    --no-remove      scan, mux: keep files whose source is gone
    --quality HEIGHT download: at most this height, e.g., 720 (default: the highest available)
    --downloads DIR  download: where to put the files (default: downloads)
    --loudness LUFS  mux, audio: loudness of the output audio, closer to 0 is louder (default: -9)
    --no-limiter     mux, audio: do not lower short peaks, many songs then stay quieter
    --no-gain        scan, mux: do not adjust volume, rsgain is not needed
    --video DIR      download, scan, mux, check, delete: source dir (default: youtube)
    --out DIR        scan, mux, audio, check, delete: output dir (default: audi)
    --audio DIR      scan, mux, audio, check, delete, rsgain: audio dir (default: raw_audio)

`rsgain` only updates the tags in `raw_audio`. Videos already in `audi` keep their volume,
use `audio` to update it.

When using `mux` with another `--video` dir, add `--no-remove`. Otherwise everything that is not in that
dir is listed for deletion.

## Conversion settings

- Video: H.264 (yuv420p), at most 720x576, aspect ratio kept, width and height are even numbers
- Frame rate: 23.98 fps for all transcoded videos
- H.264 (yuv420p) videos already within 720x576 and 25 fps are copied without transcoding,
  and keep their frame rate
- Extracted audio: copied without re-encoding, AAC to .m4a and Opus to .opus.
  Other formats are reported and skipped.
- Output audio: AAC, volume adjusted as described below
- The limits, frame rate and default loudness and limiter settings are set at the top of `audimux.py`

### Replay gain (volume) and limiter

All songs are adjusted to the same loudness, **-9 LUFS** by default, with a limiter:

    ./audimux.py mux --loudness -12      # use another loudness for new videos
    ./audimux.py mux --no-limiter        # without the limiter
    ./audimux.py audio                   # update the audio of all existing videos, the video is not changed
    ./audimux.py audio --loudness -12    # the same, with another loudness

| LUFS | |
|---|---|
| -18 | replaygain standard, quiet |
| -14 | about the level of youtube and spotify |
| -9 | default, about the level of a pop radio station |

- A value closer to 0 is louder, +1 is 1 dB louder. Allowed: -30 to -5. Use the same value for all songs.
- `rsgain` measures each song and stores the result as tags in `raw_audio`. The tags always refer to
  -18 LUFS, the difference to the target is added later, so the songs need not be measured again.
- The gain is applied to the sound when encoding to AAC. No replaygain tags are written to `audi`.
- Limiter on (default): short peaks are lowered to -1 dBFS, so the rest of the song can be louder. A song is
  raised at most 5 dB more than its peaks allow, so very dynamic songs stay quieter than the target.
- Limiter off (`--no-limiter`): the volume of the whole song is changed by a fixed amount, and never so
  much that it clips. The sound is not changed, but many songs stay quieter than the target.
- `audio` always starts from `raw_audio`, so it can be repeated without losing quality.
- `--no-gain` (`mux` only) keeps the original volume.

`./audimux.py loudness` shows the result for each file, nothing is changed:

- LUFS: average loudness, closer to 0 is louder
- range: difference between soft and loud parts (LU), a smaller value sounds flatter
- peak: highest true peak (dBFS), a value above 0 may be distorted

## How it works: the ffmpeg commands

This is what `./audimux.py mux` runs for one song, here a 1920x1080, 24 fps source with AAC audio. The file
names are shortened to `in.mp4`, `in.m4a` and `out.mp4`. The commands can be run by hand to try the steps.

**1. Extract the audio** from `youtube` to `raw_audio`, without re-encoding (Opus audio is saved as `in.opus`):

```sh
ffmpeg -i in.mp4 -map 0:a:0 -c:a copy in.m4a
```

**2. Measure the loudness**, and store it as replaygain tags in the audio file:

```sh
rsgain custom -q -s i -l -18 in.m4a
ffprobe -v error -show_entries format_tags:stream_tags in.m4a    # show the tags
```

In this example: `REPLAYGAIN_TRACK_GAIN=-8.31 dB`, `REPLAYGAIN_TRACK_PEAK=1.000000`.

**3. Find the volume.** The tag refers to -18 LUFS, so for -9 LUFS the volume is -8.31 + (-9 - -18) = 0.69 dB.
The limiter also lowers the loudness a little, so the script measures the result, and raises the volume
until it is close to the target (at most 3 times, here 1.86 dB):

```sh
ffmpeg -hide_banner -nostats -i in.m4a -map 0:a:0 -af "volume=0.69dB,aresample=192000,alimiter=limit=0.8913:attack=5:release=50:level=false:latency=true,aresample=48000,ebur128=peak=true:framelog=quiet" -f null -
```

**4. Scale the video and merge the audio** to `audi`:

```sh
ffmpeg -i in.mp4 -i in.m4a -map 0:v:0 -map 1:a:0 \
    -vf "scale=720:405,pad=width=720:height=406:x=0:y=0:color=black" \
    -r:v 23.98 -c:v libx264 -pix_fmt yuv420p \
    -af "volume=1.86dB,aresample=192000,alimiter=limit=0.8913:attack=5:release=50:level=false:latency=true,aresample=48000" \
    -c:a aac \
    -map_metadata -1 -map_chapters -1 -fflags +bitexact \
    -metadata artist="韋禮安 WeiBird" -metadata title="如果可以" -metadata album="電影「月老」主題曲" \
    out.mp4
```

| Option | Why |
|---|---|
| `-map 0:v:0 -map 1:a:0` | video of the first file, audio of the second |
| `scale=720:405` | fit into 720x576 and keep the aspect ratio; no black bars are added to fill the screen |
| `pad=...height=406` | H.264 needs even numbers, so one black line is added; left out if not needed |
| `-r:v 23.98` | frame rate of all transcoded videos |
| `volume=1.86dB` | the volume found in step 3 |
| `alimiter=limit=0.8913` | lower the peaks to -1 dBFS (0.8913 = 10^(-1/20)); `level=false` stops ffmpeg from changing the volume by itself, `latency=true` keeps the sound in sync |
| `aresample=192000` ... `48000` | run the limiter at a high sample rate to also catch peaks between two samples, then return to the sample rate of the audio file |
| `-map_metadata -1` ... | drop all tags and chapters of the source, then write only artist, title and album |

Variations:

- H.264 (yuv420p) source within 720x576 and 25 fps: `-c:v copy` replaces the `-vf`, `-r:v`, `-c:v` and `-pix_fmt` options.
- `--no-limiter`: step 3 is skipped, and the filter is only `-af "volume=0.00dB"`. The volume is the smaller of 0.69 dB
  and what the peak allows (0 dB here, since the peak is already 1.0).
- `--no-gain`: steps 2 and 3 are skipped, and there is no `-af`.
- `./audimux.py audio` runs steps 3 and 4 with the existing video in `audi` as the first input, and `-c:v copy`.

The script writes to a temporary `.part` file and renames it when finished, so an interrupted run leaves no
broken video.
