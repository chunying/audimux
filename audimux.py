#!/usr/bin/env python3
# -*- coding: utf-8 -*-

###
### youtube/X.<ext> --(extract audio)--> raw_audio/X.m4a|opus
###                 --(scale video + merge audio)--> audi/X_<height>p.mp4
### files in raw_audio and audi are removed if X is no longer in youtube
###
### X = singer_title_album(NNNN)_youtubeCode, NNNN = the year the song was published
### requires: ffmpeg, ffprobe, rsgain (no python packages needed)
###

import argparse
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction

# limits of the MMI system, see audi.txt
MAX_W, MAX_H, MAX_FPS = 720, 576, 25

# Loudness of the output audio in LUFS, the default of "--loudness".
# - A value closer to 0 is louder, +1 is 1 dB louder: -18 is the replaygain standard (quiet),
#   -14 is about the level of youtube and spotify, -9 is about the level of a pop radio station.
# - Existing videos are not changed, use the "audio" command to update their audio.
TARGET_LUFS = -9

# Limiter, enabled by default, see "--no-limiter".
# - With the limiter, only the short peaks above LIMIT_DB are lowered, so the rest of the song can be
#   raised to the target. A song is raised at most MAX_LIMITING dB more than its peaks allow, to keep the
#   sound natural: very dynamic songs stay a bit quieter than the target.
# - Without the limiter, the volume of the whole song is changed by a fixed amount and is never raised
#   above its peak (no clipping). The louder the target, the more songs stay quieter than the target.
LIMIT_DB = -1           # highest peak in dBFS, below 0 to leave room for the aac encoder
MAX_LIMITING = 5        # a higher value is louder, but sounds flatter

MIN_LUFS, MAX_LUFS = -30, -5

# Loudness that the replaygain tags in raw_audio refer to (the replaygain 2.0 standard). The tags do not
# depend on TARGET_LUFS, the difference is added when muxing. Do not change: existing tags use this value.
TAG_LUFS = -18

OUT_FPS = 23.98         # frame rate of all transcoded videos

# the limiter and the loudness measurement use options that older versions do not have
MIN_FFMPEG = (6, 0)

VIDEO_EXTS = ('.mp4', '.mkv', '.webm')
AUDIO_EXTS = {'aac': '.m4a', 'opus': '.opus'}   # codec -> raw_audio extension

def run(cmd):
    r = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if r.returncode != 0:
        raise RuntimeError('{}\n{}'.format(cmd, r.stderr.decode('utf-8', 'replace')))
    return r.stdout

# return how to install (or reinstall) a program on this system
def install_hint(name, again=False):
    pkg = 'ffmpeg' if name == 'ffprobe' else name       # ffprobe is part of ffmpeg
    if sys.platform == 'darwin': return 'try "brew {} {}"'.format('reinstall' if again else 'install', pkg)
    if sys.platform == 'win32':
        if again: return f'try "scoop uninstall {pkg}", then "scoop install {SCOOP[pkg]}"'
        return f'try "scoop install {SCOOP[pkg]}"'
    return 'see "Setup" in README.md'                   # depends on the linux distribution

SCOOP = {'ffmpeg': 'ffmpeg', 'rsgain': 'extras/rsgain', 'yt-dlp': 'yt-dlp deno'}

# make sure the required binaries are installed and working, otherwise quit with a hint
def check_requirements(names):
    tools = [('ffmpeg', ['-hide_banner', '-encoders']),     # (binary, test args)
             ('ffprobe', ['-version']),
             ('rsgain', ['--version']),
             ('yt-dlp', ['--version'])]
    errors = []
    for name, args in tools:
        if name not in names: continue
        if shutil.which(name) is None:
            errors.append(f'{name}: not found, {install_hint(name)}')
            continue
        try:
            out = run([name] + args).decode('utf-8', 'replace')
            version = run([name, '-version']).decode('utf-8', 'replace') if name == 'ffmpeg' else ''
        except (RuntimeError, OSError):
            errors.append(f'{name}: installed but cannot be executed, {install_hint(name, True)}')
            continue
        if name != 'ffmpeg': continue
        # e.g., "ffmpeg version 6.1.1-3ubuntu5" or "n7.1"; development builds without a number are accepted
        m = re.match(r'ffmpeg version n?(\d+)\.(\d+)', version)
        if m and (int(m.group(1)), int(m.group(2))) < MIN_FFMPEG:
            errors.append('ffmpeg: version {}.{} is too old, {}.{} or later is needed, see "Setup" in README.md'.format(*m.groups(), *MIN_FFMPEG))
        if 'libx264' not in out:
            errors.append(f'ffmpeg: built without the libx264 encoder, {install_hint(name, True)}')
    if not errors: return
    print('requirement check failed:', file=sys.stderr)
    for e in errors: print('  -', e, file=sys.stderr)
    if 'ffmpeg' in names and any(e.startswith('rsgain') for e in errors):
        print('  (rsgain adjusts the volume; use --no-gain to run without it)', file=sys.stderr)
    sys.exit(2)

def probe(fn):
    return json.loads(run(['ffprobe', '-v', 'error', '-show_streams', '-show_format', '-of', 'json', fn]))

def find_stream(info, kind):
    for s in info['streams']:
        # an embedded cover image is also reported as a video stream
        if s['codec_type'] == kind and not s.get('disposition', {}).get('attached_pic'):
            return s
    raise RuntimeError(f'no {kind} stream found')

def getfps(vs):
    try:
        return float(Fraction(vs['avg_frame_rate']))
    except (ValueError, ZeroDivisionError):
        return 999.0    # unknown, force conversion

