#!/usr/bin/env python3
"""Fetch one track and hand it to the player as it arrives. Keeps nothing.

The plugin's service runs this once per track. It writes the track's MP3 bytes into a
named pipe the player reads, and, when asked, sends the same bytes through ffmpeg once to
measure loudness, three frequency bands and onsets for the bar's visual.

A track's location is one of two kinds:

    url   a direct link (Internet Archive). One GET; redirects are followed.
    zip   a byte range inside a published ZIP (Open Lo-Fi). One ranged GET; the bytes are
          deflated, so they are unpacked as they arrive.

It talks to the service in JSON lines on stdout:

    {"ev":"ready"}                         the pipe exists; the player may open it
    {"ev":"first","ms":412}                the first audio bytes went to the player
    {"ev":"features","i":0,"hop":0.04,"frames":[[loud,low,mid,high,onset],...]}
    {"ev":"nofeatures","why":"..."}        the visual should go calm, not guess
    {"ev":"done","bytes":N,"wire":M,"verified":true}
    {"ev":"error","kind":"offline|source|changed|player","detail":"..."}

Standard library only. Requests carry a generic client name and nothing personal.
"""
import argparse, collections, errno, json, math, os, queue, re, resource, select, shutil, signal, socket, stat, struct
import subprocess, sys, threading, time, urllib.error, urllib.parse, urllib.request, zlib

AGENT = "mood/1 (python-urllib)"
TIMEOUT = 12            # seconds to connect, and the longest silence tolerated mid-transfer
OPEN_WAIT = 15          # seconds for the player to open the pipe
CHUNK = 32 * 1024
MAX_TRACK = 64 * 1024 * 1024
MAX_ARCHIVE = 10 ** 12
MAX_HEADER_SPAN = 4096
QUEUE_CHUNKS = 32       # ~1 MiB max queued per consumer
ANALYZER_WAIT = 2.0     # seconds ffmpeg may stall before analysis is dropped
HOP = 0.04              # one feature frame per 40 ms: 25 Hz
RATE = 22050
FRAME = int(RATE * HOP)
BATCH = 125             # frames per message: five seconds of music
MAX_FRAMES = int(3600 / HOP)
CRC_RE = re.compile(r"^[0-9a-f]{8}$")
URL_RE = re.compile(r"^https://[^\s\"'<>\\]+$")
EXIT = {"offline": 2, "source": 3, "changed": 3, "player": 4}

_out_lock = threading.Lock()


def say(**msg):
    with _out_lock:
        try:
            sys.stdout.write(json.dumps(msg, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        except (BrokenPipeError, ValueError):
            pass


class FetchError(Exception):
    def __init__(self, kind, detail):
        super().__init__(detail)
        self.kind, self.detail = kind, detail


def classify(exc):
    """Sort a failure into 'offline' (cannot reach anything) or 'source' (it answered badly)."""
    if isinstance(exc, FetchError):
        return exc.kind, exc.detail
    if isinstance(exc, urllib.error.HTTPError):
        return "source", f"HTTP {exc.code}"
    reason = getattr(exc, "reason", exc)
    if isinstance(reason, (socket.gaierror, TimeoutError, socket.timeout, ConnectionError)):
        return "offline", type(reason).__name__
    if isinstance(reason, OSError) and reason.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN,
                                                        errno.ECONNREFUSED, errno.ETIMEDOUT, errno.ECONNRESET):
        return "offline", errno.errorcode.get(reason.errno, "network")
    if isinstance(exc, (urllib.error.URLError, OSError, EOFError)):
        return "offline", str(reason)[:80]
    return "source", f"{type(exc).__name__}: {exc}"[:120]


def http_open(url, start=None, end=None):
    headers = {"User-Agent": AGENT, "Accept": "*/*"}
    if start is not None:
        headers["Range"] = f"bytes={start}-{'' if end is None else end}"
    return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=TIMEOUT)


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_crc(value):
    return isinstance(value, str) and bool(CRC_RE.match(value))


