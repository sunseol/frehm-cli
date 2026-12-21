#!/usr/bin/env bash
set -Eeuo pipefail
trap 'echo "First-cut check failed at line $LINENO: $BASH_COMMAND" >&2' ERR

bin=${FREHM_BIN:-"$PWD/rust/target/release/frehm"}
[[ $bin = /* ]] || bin="$PWD/$bin"
test -x "$bin"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cd "$work"

short='짧은 영상.mov'
long='long clip.mp4'
caption='한글 "first cut"'
ffmpeg -v error -f lavfi -i testsrc2=size=96x160:rate=24 -t 1 -an -c:v libx264 "$short"
# The white interval begins exactly at the requested fractional start.
ffmpeg -v error -f lavfi -i "color=black:s=160x96:r=30,drawbox=c=white:t=fill:enable='between(n,45,53)'" \
    -f lavfi -i sine=frequency=440 \
    -t 6 -c:v libx264 -c:a aac "$long"
cksum "$short" "$long" > inputs.before

check_cut() {
    local dir=$1 width=$2 height=$3 frames=$4
    test -s "$dir/clip.mov"
    "$bin" validate "$dir/project.json" --check-assets >/dev/null
    local info
    info=$(ffprobe -v error -select_streams v:0 -count_frames -show_entries stream=width,height,avg_frame_rate,nb_read_frames -of csv=p=0 "$dir/final.mp4")
    [[ $info == "$width,$height,30/1,$frames" ]]
    [[ $(ffprobe -v error -select_streams v:0 -show_entries stream=codec_name -of csv=p=0 "$dir/preview.png") == png ]]
}

mkdir interactive
python3 - "$bin" "$short" "$caption" <<'PYTHON'
import errno
import json
import os
from pathlib import Path
import pty
import select
import subprocess
import sys
import time
import termios

binary, video, caption = sys.argv[1:]
cwd = Path("interactive").resolve()
for args in ([], ["start"]):
    # Keep stdin open without sending EOF. A prompt waiting for input will time out.
    with subprocess.Popen([binary, *args], cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        try:
            assert proc.wait(timeout=5) == 2, (args, proc.returncode)
            assert not proc.stdout.read(), f"unexpected prompt on stdout: {args}"
        finally:
            proc.kill()

master, slave = pty.openpty()
settings = termios.tcgetattr(slave)
settings[3] &= ~termios.ECHO
termios.tcsetattr(slave, termios.TCSANOW, settings)
with subprocess.Popen([binary], cwd=cwd, stdin=slave, stdout=slave, stderr=slave) as proc:
    os.close(slave)
    transcript = bytearray()
    deadline = time.monotonic() + 60

    def read_output():
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([master], [], [], remaining)[0]:
            raise AssertionError(f"terminal timed out: {transcript!r}")
        try:
            data = os.read(master, 65536)
        except OSError as exc:
            if exc.errno != errno.EIO:  # Linux PTY EOF
                raise
            data = b""
        transcript.extend(data)
        return data

    try:
        for reply in ("missing.mov", "../" + video.replace(" ", r"\ "), caption):
            assert read_output(), f"terminal exited before input: {transcript!r}"
            os.write(master, (reply + "\n").encode())
        while read_output():
            pass
        assert proc.wait(timeout=5) == 0, transcript
    finally:
        proc.kill()
        os.close(master)

final = cwd / "frehm-edit" / "final.mp4"
assert final.stat().st_size > 0
assert os.fsencode(final) in transcript, transcript
project = json.loads(final.with_name("project.json").read_text(encoding="utf-8"))
assert any(c["text"] == caption for t in project["tracks"] if t["kind"] == "subtitle" for c in t["clips"])
PYTHON

"$bin" start "$short"
check_cut frehm-edit 96 160 30
cksum frehm-edit/{clip.mov,project.json,preview.png,final.mp4} > first.before

"$bin" start "$long"
check_cut frehm-edit-2 160 96 150
cksum frehm-edit/{clip.mov,project.json,preview.png,final.mp4} | diff - first.before

out='편집 result'
"$bin" start "$long" --start 1.5 --duration 1.2 --text "$caption" --output-dir "$out"
check_cut "$out" 160 96 36
python3 - "$out/project.json" "$caption" <<'PYTHON'
import json
import sys
with open(sys.argv[1], encoding="utf-8") as handle:
    project = json.load(handle)
assert project["canvas"]["fps_num"] == 30 * project["canvas"]["fps_den"]
assert any(c["text"] == sys.argv[2] for t in project["tracks"] if t["kind"] == "subtitle" for c in t["clips"])
PYTHON

# Sample above the caption. Six frames fade in, three stay white, then black.
ffmpeg -v error -i "$out/final.mp4" -an \
    -vf "crop=16:16:0:0,signalstats,metadata=print:key=lavfi.signalstats.YAVG:file=-" -f null - |
    awk -F= '/YAVG=/ { count++; if (count <= 6) {
        if ($2 <= prev || $2 >= 220) bad = 1
        prev = $2
    } else if (count <= 9 ? $2 < 220 : $2 > 60) bad = 1 } END { exit (count != 36 || bad) }'
# Check actual sound, not just an audio stream in the container.
ffmpeg -hide_banner -nostats -i "$out/final.mp4" -map 0:a:0 -af volumedetect -f null - 2>&1 |
    awk '/max_volume:/ { audible = ($(NF-1) + 0 > -60 && $(NF-1) != "-inf") } END { exit !audible }'

cksum "$out"/{clip.mov,project.json,preview.png,final.mp4} > explicit.before
if "$bin" start "$short" --output-dir "$out"; then
    echo "Accepted an existing output directory" >&2
    exit 1
fi
cksum "$out"/{clip.mov,project.json,preview.png,final.mp4} | diff - explicit.before

echo 'invalid media' > broken.mp4
if "$bin" start broken.mp4 --output-dir failed; then
    echo "Accepted invalid media" >&2
    exit 1
fi
test ! -e failed
if "$bin" start "$short" --start 10 --output-dir past-end; then exit 1; fi
test ! -e past-end
for duration in 0 -1 NaN; do
    if "$bin" start "$short" --duration "$duration" --output-dir invalid; then exit 1; fi
done
test ! -e invalid
cksum "$short" "$long" | diff - inputs.before

# The project must still work after both it and the source change locations.
mv "$long" moved.mp4
mv "$out" relocated
"$bin" validate relocated/project.json --check-assets >/dev/null
"$bin" render relocated/project.json --no-cache --output again.mp4 >/dev/null
test -s again.mp4