# return best audi (w, h, fps), keeping the aspect ratio; w and h may be odd.
# a video within the limits is returned as is, everything else uses OUT_FPS
def audiresolution(w, h, fps):
    if w <= MAX_W and h <= MAX_H: return (w, h, fps if fps <= MAX_FPS else OUT_FPS)
    nh = MAX_W * h // w
    if nh <= MAX_H: return (MAX_W, nh, OUT_FPS)
    return (MAX_H * w // h, MAX_H, OUT_FPS)

# return (ffmpeg video options, height of the output video)
def videoopts(vs):
    w, h = vs['width'], vs['height']
    fps = getfps(vs)
    nw, nh, nfps = audiresolution(w, h, fps)
    pw, ph = nw + nw % 2, nh + nh % 2   # h264 requires even numbers

    # vp9/av1 must never be copied: only h264 is playable
    if (pw, ph, nfps) == (w, h, fps) \
            and vs['codec_name'] == 'h264' and vs.get('pix_fmt') == 'yuv420p':
        return ['-c:v', 'copy'], h

    vf = []
    if (nw, nh) != (w, h): vf.append(f'scale={nw}:{nh}')
    if (pw, ph) != (nw, nh): vf.append(f'pad=width={pw}:height={ph}:x=0:y=0:color=black')
    opts = ['-vf', ','.join(vf)] if vf else []
    # also when only the codec changes: every transcoded video has the same frame rate
    return opts + ['-r:v', str(OUT_FPS), '-c:v', 'libx264', '-pix_fmt', 'yuv420p'], ph

# remove the year at the end: "album(2021)" -> "album"
def stripyear(album):
    return re.sub(r'(?<=\S)\s*\([0-9]{4}\)$', '', album)

# return the tags of a video as a dict
def stem2tags(stem):
    z = stem.split('_', 3)
    if len(z) > 2: z[2] = stripyear(z[2])
    return dict(zip(('artist', 'title', 'album'), z))

def fn2meta(stem):
    # only these tags: drop the tags and chapters of the source, and the encoder tag of ffmpeg
    r = ['-map_metadata', '-1', '-map_chapters', '-1', '-fflags', '+bitexact']
    for key, value in stem2tags(stem).items():
        r += ['-metadata', f'{key}={value}']
    return r

# write to a temporary name first, so an interrupted run leaves no broken output
def ffmpeg(args, outfn):
    base, ext = os.path.splitext(outfn)
    tmp = f'{base}.part{ext}'
    try:
        run(['ffmpeg', '-y', '-v', 'error'] + args + [tmp])
        os.replace(tmp, outfn)
    finally:
        if os.path.exists(tmp): os.remove(tmp)

# return (track gain in dB, peak as a ratio) from the replaygain tags, None if not tagged.
# the tags are read here since "volume=replaygain=track" of ffmpeg silently ignores those of opus files
def read_replaygain(audiofile):
    info = probe(audiofile)
    tags = dict(info['format'].get('tags', {}))
    tags.update(find_stream(info, 'audio').get('tags', {}))
    tags = {k.lower(): v for k, v in tags.items()}
    if 'replaygain_track_gain' not in tags: return None
    gain = float(tags['replaygain_track_gain'].split()[0])  # e.g., "-6.00 dB"
    return gain, float(tags.get('replaygain_track_peak', 1))

# measure a file, optionally after a filter; return (average loudness in LUFS, loudness range in LU, true peak in dBFS)
def measure(fn, af=None):
    af = (af + ',' if af else '') + 'ebur128=peak=true:framelog=quiet'
    r = subprocess.run(['ffmpeg', '-hide_banner', '-nostats', '-i', fn, '-map', '0:a:0', '-af', af, '-f', 'null', '-'],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    text = r.stderr.decode('utf-8', 'replace').rpartition('Summary:')[2]
    v = [re.search(rf'^\s*{k}:\s+(\S+)', text, re.M) for k in ('I', 'LRA', 'Peak')]
    if r.returncode != 0 or None in v: raise RuntimeError('cannot measure the audio')
    return tuple(float(m.group(1)) for m in v)

# return the ffmpeg audio filter that brings a file to the target loudness
def volume_filter(audiofile, target, limiter):
    rg = read_replaygain(audiofile)
    if rg is None: raise RuntimeError(f'{audiofile}: no replaygain tags')
    gain = rg[0] + target - TAG_LUFS
    headroom = -20 * math.log10(rg[1]) if rg[1] > 0 else 0      # how much it can be raised without clipping
    if not limiter: return f'volume={min(gain, headroom):.2f}dB'

    rate = find_stream(probe(audiofile), 'audio')['sample_rate']
    def af(g):
        # the limiter runs at a higher sample rate, to also catch the peaks between two samples
        return (f'volume={g:.2f}dB,aresample=192000,alimiter=limit={10 ** (LIMIT_DB / 20):.4f}'
                f':attack=5:release=50:level=false:latency=true,aresample={rate}')
    highest = headroom + LIMIT_DB + MAX_LIMITING
    gain = min(gain, highest)
    # lowering the peaks also lowers the loudness a bit: measure, and raise it again
    for _ in range(3):
        if gain <= headroom + LIMIT_DB or gain >= highest: break
        short = target - measure(audiofile, af(gain))[0]
        if short < 0.2: break
        gain = min(gain + short * 1.3, highest)
    return af(gain)

def scandir(folder):
    r = []
    for root, dirs, files in os.walk(folder):
        dirs.sort()
        r += [os.path.join(root, f) for f in sorted(files)
                if f.lower().endswith(VIDEO_EXTS) and not f.startswith('.')]
    return r

# check one source file, return a dict describing what has to be done (no changes are made)
def plan(f, opt):
    stem = os.path.splitext(os.path.basename(f))[0]
    job = {'src': f, 'stem': stem, 'error': None}
    try:
        info = probe(f)
        vs = find_stream(info, 'video')
        job['vopts'], height = videoopts(vs)
        job['desc'] = '{} {}x{} {:.4g}fps'.format(vs['codec_name'], vs['width'], vs['height'], getfps(vs))
        job['out'] = os.path.join(opt.out, f'{stem}_{height}p.mp4')
        job['exists'] = os.path.exists(job['out'])
        job['skip'] = job['exists'] and not opt.force
        if job['skip']: return job
        codec = find_stream(info, 'audio')['codec_name']
        if codec not in AUDIO_EXTS: raise RuntimeError(f'unsupported audio format: {codec}')
        job['audio'] = os.path.join(opt.audio, stem + AUDIO_EXTS[codec])
        job['extract'] = not os.path.exists(job['audio'])
        job['untagged'] = job['extract'] or read_replaygain(job['audio']) is None
    except (RuntimeError, ValueError) as e:
        job['error'] = str(e)
    return job

# the same name may be stored with different unicode forms (NFC/NFD)
def norm(name):
    return unicodedata.normalize('NFC', name)

# the name without (NNNN), used to find the files of a renamed source
def yearless(stem):
    z = norm(stem).split('_', 3)
    if len(z) > 2: z[2] = stripyear(z[2])
    return '_'.join(z)

# files in the audio and output dirs, as (dir, name of the source, rest of the filename)
def derived_files(opt):
    r = []
    for d, exts, suffix in ((opt.out, ('.mp4',), r'_[0-9]+p$'), (opt.audio, tuple(AUDIO_EXTS.values()), r'$')):
        if not os.path.isdir(d) or os.path.realpath(d) == os.path.realpath(opt.video): continue
        for f in sorted(os.listdir(d)):
            base, ext = os.path.splitext(f)
            if ext not in exts or f.startswith('.') or '.part.' in f: continue
            m = re.search(suffix, base)
            if m: r.append((d, base[:m.start()], m.group() + ext))
    return r

# return [(old path, new path)] of the files whose source got a new (NNNN), or had it changed or removed
def find_renames(opt):
    stems = {}      # normalized name -> name
    for f in scandir(opt.video):
        stem = os.path.splitext(os.path.basename(f))[0]
        stems[norm(stem)] = stem
    sources = {}
    for n, stem in stems.items(): sources.setdefault(yearless(n), []).append(stem)
    r = {}
    for d, stem, rest in derived_files(opt):
        new = sources.get(yearless(stem), [])
        # more than one candidate: cannot tell which one it belongs to
        if norm(stem) in stems or len(new) != 1 or (opt.only and opt.only not in new[0]): continue
        target = os.path.join(d, new[0] + rest)
        if not os.path.exists(target): r.setdefault(target, []).append(os.path.join(d, stem + rest))
    return [(old[0], new) for new, old in r.items() if len(old) == 1]

# return ([(file, {tag: (old, new)})], [(file, error)]) of the output videos whose tags do not match the source name
def find_tag_updates(opt, renames):
    stems = {norm(os.path.splitext(os.path.basename(f))[0]) for f in scandir(opt.video)}
    renamed = dict(renames)
    jobs = []
    for d, stem, rest in derived_files(opt):
        if d != opt.out: continue
        f = os.path.join(d, stem + rest)
        if f in renamed: stem = os.path.basename(renamed[f])[:-len(rest)]
        if norm(stem) in stems and not (opt.only and opt.only not in stem): jobs.append((f, stem))

    def compare(job):
        f, stem = job
        try:
            tags = {k.lower(): v for k, v in probe(f)['format'].get('tags', {}).items()}
        except (RuntimeError, ValueError) as e:
            return f, None, str(e)
        return f, {k: (tags.get(k, ''), norm(v)) for k, v in stem2tags(stem).items() if norm(tags.get(k, '')) != norm(v)}, None
    with ThreadPoolExecutor(6) as ex:
        r = list(ex.map(compare, jobs))
    return [(f, diff) for f, diff, _ in r if diff], [(f, e) for f, _, e in r if e]

MP4_TAGS = {'artist': b'\xa9ART', 'title': b'\xa9nam', 'album': b'\xa9alb'}

# buf is a whole mp4 box, return it with the text of the box at the given path replaced
def mp4_replace(buf, path, text):
    if len(path) == 0: return struct.pack('>I', 16 + len(text)) + buf[4:16] + text  # "data": type, locale, text
    skip = 12 if buf[4:8] == b'meta' else 8     # "meta" has 4 more bytes of version and flags
    out, pos, found = [buf[4:skip]], skip, 0
    while pos < len(buf):
        size, name = struct.unpack('>I4s', buf[pos:pos+8])
        if size < 8 or pos + size > len(buf): raise RuntimeError('unexpected mp4 structure')
        box = buf[pos:pos+size]
        if name == path[0]:
            box = mp4_replace(box, path[1:], text)
            found += 1
        out.append(box)
        pos += size
    if found != 1: raise RuntimeError('tag not found, create the video again with "mux --force --only"')
    body = b''.join(out)
    return struct.pack('>I', 4 + len(body)) + body

# change tags in place: ffmpeg puts the "moov" box with the tags at the end of the file,
# so only that small part is written again, and the video and audio data are not touched
def update_tags(fn, tags):
    with open(fn, 'r+b') as f:
        end = f.seek(0, os.SEEK_END)
        pos = 0
        while True:
            f.seek(pos)
            head = f.read(16)
            if len(head) < 8: raise RuntimeError('no moov box found')
            size, name = struct.unpack('>I4s', head[:8])
            if size == 1: size = struct.unpack('>Q', head[8:16])[0]
            if name == b'moov': break
            if size < 8: raise RuntimeError('unexpected mp4 structure')
            pos += size
        if pos + size != end: raise RuntimeError('tags are not at the end of the file, create the video again with "mux --force --only"')
        f.seek(pos)
        old = new = f.read()
        for k, v in tags.items():
            new = mp4_replace(new, [b'udta', b'meta', b'ilst', MP4_TAGS[k], b'data'], v.encode('utf-8'))
        try:
            f.seek(pos); f.write(new); f.truncate(); f.flush()
        except BaseException:
            f.seek(pos); f.write(old); f.truncate(); f.flush()
            raise

# return files in the audio and output dirs whose source is no longer in the video dir
def find_orphans(opt):
    if opt.no_remove or opt.only: return []
    if not scandir(opt.video):  # not mounted? wrong dir? never remove everything
        print(f'*** no video found in {opt.video}, nothing will be removed')
        return []
    # any file counts as a source here, even if its format is not supported
    stems = {norm(os.path.splitext(f)[0]) for _, _, files in os.walk(opt.video) for f in files}
    renamed = {old for old, _ in find_renames(opt)}
    orphans = [os.path.join(d, stem + rest) for d, stem, rest in derived_files(opt) if norm(stem) not in stems]
    kept = [f for f in orphans if f in renamed]
    if kept: print(f'*** {len(kept)} files belong to renamed videos and are not deleted, use the "check" command to rename them')
    return [f for f in orphans if f not in renamed]

# print what is going to be changed
def summary(plans, orphans, opt):
    todo = [j for j in plans if not j['error'] and not j['skip']]
    bad = [j for j in plans if j['error']]
    copy = [j for j in todo if 'copy' in j['vopts']]
    extract = [j for j in todo if j['extract']]
    untagged = [j for j in todo if j['untagged']]
    overwrite = [j for j in todo if j['exists']]

    for j in todo:
        act = 'copy video' if 'copy' in j['vopts'] else 'transcode'
        if j['extract']: act = 'extract audio + ' + act
        if j['exists']: act += ', OVERWRITE'
        print(f"{j['src']} ({j['desc']})\n    -> {j['out']} [{act}]")
    for j in bad: print(f"*** CANNOT PROCESS {j['src']}: {j['error']}")

    print()
    print(f'=== Summary: {len(plans)} videos in {opt.video}')
    print(f'  already done (skipped)  : {len(plans) - len(todo) - len(bad)}')
    print(f'  to create in {opt.out}: {len(todo)} ({len(todo) - len(copy)} transcode, {len(copy)} copy video as is)')
    if overwrite: print(f'  existing files to be OVERWRITTEN: {len(overwrite)}')
    print(f'  audio to extract to {opt.audio}: {len(extract)}')
    if not opt.no_gain: print(f'  audio to be tagged by rsgain: {len(untagged)}')
    if bad: print(f'  cannot be processed     : {len(bad)}')

    for d in (opt.out, opt.audio):
        n = len([f for f in orphans if os.path.dirname(f) == d])
        if n: print(f'  files to be REMOVED from {d} (source not found): {n}')
    print()
    return todo, bad

def confirm(question):
    try:
        return input(f'{question} [y/N] ').strip().lower() in ('y', 'yes')
    except (EOFError, KeyboardInterrupt):
        print()
        return False

def add_gain(audiofile):
    # one by one: "rsgain easy" skips the whole folder if any file in it is broken
    print(f'[rsgain] {audiofile}', flush=True)
    run(['rsgain', 'custom', '-q', '-s', 'i', '-l', str(TAG_LUFS), audiofile])

def print_orphans(orphans, opt):
    print(f'source not found in {opt.video}:')
    for f in orphans: print(f'  {f}')

# ask and remove files without source, return (number of removed files, failed files)
def remove_orphans(orphans, opt):
    removed, failed = 0, []
    print_orphans(orphans, opt)
    # always ask, even with -y: the files cannot be recovered
    if not confirm(f'PERMANENTLY DELETE these {len(orphans)} files?'):
        print('nothing is removed.')
        return removed, failed
    for f in orphans:
        print(f'[remove] {f}', flush=True)
        try:
            os.remove(f)
            removed += 1
        except OSError as e:
            print(f'*** FAILED {f}: {e}')
            failed.append(f)
    return removed, failed

# scan the sources and show a summary, return (files to create, bad files, files to remove)
def scan(opt):
    files = [f for f in scandir(opt.video) if not opt.only or opt.only in os.path.basename(f)]
    print(f'scanning {len(files)} videos in {opt.video} ...', flush=True)
    with ThreadPoolExecutor(6) as ex:
        plans = list(ex.map(lambda f: plan(f, opt), files))
    orphans = find_orphans(opt)
    todo, bad = summary(plans, orphans, opt)
    return todo, bad, orphans

# a youtube code has 11 characters, yt-dlp puts it in []
YT_CODE = r'(\[[A-Za-z0-9_-]{11}\]|[A-Za-z0-9_-]{11})'

ALBUM = 'albumTitle'    # used by "download" if the album is unknown, to be replaced by the user

# return the problems of a source name, the format is singer_title_album(NNNN)_youtubeCode
def name_problems(stem):
    z = norm(stem).split('_', 3)    # the code may contain "_"
    r = []
    if len(z) < 4: r.append('less than 4 parts separated by "_"')
    if any(x.strip() == '' for x in z): r.append('empty singer, title, album or code')
    if len(z) == 4 and not re.fullmatch(YT_CODE, z[3]):
        if re.search('_' + YT_CODE + '$', z[3]): r.append('more than 4 parts separated by "_"')
        else: r.append('no valid youtube code (11 characters) at the end')
    if len(z) > 2:
        if z[2].startswith(ALBUM): r.append(f'"{ALBUM}" not replaced by the album')
        if re.search(r'\S\s+\([0-9]{4}\)$', z[2]): r.append('space before (NNNN)')
        elif re.search(r'\D(19|20)[0-9]{2}$', z[2]): r.append('year without parentheses, should be (NNNN)')
        elif not re.search(r'\S\([0-9]{4}\)$', z[2]): r.append('no year (NNNN) after the album')
    return r

# warn about source names not in the expected format, they are still converted
def check_names(opt, details):
    problems = {}
    files = [f for f in scandir(opt.video) if not opt.only or opt.only in os.path.basename(f)]
    bad = set()
    for f in files:
        for p in name_problems(os.path.splitext(os.path.basename(f))[0]):
            problems.setdefault(p, []).append(f)
            bad.add(f)
    if not bad: return
    if details:
        for p, names in problems.items():
            print(f'WARNING: {p}: {len(names)} files')
            for f in names: print(f'    {f}')
        print()
    print(f'WARNING: {len(bad)} of {len(files)} names in {opt.video} are not in the format singer_title_album(NNNN)_youtubeCode')
    if details:
        for p, names in problems.items(): print(f'  {len(names):4d}  {p}')
    else:
        print('  use the "check" command to list them')
    print()

# find and show files to be renamed and tags to be updated
def check(opt, details=False):
    check_names(opt, details)
    print(f'checking names and tags in {opt.audio} and {opt.out} ...', flush=True)
    renames = find_renames(opt)
    updates, bad = find_tag_updates(opt, renames)
    for old, new in renames: print(f'{old}\n    -> {new} [rename]')
    for f, diff in updates:
        print(f'{f}')
        for k, (old, new) in diff.items(): print(f'    {k}: "{old}" -> "{new}" [update tag]')
    for f, e in bad: print(f'*** CANNOT CHECK {f}: {e}')
    print(f'{len(renames)} files to rename, {len(updates)} files with tags to update\n')
    return renames, updates, [f for f, _ in bad]

# check, ask, and apply the changes; return the list of failed files
def check_and_fix(opt, details=False):
    renames, updates, failed = check(opt, details)
    if not renames and not updates: return failed
    if not opt.yes and not confirm(f'Rename {len(renames)} files and update tags of {len(updates)} files?'):
        print('no file is renamed or updated.\n')
        return failed
    done = 0
    # tags first, the list has the old filenames
    for f, diff in updates:
        print(f'[tag] {f}', flush=True)
        try:
            update_tags(f, {k: new for k, (_, new) in diff.items()})
            done += 1
        except (RuntimeError, OSError) as e:
            print(f'*** FAILED {f}: {e}')
            failed.append(f)
    n = 0
    for old, new in renames:
        print(f'[rename] {new}', flush=True)
        try:
            if os.path.exists(new): raise OSError('file exists')
            os.rename(old, new)
            n += 1
        except OSError as e:
            print(f'*** FAILED {old}: {e}')
            failed.append(old)
    print(f'# {n} renamed, {done} updated, {len(failed)} failed\n')
    return failed

### commands, return the list of failed files

def cmd_check(opt):
    return check_and_fix(opt, details=True)

def cmd_scan(opt):
    renames, _, failed = check(opt)
    if renames: print('NOTE: "mux" renames these files first, the videos are then not created again as shown below\n')
    todo, bad, orphans = scan(opt)
    if orphans: print_orphans(orphans, opt)
    return failed + bad

# return (all files in the given files and directories, including sub-directories, names not found)
def find_files(paths):
    files, missing = [], []
    for p in paths:
        if os.path.isfile(p):
            files.append(p)
        elif os.path.isdir(p):
            for root, dirs, names in os.walk(p):
                dirs.sort()
                files += [os.path.join(root, f) for f in sorted(names)
                            if not f.startswith('.') and not os.path.islink(os.path.join(root, f))]
        else:
            print(f'*** {p}: no such file or directory')
            missing.append(p)
    return files, missing

# show the loudness of the files, nothing is changed
def cmd_loudness(opt):
    files, failed = find_files(opt.paths)
    exts = VIDEO_EXTS + tuple(AUDIO_EXTS.values())
    files = [f for f in files if f.lower().endswith(exts) and (not opt.only or opt.only in os.path.basename(f))]
    print(f'measuring {len(files)} files ...\n', flush=True)

    def job(f):
        try:
            return measure(f)
        except (RuntimeError, ValueError) as e:
            return str(e)
    print('  LUFS   range    peak')
    values = []
    with ThreadPoolExecutor(6) as ex:
        for f, v in zip(files, ex.map(job, files)):
            if isinstance(v, str):
                print(f'*** FAILED {f}: {v}')
                failed.append(f)
                continue
            print('{:6.1f}  {:6.1f}  {:6.1f}  {}'.format(*v, f), flush=True)
            values.append(v[0])
    if values:
        values.sort()
        print(f'\n# {len(values)} files measured, loudness: median {values[len(values) // 2]:.1f}, '
              f'quietest {values[0]:.1f}, loudest {values[-1]:.1f} LUFS')
    print('# LUFS: average loudness, closer to 0 is louder; range: difference between soft and loud parts in LU;')
    print('# peak: highest true peak in dBFS, above 0 may be distorted')
    return failed

# show video and audio info of all media files, including those in sub-directories
def cmd_list(opt):
    files, failed = find_files(opt.dirs)

    def describe(f):
        try:
            streams = probe(f).get('streams', [])
        except (RuntimeError, ValueError):
            return None
        r = []
        for s in streams:
            meta = ''
            if s['codec_type'] == 'audio':
                meta = '{}@{}Hz'.format(s.get('channels'), s.get('sample_rate'))
            elif s['codec_type'] == 'video':
                meta = '{}x{} ({})'.format(s.get('width'), s.get('height'), s.get('pix_fmt'))
                if getfps(s) < 999: meta += ' {:.4g}fps'.format(getfps(s))
            r.append('{} [{}]: {}'.format(s['index'], s.get('codec_name', 'unknown'), meta))
        return '; '.join(r) or None

    n = 0
    with ThreadPoolExecutor(6) as ex:
        for f, desc in zip(files, ex.map(describe, files)):
            print(desc or '*** not a media file:', f)
            if desc: n += 1
    print(f'# {n} files checked.')
    return failed

def cmd_delete(opt):
    orphans = find_orphans(opt)
    if not orphans:
        print('nothing to delete.')
        return []
    removed, failed = remove_orphans(orphans, opt)
    print(f'# {removed} removed, {len(failed)} failed')
    return failed

def cmd_rsgain(opt):
    if not os.path.isdir(opt.audio): sys.exit(f'{opt.audio}: no such directory')
    files = [os.path.join(opt.audio, f) for f in sorted(os.listdir(opt.audio))
                if f.endswith(tuple(AUDIO_EXTS.values())) and not f.startswith('.') and '.part.' not in f
                    and (not opt.only or opt.only in f)]
    print(f'checking {len(files)} audio files in {opt.audio} ...', flush=True)

    def check(f):
        try:
            return f, opt.force or read_replaygain(f) is None, None
        except (RuntimeError, ValueError) as e:
            return f, False, str(e)
    with ThreadPoolExecutor(6) as ex:
        r = list(ex.map(check, files))

    todo = [f for f, need, _ in r if need]
    failed = [f for f, _, err in r if err]
    for f, _, err in r:
        if err: print(f'*** CANNOT PROCESS {f}: {err}')
    for f in todo: print(f'  {f}')
    print(f'{len(todo)} files to scan, {len(files) - len(todo) - len(failed)} already tagged, {len(failed)} cannot be processed')
    if not todo: return failed
    if not opt.yes and not confirm(f'Update the replaygain tags of {len(todo)} files?'):
        print('no file is updated.')
        return failed
    done = 0
    for f in todo:
        try:
            add_gain(f)
            if read_replaygain(f) is None: raise RuntimeError('no replaygain tags after scanning')
            done += 1
        except (RuntimeError, ValueError) as e:
            print(f'*** FAILED {f}: {e}')
            failed.append(f)
    print(f'# {done} updated, {len(failed)} failed')
    return failed

def print_loudness(opt):
    print(f"loudness of the output audio: {opt.loudness:g} LUFS, limiter {'on' if opt.limiter else 'off'}")

# update the audio of existing output videos from the audio dir, the video is copied as is
def cmd_audio(opt):
    audio, jobs, failed = {}, [], []
    files = derived_files(opt)
    for d, stem, rest in files:
        if d == opt.audio: audio[norm(stem)] = os.path.join(d, stem + rest)
    for d, stem, rest in files:
        if d != opt.out or (opt.only and opt.only not in stem): continue
        out = os.path.join(d, stem + rest)
        if norm(stem) in audio:
            jobs.append((out, stem, audio[norm(stem)]))
        else:
            print(f'*** {out}: no audio file in {opt.audio}')
            failed.append(out)
    print_loudness(opt)
    if not jobs:
        print('nothing to do.')
        return failed
    if not opt.yes and not confirm(f'Update the audio of {len(jobs)} videos in {opt.out}?'):
        print('nothing is changed.')
        return failed

    def update(job):
        out, stem, afile = job
        try:
            ffmpeg(['-i', out, '-i', afile, '-map', '0:v:0', '-map', '1:a:0', '-c:v', 'copy',
                    '-af', volume_filter(afile, opt.loudness, opt.limiter), '-c:a', 'aac'] + fn2meta(stem), out)
        except (RuntimeError, ValueError, OSError) as e:
            return str(e)
    done = 0
    with ThreadPoolExecutor(6) as ex:
        for i, (job, err) in enumerate(zip(jobs, ex.map(update, jobs)), 1):
            if err:
                print(f'*** FAILED {job[0]}: {err}', flush=True)
                failed.append(job[0])
            else:
                print(f'[{i}/{len(jobs)}] {job[0]}', flush=True)
                done += 1
    print(f'# {done} updated, {len(failed)} failed')
    return failed

def cmd_mux(opt):
    # step 0: rename files and update tags if the source was renamed
    failed = check_and_fix(opt)

    # step 1: scan
    todo, bad, orphans = scan(opt)
    failed += [j['src'] for j in bad]
    if not todo and not orphans:
        print('nothing to do.')
        return failed

    # step 2: remove files without source from both the output and audio dirs
    removed = 0
    if orphans:
        removed, f = remove_orphans(orphans, opt)
        failed += f
        print()

    if todo and not opt.no_gain: print_loudness(opt)
    if todo and not opt.yes and not confirm(f'Create {len(todo)} videos?'):
        print('no video is created.')
        todo = []

    # step 3: extract audio, and add the volume information used in step 4
    ready = []
    os.makedirs(opt.audio, exist_ok=True)
    os.makedirs(opt.out, exist_ok=True)
    for j in todo:
        try:
            if j['extract']:
                print(f"[extract] {j['audio']}", flush=True)
                ffmpeg(['-i', j['src'], '-map', '0:a:0', '-c:a', 'copy'], j['audio'])
            if j['untagged'] and not opt.no_gain:
                add_gain(j['audio'])
            ready.append(j)
        except RuntimeError as e:
            print(f"*** FAILED {j['src']}: {e}")
            failed.append(j['src'])

    # step 4: scale video and merge audio
    done = 0
    for i, j in enumerate(ready, 1):
        print(f"[{i}/{len(ready)}] {j['out']}", flush=True)
        try:
            af = [] if opt.no_gain else ['-af', volume_filter(j['audio'], opt.loudness, opt.limiter)]
            ffmpeg(['-i', j['src'], '-i', j['audio'], '-map', '0:v:0', '-map', '1:a:0'] + j['vopts']
                   + af + ['-c:a', 'aac'] + fn2meta(j['stem']), j['out'])
            done += 1
        except RuntimeError as e:
            print(f"*** FAILED {j['src']}: {e}")
            failed.append(j['src'])

    print(f'# {done} created, {removed} removed, {len(failed)} failed')
    return failed

# return a part of a filename: no "_", and no characters that are not allowed on windows or FAT
def clean(text):
    text = norm(text).translate(str.maketrans('_<>:"/\\|?*', ' ＜＞：＂／＼｜？＊'))
    text = ''.join(c for c in text if unicodedata.category(c) != 'Cc')
    return re.sub(r'\s+', ' ', text).strip(' .')

# shorten a string to at most n bytes in utf-8
def shorten(text, n):
    return text.encode('utf-8')[:n].decode('utf-8', 'ignore').strip()

# suggest a source name singer_title_album(NNNN)_youtubeCode from the information of yt-dlp.
# most music videos have no singer, title and album fields, so these are guessed from the video title
def suggest_name(info):
    artist = ', '.join(info.get('artists') or []) or info.get('artist')
    title = info.get('track')
    if not (artist and title):
        text = info.get('title') or ''
        # remove, e.g., "(Official Music Video)", "[MV]" and "Official Video"
        text = re.sub(r'[(\[【（][^()\[\]【】（）]*(official|\bMV\b|官方|lyric)[^()\[\]【】（）]*[)\]】）]', ' ', text, flags=re.I)
        text = re.sub(r'\bofficial\s+(music\s+)?(video|MV)\b', ' ', text, flags=re.I).strip()
        m = re.match(r'(.+?)\s*[《「](.+?)[》」]', text) or re.match(r'(.+?)\s+[-–—]\s+(.+)', text)
        channel = re.sub(r' - Topic$', '', info.get('channel') or info.get('uploader') or '')
        artist, title = m.groups() if m else (artist or channel, title or text)
    year = str(info.get('release_year') or '')
    parts = [shorten(clean(x or ''), n) or 'unknown' for x, n in ((artist, 60), (title, 100), (info.get('album') or ALBUM, 50))]
    return '{}_{}_{}({})_{}'.format(*parts, year if re.fullmatch('[0-9]{4}', year) else 'NNNN', info['id'])

# return the videos whose name contains a youtube code
def find_code(code, folders):
    r = []
    for d in folders:
        if not os.path.isdir(d): continue
        for f in scandir(d):
            stem = os.path.splitext(os.path.basename(f))[0]
            if stem.endswith(('_' + code, f'[{code}]')): r.append(f)
    return r

# download videos by yt-dlp, the names have to be checked by the user before moving them to the video dir
def cmd_download(opt):
    done, skipped, failed = [], 0, []
    # best quality, but only the audio formats that can be put in raw_audio
    select = ['-f', 'bv+ba[acodec~="^(opus|mp4a)"]/b']
    if opt.quality: select += ['-S', f'res:{opt.quality}']
    os.makedirs(opt.downloads, exist_ok=True)
    for url in opt.urls:
        if re.fullmatch('[A-Za-z0-9_-]{11}', url): url = 'https://www.youtube.com/watch?v=' + url
        print(f'[info] {url}', flush=True)
        try:
            # a playlist is refused: the list is not expanded, and "video in a playlist" links mean the video
            info = json.loads(run(['yt-dlp', '--no-warnings', '--no-playlist', '--flat-playlist', '-I', '1', '-J', '--', url]))
            if info.get('_type', 'video') != 'video' or info.get('extractor_key') != 'Youtube':
                raise RuntimeError('not a link of a youtube video')
            if info.get('is_live') or info.get('live_status') == 'is_upcoming':
                raise RuntimeError('the video is live or not available yet')
            old = find_code(info['id'], (opt.video, opt.downloads))
            if old and not opt.force:
                print(f'already downloaded, skipped: {old[0]}')
                skipped += 1
                continue
            base = os.path.join(opt.downloads, suggest_name(info))
            # "%" is special in -o. The output of yt-dlp is not captured, to show its progress
            cmd = ['yt-dlp', '--no-playlist', '--no-mtime'] + select + ['-o', base.replace('%', '%%') + '.%(ext)s']
            if opt.force: cmd.append('--force-overwrites')
            if subprocess.run(cmd + ['--', info['webpage_url']], stdin=subprocess.DEVNULL).returncode != 0:
                raise RuntimeError('yt-dlp failed, see the messages above')
            new = [base + e for e in VIDEO_EXTS if os.path.exists(base + e)]
            if not new: raise RuntimeError(f'the downloaded file is not one of {", ".join(VIDEO_EXTS)}')
            done += new
        except (RuntimeError, ValueError, KeyError) as e:
            msg = str(e)
            if msg.startswith("['yt-dlp'"): msg = msg.partition('\n')[2].strip()   # without the command
            print(f'*** FAILED {url}: {msg}')
            failed.append(url)
    print(f'\n# {len(done)} downloaded, {skipped} skipped, {len(failed)} failed')
    if failed: print('# if youtube videos keep failing, update yt-dlp first')
    for f in done: print(f'    {f}')
    if done: print(f'check the names (singer_title_album(NNNN)_youtubeCode), and move the files to {opt.video}')
    return failed

# argument type of --quality
def quality(text):
    m = re.fullmatch('([1-9][0-9]{2,3})p?', text)
    if not m: raise argparse.ArgumentTypeError('must be a height, e.g., 720')
    return int(m.group(1))

# argument type of --loudness
def loudness(text):
    try:
        v = float(text)
    except ValueError:
        v = None
    if v is None or not MIN_LUFS <= v <= MAX_LUFS:
        raise argparse.ArgumentTypeError(f'must be a number from {MIN_LUFS} to {MAX_LUFS}, e.g., {TARGET_LUFS}')
    return v

def main():
    ap = argparse.ArgumentParser(description='create videos for the AUDI MMI system',
                                 epilog='use "%(prog)s COMMAND -h" to show the options of a command')
    sub = ap.add_subparsers(dest='command', metavar='COMMAND')

    def command(name, func, tools, text):
        p = sub.add_parser(name, help=text, description=text)
        # options not offered by a command still need a value
        p.set_defaults(func=func, tools=tools, video='youtube', audio='raw_audio', out='audi',
                       only=None, yes=False, force=False, no_remove=False, no_gain=False, loudness=TARGET_LUFS, limiter=True)
        return p
    scan_p = command('scan', cmd_scan, ['ffprobe'], 'show what would be done, without changing anything')
    mux_p = command('mux', cmd_mux, ['ffmpeg', 'ffprobe', 'rsgain'],
                    'the entire pipeline: check, scan, delete, extract audio, rsgain, and create videos')
    audio_p = command('audio', cmd_audio, ['ffmpeg', 'ffprobe'],
                      'only update the audio of existing output videos, e.g., to change the loudness; the video is not changed')
    check_p = command('check', cmd_check, ['ffprobe'],
                      'warn about source names in a wrong format, rename audio/output files if (NNNN) of the source was changed, and update tags to match the name')
    del_p = command('delete', cmd_delete, [], 'only delete audio/output files whose source video is gone')
    gain_p = command('rsgain', cmd_rsgain, ['ffprobe', 'rsgain'], 'only add replaygain tags to audio files without them')

    list_p = command('list', cmd_list, ['ffprobe'], 'show video and audio info of the files in a directory')
    list_p.add_argument('dirs', metavar='DIR', nargs='*', default=['youtube'], help='directories to list (default: youtube)')

    loud_p = command('loudness', cmd_loudness, ['ffmpeg'], 'measure the loudness of video or audio files, without changing them')
    loud_p.add_argument('paths', metavar='PATH', nargs='*', default=['audi'], help='files or directories to measure (default: audi)')

    down_p = command('download', cmd_download, ['yt-dlp', 'ffmpeg'], 'download youtube videos by yt-dlp, in the highest quality, with a suggested name')
    down_p.add_argument('urls', metavar='URL', nargs='+', help='link (in quotes) or code of a youtube video')
    down_p.add_argument('--quality', metavar='HEIGHT', type=quality, help='download at most this height, e.g., 720 (default: the highest available)')
    down_p.add_argument('--downloads', metavar='DIR', default='downloads', help='where to put the files (default: downloads)')
    down_p.add_argument('--video', metavar='DIR', help='source dir, videos already in it are skipped (default: youtube)')
    down_p.add_argument('--force', action='store_true', help='download again even if the video exists')

    for p in (scan_p, mux_p, del_p, check_p):
        p.add_argument('--video', metavar='DIR', help='source video dir (default: youtube)')
        p.add_argument('--out', metavar='DIR', help='output dir (default: audi)')
    for p in (scan_p, mux_p, del_p, check_p, gain_p, audio_p):
        p.add_argument('--audio', metavar='DIR', help='extracted audio dir (default: raw_audio)')
    for p in (scan_p, mux_p, check_p, gain_p, loud_p, audio_p):
        p.add_argument('--only', metavar='TEXT', help='only process files whose name contains TEXT')
    for p in (scan_p, mux_p):
        p.add_argument('--force', action='store_true', help='convert again even if the output exists')
        p.add_argument('--no-remove', action='store_true', help='keep audio/output files whose source video is gone')
        p.add_argument('--no-gain', action='store_true', help='do not adjust volume (loudness will differ between songs)')
    gain_p.add_argument('--force', action='store_true', help='scan all files again, even if already tagged')
    for p in (mux_p, audio_p):
        p.add_argument('--loudness', metavar='LUFS', type=loudness, default=TARGET_LUFS,
                       help=f'loudness of the output audio, closer to 0 is louder, from {MIN_LUFS} to {MAX_LUFS} (default: %(default)s)')
        p.add_argument('--no-limiter', dest='limiter', action='store_false',
                       help='do not lower short peaks: the sound is not changed, but many songs cannot reach the loudness')
    audio_p.add_argument('--out', metavar='DIR', help='output dir (default: audi)')
    audio_p.add_argument('-y', '--yes', action='store_true', help='update without asking')
    mux_p.add_argument('-y', '--yes', action='store_true', help='rename, update tags and create videos without asking (deleting always asks)')
    check_p.add_argument('-y', '--yes', action='store_true', help='rename and update tags without asking')
    gain_p.add_argument('-y', '--yes', action='store_true', help='update tags without asking')

    opt = ap.parse_args()
    if opt.command is None:
        ap.print_help()
        sys.exit(1)
    check_requirements([t for t in opt.tools if not (t == 'rsgain' and opt.no_gain)])
    for k in ('video', 'audio', 'out'): setattr(opt, k, os.path.normpath(getattr(opt, k)))
    if opt.command in ('scan', 'mux', 'delete', 'check') and not os.path.isdir(opt.video): sys.exit(f'{opt.video}: no such directory')
    sys.exit(1 if opt.func(opt) else 0)

if __name__ == "__main__":
    main()

# vim: set tabstop=4 expandtab shiftwidth=4 softtabstop=4 number cindent fileencoding=utf-8 :