def validate_spec(spec):
    """Validate and normalize a track request before opening sockets, pipes, or ffmpeg."""
    if not isinstance(spec, dict):
        raise ValueError("spec must be an object")
    kind = spec.get("kind")
    if kind not in ("url", "zip"):
        raise ValueError("not a track location")
    url = spec.get("url")
    if not isinstance(url, str) or not URL_RE.match(url) or not urllib.parse.urlsplit(url).netloc:
        raise ValueError("not a track location")
    size = spec.get("size")
    if not _is_int(size) or not (0 < size <= MAX_TRACK):
        raise ValueError("invalid track size")
    if "start" in spec:
        start = spec["start"]
        if isinstance(start, bool) or not isinstance(start, (int, float)):
            raise ValueError("invalid start")
        try:
            start = float(start)
        except OverflowError:
            raise ValueError("invalid start")
        if not math.isfinite(start):
            raise ValueError("invalid start")
        spec["start"] = max(0.0, min(0.98, start))
    else:
        spec["start"] = 0.0
    spec.pop("verified", None)
    crc = spec.get("crc32")
    if kind == "url":
        if crc is not None and not _is_crc(crc):
            raise ValueError("invalid checksum")
        return spec
    if not _is_crc(crc):
        raise ValueError("invalid checksum")
    archive_size = spec.get("archive_size")
    header = spec.get("header")
    offset = spec.get("offset")
    length = spec.get("length")
    method = spec.get("method")
    name = spec.get("name")
    if not (_is_int(archive_size) and 0 < archive_size <= MAX_ARCHIVE):
        raise ValueError("invalid archive size")
    if not (_is_int(header) and _is_int(offset) and _is_int(length)):
        raise ValueError("invalid archive range")
    if not (0 <= header < offset and 30 <= offset - header <= MAX_HEADER_SPAN):
        raise ValueError("invalid archive header range")
    if not (0 < length <= archive_size and offset + length <= archive_size):
        raise ValueError("invalid archive member range")
    if method not in (0, 8):
        raise ValueError("unsupported compression method")
    if method == 0 and length != size:
        raise ValueError("stored member size mismatch")
    if not isinstance(name, str) or not (0 < len(name) <= 512):
        raise ValueError("invalid archive member name")
    return spec


def content_range(resp):
    """(start, end, total) from a 206 response, or None."""
    value = resp.headers.get("Content-Range", "")
    try:
        unit, rest = value.split(" ", 1)
        if unit.lower() != "bytes":
            return None
        span, total = rest.split("/", 1)
        first, last = span.split("-", 1)
        first, last, total = int(first), int(last), int(total)
        if not (0 <= first <= last < total):
            return None
        return first, last, total
    except ValueError:
        return None


def read_exact(resp, n):
    data = b""
    while len(data) < n:
        piece = resp.read(n - len(data))
        if not piece:
            raise FetchError("offline", "connection closed early")
        data += piece
    return data


def track_url(spec, opener=http_open, counter=None):
    """Yield a direct link's bytes. With a start fraction, ask only for the tail."""
    size = spec["size"]
    if not _is_int(size) or not (0 < size <= MAX_TRACK):
        raise FetchError("source", "invalid track size")
    skip = int(size * spec.get("start", 0.0))
    resp = opener(spec["url"], skip, None) if skip else opener(spec["url"])
    with resp:
        if resp.status == 206:
            got = content_range(resp)
            if skip:
                if got != (skip, size - 1, size):
                    raise FetchError("changed", "the file is not the size the catalog recorded")
                expected, drop, full = size - skip, 0, False
            else:
                if got != (0, size - 1, size):
                    raise FetchError("changed", "the file is not the size the catalog recorded")
                expected, drop, full = size, 0, True
        elif resp.status == 200:
            length = resp.headers.get("Content-Length")
            if length is not None:
                try:
                    advertised = int(length)
                except ValueError:
                    raise FetchError("changed", "the file is not the size the catalog recorded")
                if advertised != size:
                    raise FetchError("changed", "the file is not the size the catalog recorded")
            expected, drop, full = size, skip, True
        else:
            raise FetchError("source", f"HTTP {resp.status}")
        crc, total = 0, 0
        while True:
            piece = resp.read(min(CHUNK, expected - total + 1))
            if not piece:
                break
            if counter is not None:
                counter[0] += len(piece)
            total += len(piece)
            # A server that sent no length could otherwise send without end.
            if total > expected:
                raise FetchError("changed", "the file is larger than the catalog recorded")
            if full:
                crc = zlib.crc32(piece, crc)
            if drop:
                cut = min(drop, len(piece))
                drop -= cut
                piece = piece[cut:]
            if piece:
                yield piece
        if total != expected:
            raise FetchError("offline", "the transfer ended early")
        if full and spec.get("crc32") is not None:
            spec["verified"] = f"{crc:08x}" == spec["crc32"]


