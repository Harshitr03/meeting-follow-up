import re
import subprocess
import wave

from errors import bad_input, too_long

CHUNK_SECONDS = 600
CUT_WINDOW_SECONDS = 45
MAX_SECONDS = 3 * 3600
# Playlist formats are left out on purpose: ffmpeg would open the files or URLs they list.
FORMATS = "wav,mp3,aac,ogg,flac,aiff,mov,matroska"
SILENCE = re.compile(r"silence_(start|end): (-?[\d.]+)")
TIMESTAMP = re.compile(r"^\[(?:(\d+):)?(\d{1,2}):(\d{2})\]")
GENERIC_SPEAKER = re.compile(r"^((?:\[[\d:]+\]\s*)?Speaker \d+)(?=:)")


def ffmpeg(*args):
    try:
        return subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-y", *args],
                              capture_output=True, text=True, errors="replace", check=True, timeout=900).stderr
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        raise bad_input("The recording could not be read. Check that it is an audio or video file.") from error


def normalise(source, target):
    """Write 16 kHz mono WAV and return its length and the middle of every pause."""
    log = ffmpeg("-protocol_whitelist", "file", "-format_whitelist", FORMATS, "-i", str(source), "-vn",
                 "-af", "silencedetect=noise=-35dB:d=0.4", "-ac", "1", "-ar", "16000",
                 "-t", str(MAX_SECONDS + 1), "-f", "wav", str(target))
    with wave.open(str(target)) as audio:
        duration = audio.getnframes() / audio.getframerate()
    if duration > MAX_SECONDS:
        raise too_long(f"Recordings can be up to {MAX_SECONDS // 3600} hours long.")
    if not duration:
        raise bad_input("The recording is empty.")
    pauses, start = [], None
    for kind, seconds in SILENCE.findall(log):
        if kind == "start":
            start = float(seconds)
        elif start is not None:
            pauses.append((start + float(seconds)) / 2)
            start = None
    return duration, pauses


def plan_chunks(duration, pauses):
    """Return (start, end) pairs, cutting at the pause nearest to every ten minutes."""
    starts = [0.0]
    while duration - starts[-1] > CHUNK_SECONDS + CUT_WINDOW_SECONDS:
        target = starts[-1] + CHUNK_SECONDS
        nearest = min(pauses, key=lambda pause: abs(pause - target), default=target)
        starts.append(nearest if abs(nearest - target) <= CUT_WINDOW_SECONDS else target)
    return list(zip(starts, [*starts[1:], duration]))


def cut(source, target, start, end):
    ffmpeg("-ss", f"{start:.3f}", "-t", f"{end - start:.3f}", "-i", str(source), "-b:a", "48k", "-f", "mp3", str(target))


def timestamp(seconds):
    hours, rest = divmod(int(seconds), 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02}:{secs:02}" if hours else f"{minutes:02}:{secs:02}"


def place(transcript, start, end, part):
    """Move a chunk's transcript to meeting time. part is None when there is only one chunk."""
    def shift(match):
        hours, minutes, seconds = (int(value or 0) for value in match.groups())
        # Models sometimes invent times past the end of the audio, which would overlap the next chunk.
        return f"[{timestamp(min(start + hours * 3600 + minutes * 60 + seconds, end))}]"

    lines = [TIMESTAMP.sub(shift, line.strip()) for line in transcript.splitlines() if line.strip()]
    if part is not None:
        lines = [GENERIC_SPEAKER.sub(rf"\1 (part {part})", line) for line in lines]
    return "\n".join(lines)