def track_zip(spec, opener=http_open, counter=None):
    """Yield one ZIP member's bytes, unpacked as they arrive and checked against the index."""
    size = spec["size"]
    header, offset, length = spec["header"], spec["offset"], spec["length"]
    archive_size, method = spec["archive_size"], spec["method"]
    if (not _is_int(size) or not (0 < size <= MAX_TRACK)
            or not (_is_int(header) and _is_int(offset) and _is_int(length) and _is_int(archive_size))
            or not (0 <= header < offset and 30 <= offset - header <= MAX_HEADER_SPAN)
            or not (0 < length <= archive_size and offset + length <= archive_size)
            or method not in (0, 8) or (method == 0 and length != size)):
        raise FetchError("source", "invalid archive track spec")
    with opener(spec["url"], header, offset + length - 1) as resp:
        got = content_range(resp)
        if resp.status != 206 or not got:
            raise FetchError("source", "the server did not return a byte range")
        if got != (header, offset + length - 1, archive_size):
            raise FetchError("changed", "the archive is not the one the catalog indexed")
        head = read_exact(resp, offset - header)
        if len(head) < 30 or head[:4] != b"PK\x03\x04":
            raise FetchError("changed", "the archive is not the one the catalog indexed")
        flags, lh_method = struct.unpack("<HH", head[6:10])
        lh_crc, lh_csize, lh_usize, nlen, elen = struct.unpack("<IIIHH", head[14:30])
        if ((flags & 1) or lh_method != method or 30 + nlen + elen != len(head)
                or head[30:30 + nlen].decode("utf-8", "replace") != spec["name"]):
            raise FetchError("changed", "the archive is not the one the catalog indexed")
        if not (flags & 0x08):
            if lh_csize != length or lh_usize != size or f"{lh_crc:08x}" != spec["crc32"]:
                raise FetchError("changed", "the archive is not the one the catalog indexed")
        if counter is not None:
            counter[0] += len(head)
        inflate = zlib.decompressobj(-15) if method == 8 else None
        drop = int(size * spec.get("start", 0.0))
        crc, total, left = 0, 0, length

        def take(data):
            nonlocal crc, total, drop
            if not data:
                return None
            total += len(data)
            if total > size:
                raise FetchError("changed", "the track is larger than the catalog recorded")
            crc = zlib.crc32(data, crc)
            if drop:
                cut = min(drop, len(data))
                drop -= cut
                data = data[cut:]
            return data or None

        while left:
            piece = resp.read(min(CHUNK, left))
            if not piece:
                raise FetchError("offline", "the transfer ended early")
            left -= len(piece)
            if counter is not None:
                counter[0] += len(piece)
            if inflate is None:
                out = take(piece)
                if out:
                    yield out
                continue
            buf = piece
            while True:
                limit = min(CHUNK, size - total + 1)
                try:
                    data = inflate.decompress(buf, limit)
                except zlib.error:
                    raise FetchError("changed", "the archive's bytes would not unpack")
                out = take(data)
                if out:
                    yield out
                buf = inflate.unconsumed_tail
                if buf:
                    continue
                if len(data) == limit and not inflate.eof:
                    continue
                break
            if inflate.eof and (left > 0 or inflate.unused_data):
                raise FetchError("changed", "the archive's bytes would not unpack")
        if inflate is not None:
            while not inflate.eof:
                limit = min(CHUNK, size - total + 1)
                try:
                    data = inflate.decompress(b"", limit)
                except zlib.error:
                    raise FetchError("changed", "the archive's bytes would not unpack")
                if not data:
                    break
                out = take(data)
                if out:
                    yield out
            if not inflate.eof or inflate.unused_data:
                raise FetchError("changed", "the archive's bytes would not unpack")
        if total != size or f"{crc:08x}" != spec["crc32"]:
            raise FetchError("changed", "the track failed its checksum")
        spec["verified"] = True


# ---- features ----------------------------------------------------------------------

def quantize(db):
    """A level in dBFS as a byte: 0 is -84 dB or quieter, 255 is full scale."""
    if db != db or db < -84.0:
        return 0
    return min(255, int(round((db + 84.0) / 84.0 * 255)))


class Onsets:
    """Mark the frames where the music starts something: a note, a hit, a chord.

    Each frame's rise in level, summed over three bands, is compared with the last
    second's average rise. A frame that stands clear of it, and of its neighbours, is an
    onset. The answer for a frame is known one frame later.
    """
    FLOOR = -66.0

    def __init__(self):
        self.prev = None
        self.recent = collections.deque(maxlen=25)
        self.novelty = collections.deque([0.0, 0.0], maxlen=3)
        self.since = 99

    def push(self, bands):
        """Give this frame's band levels in dB. Returns the previous frame's onset strength, 0-255."""
        cur = [max(self.FLOOR, b) for b in bands]
        rise = 0.0
        if self.prev is not None:
            rise = sum(max(0.0, c - p) for c, p in zip(cur, self.prev))
        self.prev = cur
        mean = sum(self.recent) / len(self.recent) if self.recent else 0.0
        self.recent.append(rise)
        self.novelty.append(max(0.0, rise - 1.5 * mean - 3.0))
        before, mid, after = self.novelty
        self.since += 1
        if mid > 0.0 and mid >= before and mid > after and self.since >= 3:
            self.since = 0
            return max(1, min(255, int(round(mid / 24.0 * 255))))
        return 0


def frames_from_stats(lines):
    """Turn ffmpeg's printed per-frame statistics into [loud, low, mid, high, onset] rows."""
    onsets, values, pending = Onsets(), [], None

    def close():
        nonlocal pending
        if len(values) < 4:
            return None
        row = [quantize(v) for v in values[:4]] + [0]
        strength = onsets.push(values[1:4])
        out, pending = pending, row
        if out is not None:
            out[4] = strength
        return out

    for line in lines:
        line = line.strip()
        if line.startswith("frame:"):
            row = close()
            values = []
            if row is not None:
                yield row
        elif "RMS_level=" in line:
            try:
                values.append(float(line.rsplit("=", 1)[1]))
            except ValueError:
                values.append(float("-inf"))
    row = close()
    if row is not None:
        yield row
    if pending is not None:
        yield pending


ANALYSIS = (
    f"aformat=sample_fmts=fltp:sample_rates={RATE}:channel_layouts=mono,asplit=4[a][b][c][d];"
    "[b]lowpass=f=200:p=2[lo];[c]bandpass=f=1100:w=1800:t=h[mi];[d]highpass=f=3500:p=2[hi];"
    f"[a][lo][mi][hi]amerge=inputs=4,asetnsamples=n={FRAME}:p=0,"
    "astats=metadata=1:reset=1:measure_perchannel=RMS_level:measure_overall=none,"
    "ametadata=mode=print:file=-"
)


class Analyzer:
    """Run the track through ffmpeg once, off to the side, and report features in batches."""

    def __init__(self):
        self.proc = None
        self.q = queue.Queue(maxsize=QUEUE_CHUNKS)
        self.dead = threading.Event()
        self._end = threading.Event()
        self._notice_lock = threading.Lock()
        self._noticed = False
        exe = shutil.which("ffmpeg")
        if not exe:
            self._nofeatures("ffmpeg is not installed")
            return
        cmd = [exe, "-nostdin", "-hide_banner", "-loglevel", "error", "-threads", "1", "-i", "pipe:0",
               "-vn", "-filter_complex", ANALYSIS, "-f", "null", "-"]
        if shutil.which("nice"):
            cmd = ["nice", "-n", "15"] + cmd
        try:
            self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL, text=False)
        except OSError as e:
            self._nofeatures(str(e)[:80])
            return
        self.feeder = threading.Thread(target=self._feed, daemon=True)
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.feeder.start()
        self.reader.start()

    def _nofeatures(self, why):
        with self._notice_lock:
            if self._noticed:
                return
            self._noticed = True
        say(ev="nofeatures", why=why)

    def _drain(self):
        while True:
            try:
                self.q.get_nowait()
            except queue.Empty:
                break

    def _abort(self, why):
        self.kill()
        self._nofeatures(why)

    def write(self, data, stop=None):
        if not self.proc or self.dead.is_set():
            return
        deadline = time.monotonic() + ANALYZER_WAIT
        while not self.dead.is_set() and not (stop and stop.is_set()):
            left = deadline - time.monotonic()
            if left <= 0:
                self._abort("the analysis fell behind")
                return
            try:
                self.q.put(data, timeout=min(0.1, left))
                return
            except queue.Full:
                continue

    def _feed(self):
        try:
            while not self.dead.is_set():
                try:
                    data = self.q.get(timeout=0.1)
                except queue.Empty:
                    if self._end.is_set():
                        try:
                            data = self.q.get_nowait()
                        except queue.Empty:
                            break
                    else:
                        continue
                self.proc.stdin.write(data)
        except (BrokenPipeError, OSError):
            unexpected = not self.dead.is_set()
            self.dead.set()
            self._drain()
            if unexpected:
                self._nofeatures("the analysis stopped")
        finally:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
            if self.dead.is_set():
                self._drain()

    def _read(self):
        batch, index = [], 0
        try:
            text = (raw.decode("ascii", "replace") for raw in self.proc.stdout)
            for row in frames_from_stats(text):
                if self.dead.is_set():
                    break
                if index >= MAX_FRAMES:
                    self.dead.set()
                    break
                batch.append(row)
                if len(batch) == BATCH:
                    if self.dead.is_set():
                        break
                    say(ev="features", i=index, hop=HOP, frames=batch)
                    index += len(batch)
                    batch = []
            if batch and not self.dead.is_set():
                say(ev="features", i=index, hop=HOP, frames=batch)
                index += len(batch)
        except (OSError, ValueError):
            pass
        finally:
            try:
                self.proc.stdout.close()
            except OSError:
                pass
        if index == 0 and not self.dead.is_set():
            self._nofeatures("the analysis produced nothing")

    def finish(self, wait=30):
        if not self.proc:
            return
        self._end.set()
        self.reader.join(wait)
        if self.reader.is_alive():
            self._abort("the analysis timed out")
        else:
            self.kill()

    def kill(self):
        self.dead.set()
        self._end.set()
        if self.proc:
            if self.proc.poll() is None:
                try:
                    self.proc.kill()
                except OSError:
                    pass
            try:
                self.proc.wait(timeout=1)
            except (OSError, subprocess.TimeoutExpired):
                pass
        self._drain()


# ---- the pipe ----------------------------------------------------------------------

def open_pipe(path, wait=None, alive=lambda: True):
    """Open the named pipe for non-blocking writes once the player has it open for reading."""
    deadline = time.monotonic() + (OPEN_WAIT if wait is None else wait)
    while alive():
        try:
            return os.open(path, os.O_WRONLY | os.O_NONBLOCK)
        except OSError as e:
            if e.errno != errno.ENXIO:
                raise
            if time.monotonic() > deadline:
                raise FetchError("player", "the player never opened the stream")
            time.sleep(0.01)
    raise FetchError("player", "stopped")


def run(spec, out, analyze, source=None):
    """Fetch `spec` into the pipe at `out`. Returns the process exit code."""
    started = time.monotonic()
    os.makedirs(os.path.dirname(out), mode=0o700, exist_ok=True)
    try:
        os.unlink(out)
    except FileNotFoundError:
        pass
    os.mkfifo(out, 0o600)
    stop, halt, done = threading.Event(), threading.Event(), threading.Event()
    analyzer = Analyzer() if analyze else None

    def on_term(*_):
        stop.set()
        halt.set()

    prev_term = None
    if threading.current_thread() is threading.main_thread():
        prev_term = signal.signal(signal.SIGTERM, on_term)
    chunks, failure, wire = queue.Queue(maxsize=QUEUE_CHUNKS), [], [0]

    def download():
        gen = None
        try:
            gen = source(spec) if source else (track_zip if spec["kind"] == "zip" else track_url)(spec, counter=wire)
            for piece in gen:
                if halt.is_set():
                    return
                for off in range(0, len(piece), CHUNK):
                    part = piece[off:off + CHUNK]
                    while not halt.is_set():
                        try:
                            chunks.put(part, timeout=0.1)
                            break
                        except queue.Full:
                            continue
                    if halt.is_set():
                        return
                    if analyzer:
                        analyzer.write(part, halt)
        except Exception as e:  # reported below, never raised across the thread
            if not halt.is_set():
                failure.append(classify(e))
        finally:
            if gen is not None and hasattr(gen, "close"):
                try:
                    gen.close()
                except Exception:
                    pass
            done.set()

    say(ev="ready")
    worker = threading.Thread(target=download, daemon=True)
    worker.start()
    fd, sent, code = None, 0, 0
    try:
        fd = open_pipe(out, alive=lambda: not stop.is_set())
        poller = select.poll()
        poller.register(fd, select.POLLOUT)
        while not stop.is_set():
            try:
                piece = chunks.get(timeout=0.1)
            except queue.Empty:
                if done.is_set():
                    try:
                        piece = chunks.get_nowait()
                    except queue.Empty:
                        break
                else:
                    continue
            view = memoryview(piece)
            while view and not stop.is_set():
                events = poller.poll(100)
                if not events:
                    continue
                _, ev = events[0]
                if ev & (select.POLLERR | select.POLLHUP | select.POLLNVAL):
                    raise BrokenPipeError()
                try:
                    n = os.write(fd, view)
                except BlockingIOError:
                    continue
                if sent == 0 and n > 0:
                    say(ev="first", ms=int((time.monotonic() - started) * 1000))
                sent += n
                view = view[n:]
    except BrokenPipeError:
        stop.set()            # the player moved on; nothing is wrong
        halt.set()
    except FetchError as e:
        halt.set()
        if not stop.is_set():
            failure.append((e.kind, e.detail))
    finally:
        halt.set()
        if failure and not stop.is_set():
            kind, detail = failure[0]
            if analyzer:
                analyzer.kill()
            say(ev="error", kind=kind, detail=detail, bytes=sent)
        if fd is not None:
            os.close(fd)
        try:
            os.unlink(out)
        except OSError:
            pass
        if prev_term is not None:
            signal.signal(signal.SIGTERM, prev_term)
    if failure and not stop.is_set():
        return EXIT.get(failure[0][0], 5)
    if stop.is_set():
        if analyzer:
            analyzer.kill()
        return 0
    if analyzer:
        analyzer.finish()
    say(ev="done", bytes=sent, wire=wire[0], verified=spec.get("verified"),
        ms=int((time.monotonic() - started) * 1000), cost=cost())
    return code


def cost():
    """What this fetch used: CPU seconds and peak memory, its own and the analysis's."""
    me, kids = resource.getrusage(resource.RUSAGE_SELF), resource.getrusage(resource.RUSAGE_CHILDREN)
    return {"cpu": round(me.ru_utime + me.ru_stime, 2), "analysisCpu": round(kids.ru_utime + kids.ru_stime, 2),
            "peakKb": me.ru_maxrss, "analysisPeakKb": kids.ru_maxrss}


def main(argv):
    ap = argparse.ArgumentParser(description="Fetch one track into a named pipe for the player.")
    ap.add_argument("--out", required=True, help="path of the named pipe to create")
    ap.add_argument("--analyze", action="store_true", help="also measure features with ffmpeg")
    ap.add_argument("--spec", required=True, help="the track's location as JSON")
    args = ap.parse_args(argv)
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    try:
        spec = validate_spec(json.loads(args.spec))
        runtime = os.environ.get("XDG_RUNTIME_DIR", "")
        out = os.path.abspath(args.out)
        if not runtime or not out.startswith(os.path.abspath(runtime) + os.sep):
            raise ValueError("the pipe must live under XDG_RUNTIME_DIR")
        if os.path.lexists(out) and not stat.S_ISFIFO(os.lstat(out).st_mode):
            raise ValueError("something that is not a pipe is in the way")
    except (ValueError, TypeError) as e:
        say(ev="error", kind="source", detail=f"bad request: {e}"[:120])
        return 5
    return run(spec, out, args.analyze)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
