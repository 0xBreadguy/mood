#!/usr/bin/env python3
"""Fetch one track and hand it to the player as it arrives. Keeps nothing.

The plugin's service runs this once per track. It writes the track's audio bytes into a
named pipe the player reads, and, when asked, sends the same bytes through ffmpeg once to
measure loudness, three frequency bands and onsets for the bar's visual.

A track's location is one of two kinds:

    url   a direct link (Internet Archive or GitHub Releases). One GET; redirects are followed.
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
import argparse, collections, errno, json, math, os, queue, re, resource, select, shutil, signal, socket, ssl, stat
import string, struct, subprocess, sys, threading, time, urllib.error, urllib.parse, urllib.request, zlib

AGENT = "mood/1 (python-urllib)"
TIMEOUT = 12            # seconds per socket operation before giving up
OPEN_WAIT = 15          # seconds for the player to open the pipe
OPEN_BUDGET = 20.0      # seconds across connect + TLS + all redirects before the response arrives
MAX_HEADER_TIME = 15.0  # active read seconds allowed for a ZIP local header
TRANSFER_GRACE = 30.0   # base active read seconds per track
MIN_RATE = 8 * 1024     # bytes/s used to size the active transfer budget
MAX_TRANSFER_TIME = 300.0
STALL_LIMIT = 30.0      # longest single source wait tolerated before aborting the fetch
MAX_REDIRECTS = 5
MAX_URL_LEN = 4096
CHUNK = 32 * 1024
MAX_TRACK = 64 * 1024 * 1024
MAX_WIRE_TRACK = MAX_TRACK + 65536
MAX_ARCHIVE = 10 ** 12
MAX_HEADER_SPAN = 4096
QUEUE_CHUNKS = 32       # ~1 MiB max queued per consumer
ANALYZER_WAIT = 2.0     # seconds ffmpeg may stall before analysis is dropped
MAX_STAT_LINE = 4096
HOP = 0.04              # one feature frame per 40 ms: 25 Hz
RATE = 22050
FRAME = int(RATE * HOP)
BATCH = 125             # frames per message: five seconds of music
MAX_FRAMES = int(3600 / HOP)
REDIRECT_CODES = (301, 302, 303, 307, 308)
CRC_RE = re.compile(r"^[0-9a-f]{8}$")
URL_RE = re.compile(r"^https://[^\x00-\x20\x7f\"'<>\\]+$")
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
        try:
            exc.close()
        except Exception:
            pass
        return "source", f"HTTP {exc.code}"
    reason = getattr(exc, "reason", exc)
    if isinstance(reason, ssl.SSLEOFError):
        return "offline", "SSLEOFError"
    if isinstance(reason, ssl.SSLError):
        return "source", "TLS verification failed"
    if isinstance(reason, (socket.gaierror, TimeoutError, socket.timeout, ConnectionError)):
        return "offline", type(reason).__name__
    if isinstance(reason, OSError) and reason.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN,
                                                        errno.ECONNREFUSED, errno.ETIMEDOUT, errno.ECONNRESET):
        return "offline", errno.errorcode.get(reason.errno, "network")
    if isinstance(exc, (urllib.error.URLError, OSError, EOFError)):
        return "offline", type(reason).__name__
    return "source", type(exc).__name__


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _is_crc(value):
    return isinstance(value, str) and bool(CRC_RE.match(value))


def max_zip_length(size):
    """Upper bound on a deflated ZIP member's wire length for a track of `size` decoded bytes."""
    return min(MAX_WIRE_TRACK, size + max(1024, size >> 10))


def validate_https_url(url):
    """Validate and normalize an HTTPS URL; returns the canonical URL without fragment."""
    if not isinstance(url, str) or not (0 < len(url) <= MAX_URL_LEN):
        raise ValueError("not a track location")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme.lower() != "https" or not parts.hostname:
        raise ValueError("not a track location")
    if parts.username is not None or parts.password is not None:
        raise ValueError("URL credentials are not allowed")
    try:
        port = parts.port
    except ValueError:
        raise ValueError("invalid URL port")
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("invalid URL port")
    normalized = urllib.parse.urlunsplit(("https", parts.netloc, parts.path, parts.query, ""))
    if not URL_RE.match(normalized):
        raise ValueError("not a track location")
    return normalized


def build_https_opener(context=None):
    """Opener that only speaks HTTPS (with optional https_proxy CONNECT) and never auto-redirects."""
    ctx = context
    if ctx is None:
        ctx = ssl.create_default_context()
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    opener = urllib.request.OpenerDirector()
    https_proxy = urllib.request.getproxies().get("https")
    if https_proxy:
        opener.add_handler(urllib.request.ProxyHandler({"https": https_proxy}))
    opener.add_handler(urllib.request.HTTPSHandler(context=ctx))
    return opener


def _all_headers(headers, name):
    if hasattr(headers, "get_all"):
        return headers.get_all(name) or []
    value = headers.get(name)
    return [] if value is None else [value]


def _check_identity_encoding(headers):
    for raw in _all_headers(headers, "Content-Encoding"):
        for token in str(raw).split(","):
            if token.strip().lower() not in ("", "identity"):
                return False
    return True


def http_open(url, start=None, end=None, opener=None, context=None, max_redirects=None, deadline=None):
    """Open an HTTPS URL, following at most MAX_REDIRECTS HTTPS hops without draining intermediate bodies."""
    if start is not None and (not _is_int(start) or start < 0):
        raise FetchError("source", "invalid range")
    if end is not None and (start is None or not _is_int(end) or end < start):
        raise FetchError("source", "invalid range")
    try:
        current = validate_https_url(url)
    except ValueError:
        raise FetchError("source", "a location that is not https")
    headers = {"User-Agent": AGENT, "Accept": "*/*", "Accept-Encoding": "identity"}
    if start is not None:
        headers["Range"] = f"bytes={start}-{'' if end is None else end}"
    client = opener if opener is not None else build_https_opener(context=context)
    limit = MAX_REDIRECTS if max_redirects is None else max_redirects
    end_by = deadline if deadline is not None else (time.monotonic() + OPEN_BUDGET)
    seen = {current}
    for hop in range(limit + 1):
        rem = end_by - time.monotonic()
        if rem <= 0:
            raise FetchError("offline", "connection timed out")
        req = urllib.request.Request(current, headers=dict(headers))
        resp = client.open(req, timeout=min(TIMEOUT, rem))
        if resp is None:
            raise FetchError("source", "unsupported location")
        if time.monotonic() > end_by:
            resp.close()
            raise FetchError("offline", "connection timed out")
        if resp.status in REDIRECT_CODES:
            locs = _all_headers(resp.headers, "Location")
            resp.close()
            if len(locs) != 1:
                raise FetchError("source", "invalid redirect")
            loc = locs[0].strip()
            if not loc or len(loc) > MAX_URL_LEN or any(ord(ch) < 32 or ord(ch) == 127 for ch in loc):
                raise FetchError("source", "invalid redirect")
            if hop >= limit:
                raise FetchError("source", "too many redirects")
            quoted = urllib.parse.quote(loc, encoding="iso-8859-1", safe=string.punctuation)
            joined = urllib.parse.urljoin(current, quoted)
            try:
                next_url = validate_https_url(joined)
            except ValueError:
                raise FetchError("source", "redirect left https")
            if next_url in seen:
                raise FetchError("source", "redirect loop")
            seen.add(next_url)
            current = next_url
            continue
        if resp.status not in (200, 206):
            status = resp.status
            resp.close()
            raise FetchError("source", f"HTTP {status}")
        if not _check_identity_encoding(resp.headers):
            resp.close()
            raise FetchError("source", "unexpected content encoding")
        return resp
    raise FetchError("source", "too many redirects")


class NetClock:
    """Active network I/O budget; excludes time paused behind consumer backpressure."""

    def __init__(self, budget):
        self.budget = float(budget)
        self.spent = 0.0

    def remaining(self):
        return self.budget - self.spent

    def charge(self, elapsed):
        if elapsed > 0:
            self.spent += elapsed


def _set_sock_timeout(resp, seconds):
    sock = getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None)
    if sock is not None and hasattr(sock, "settimeout"):
        try:
            sock.settimeout(max(0.05, min(TIMEOUT, seconds)))
        except OSError:
            pass


def _read_chunk(resp, n, clock):
    """Read up to n bytes with read1() when available, enforcing the active I/O budget."""
    rem = clock.remaining()
    if rem <= 0:
        raise FetchError("offline", "the transfer timed out")
    _set_sock_timeout(resp, rem)
    read_fn = getattr(resp, "read1", None) or resp.read
    t0 = time.monotonic()
    try:
        piece = read_fn(n)
    except (TimeoutError, socket.timeout):
        raise FetchError("offline", "the transfer timed out")
    clock.charge(time.monotonic() - t0)
    if clock.spent > clock.budget:
        raise FetchError("offline", "the transfer timed out")
    return piece


def _parse_content_length(resp):
    vals = _all_headers(resp.headers, "Content-Length")
    if not vals:
        return None
    parsed = set()
    for raw in vals:
        for item in str(raw).split(","):
            try:
                val = int(item.strip())
            except ValueError:
                raise FetchError("changed", "the file is not the size the catalog recorded")
            if val < 0:
                raise FetchError("changed", "the file is not the size the catalog recorded")
            parsed.add(val)
    if len(parsed) != 1:
        raise FetchError("changed", "the file is not the size the catalog recorded")
    return next(iter(parsed))


def validate_spec(spec):
    """Validate and normalize a track request before opening sockets, pipes, or ffmpeg."""
    if not isinstance(spec, dict):
        raise ValueError("spec must be an object")
    kind = spec.get("kind")
    if kind not in ("url", "zip"):
        raise ValueError("not a track location")
    spec["url"] = validate_https_url(spec.get("url"))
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
    fmt = spec.get("format", "mp3")
    trim = spec.get("trim", 0)
    if fmt not in ("mp3", "ogg", "wav"):
        raise ValueError("invalid audio format")
    if type(trim) not in (float, int) or not 0 <= trim < 3600:
        raise ValueError("invalid trim")
    if (fmt == "mp3" and trim) or (fmt != "mp3" and spec["start"]):
        raise ValueError("invalid resume for audio format")
    spec.pop("verified", None)
    crc = spec.get("crc32")
    if not _is_crc(crc):
        raise ValueError("invalid checksum")
    if kind == "url":
        return spec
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
    if method not in (0, 8):
        raise ValueError("unsupported compression method")
    max_len = size if method == 0 else max_zip_length(size)
    if not (0 < length <= max_len and offset + length <= archive_size):
        raise ValueError("invalid archive member range")
    if method == 0 and length != size:
        raise ValueError("stored member size mismatch")
    if not isinstance(name, str) or not (0 < len(name) <= 512):
        raise ValueError("invalid archive member name")
    return spec


def content_range(resp):
    """(start, end, total) from a 206 response, or None."""
    if hasattr(resp.headers, "get_all"):
        vals = resp.headers.get_all("Content-Range") or []
        if len(vals) != 1:
            return None
        value = vals[0]
    else:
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


def read_exact(resp, n, clock=None):
    clock = clock or NetClock(MAX_HEADER_TIME)
    data = bytearray()
    while len(data) < n:
        piece = _read_chunk(resp, n - len(data), clock)
        if not piece:
            raise FetchError("offline", "connection closed early")
        data += piece
    return bytes(data)


def track_url(spec, opener=http_open, counter=None):
    """Yield a direct link's bytes. With a start fraction, ask only for the tail."""
    size = spec["size"]
    if not _is_int(size) or not (0 < size <= MAX_TRACK):
        raise FetchError("source", "invalid track size")
    skip = int(size * spec.get("start", 0.0))
    resp = opener(spec["url"], skip, None) if skip else opener(spec["url"])
    with resp:
        if not _check_identity_encoding(resp.headers):
            raise FetchError("source", "unexpected content encoding")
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
            advertised = _parse_content_length(resp)
            if advertised is not None and advertised != expected:
                raise FetchError("changed", "the file is not the size the catalog recorded")
        elif resp.status == 200:
            advertised = _parse_content_length(resp)
            if advertised is not None and advertised != size:
                raise FetchError("changed", "the file is not the size the catalog recorded")
            expected, drop, full = size, skip, True
        else:
            raise FetchError("source", f"HTTP {resp.status}")
        clock = NetClock(min(MAX_TRANSFER_TIME, TRANSFER_GRACE + expected / MIN_RATE))
        crc, total = 0, 0
        while True:
            piece = _read_chunk(resp, min(CHUNK, expected - total + 1), clock)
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
            elif drop or total < expected:
                yield b""
        if total != expected:
            raise FetchError("offline", "the transfer ended early")
        if full:
            if not _is_crc(spec.get("crc32")) or f"{crc:08x}" != spec["crc32"]:
                raise FetchError("changed", "the track failed its checksum")
            spec["verified"] = True


def track_zip(spec, opener=http_open, counter=None):
    """Yield one ZIP member's bytes, unpacked as they arrive and checked against the index."""
    size = spec["size"]
    header, offset, length = spec["header"], spec["offset"], spec["length"]
    archive_size, method = spec["archive_size"], spec["method"]
    max_len = size if method == 0 else max_zip_length(size) if _is_int(size) and size > 0 else 0
    if (not _is_int(size) or not (0 < size <= MAX_TRACK)
            or not (_is_int(header) and _is_int(offset) and _is_int(length) and _is_int(archive_size))
            or not (0 <= header < offset and 30 <= offset - header <= MAX_HEADER_SPAN)
            or method not in (0, 8)
            or not (0 < length <= max_len and offset + length <= archive_size)
            or (method == 0 and length != size)):
        raise FetchError("source", "invalid archive track spec")
    with opener(spec["url"], header, offset + length - 1) as resp:
        encoding = (resp.headers.get("Content-Encoding") or "").strip().lower()
        if encoding not in ("", "identity"):
            raise FetchError("source", "unexpected content encoding")
        got = content_range(resp)
        if resp.status != 206 or not got:
            raise FetchError("source", "the server did not return a byte range")
        if got != (header, offset + length - 1, archive_size):
            raise FetchError("changed", "the archive is not the one the catalog indexed")
        advertised = _parse_content_length(resp)
        if advertised is not None and advertised != (offset - header) + length:
            raise FetchError("changed", "the archive is not the one the catalog indexed")
        head = read_exact(resp, offset - header, NetClock(MAX_HEADER_TIME))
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
        clock = NetClock(min(MAX_TRANSFER_TIME, TRANSFER_GRACE + length / MIN_RATE))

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
            piece = _read_chunk(resp, min(CHUNK, left), clock)
            if not piece:
                raise FetchError("offline", "the transfer ended early")
            left -= len(piece)
            if counter is not None:
                counter[0] += len(piece)
            if inflate is None:
                out = take(piece)
                if out:
                    yield out
                elif drop:
                    yield b""
                continue
            buf = piece
            yielded = False
            while True:
                limit = min(CHUNK, size - total + 1)
                try:
                    data = inflate.decompress(buf, limit)
                except zlib.error:
                    raise FetchError("changed", "the archive's bytes would not unpack")
                out = take(data)
                if out:
                    yielded = True
                    yield out
                buf = inflate.unconsumed_tail
                if buf:
                    continue
                if len(data) == limit and not inflate.eof:
                    continue
                break
            if not yielded and drop:
                yield b""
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
        if _read_chunk(resp, 1, clock):
            raise FetchError("changed", "the archive response had trailing bytes")
        spec["verified"] = True


# ---- features ----------------------------------------------------------------------

def quantize(db):
    """A level in dBFS as a byte: 0 is -84 dB or quieter, 255 is full scale."""
    if not math.isfinite(db):
        return 255 if db > 0 else 0
    if db < -84.0:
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
        cur = [self.FLOOR if not math.isfinite(b) else max(self.FLOOR, min(0.0, b)) for b in bands]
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
        elif "RMS_level=" in line and len(values) < 4:
            try:
                v = float(line.rsplit("=", 1)[1])
            except ValueError:
                v = float("-inf")
            values.append(v if math.isfinite(v) else (0.0 if v > 0 else float("-inf")))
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

    def __init__(self, fmt="mp3", trim=0):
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
        filters = (f"atrim=start={trim:.6f},asetpts=PTS-STARTPTS," if trim else "") + ANALYSIS
        cmd = [exe, "-nostdin", "-hide_banner", "-loglevel", "error", "-threads", "1",
               "-protocol_whitelist", "pipe", "-f", fmt, "-i", "pipe:0",
               "-vn", "-sn", "-dn", "-filter_complex", filters, "-f", "null", "-"]
        nice_exe = shutil.which("nice")
        if nice_exe:
            cmd = [nice_exe, "-n", "15"] + cmd
        setpriv_exe = shutil.which("setpriv")
        if setpriv_exe:
            cmd = [setpriv_exe, "--pdeathsig", "TERM"] + cmd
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

    def _bounded_lines(self):
        while not self.dead.is_set():
            raw = self.proc.stdout.readline(MAX_STAT_LINE + 1)
            if not raw:
                break
            if len(raw) > MAX_STAT_LINE and not raw.endswith(b"\n"):
                self._abort("unexpected analysis output")
                break
            yield raw.decode("ascii", "replace")

    def _read(self):
        batch, index = [], 0
        try:
            for row in frames_from_stats(self._bounded_lines()):
                if self.dead.is_set():
                    break
                if index + len(batch) >= MAX_FRAMES:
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

    def finish(self, wait=30, stop=None):
        if not self.proc:
            return
        self._end.set()
        deadline = time.monotonic() + wait
        while self.reader.is_alive():
            if stop and stop.is_set():
                self.kill()
                return
            rem = deadline - time.monotonic()
            if rem <= 0:
                self._abort("the analysis timed out")
                return
            self.reader.join(min(0.1, rem))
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

def _check_private_dir(fd):
    st = os.fstat(fd)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or (st.st_mode & 0o077):
        raise ValueError("runtime directory must be private and owned by this user")


def open_runtime_dir(runtime_root, out_path):
    """Open the FIFO parent directory safely beneath runtime_root without following symlinks."""
    if not runtime_root or not os.path.isabs(runtime_root):
        raise ValueError("the pipe must live under XDG_RUNTIME_DIR")
    if not out_path or not os.path.isabs(out_path):
        raise ValueError("the pipe path must be absolute")
    rel = os.path.relpath(out_path, runtime_root)
    parts = rel.split(os.sep)
    if not parts or parts[0] in ("", ".", "..") or any(p in ("", ".", "..") for p in parts):
        raise ValueError("the pipe must live under XDG_RUNTIME_DIR")
    dir_parts, name = parts[:-1], parts[-1]
    dfd = None
    try:
        dfd = os.open(runtime_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        _check_private_dir(dfd)
        for part in dir_parts:
            try:
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dfd)
            except FileNotFoundError:
                os.mkdir(part, 0o700, dir_fd=dfd)
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dfd)
            os.close(dfd)
            dfd = next_fd
            _check_private_dir(dfd)
        try:
            st = os.lstat(name, dir_fd=dfd)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISFIFO(st.st_mode):
                raise ValueError("something that is not a pipe is in the way")
        return dfd, name
    except Exception:
        if dfd is not None:
            os.close(dfd)
        raise


def open_pipe(dfd, name, fifo_id, wait=None, alive=lambda: True):
    """Open the named pipe for non-blocking writes once the player has it open for reading."""
    deadline = time.monotonic() + (OPEN_WAIT if wait is None else wait)
    while alive():
        try:
            fd = os.open(name, os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=dfd)
        except OSError as e:
            if e.errno != errno.ENXIO:
                raise FetchError("player", "could not open the stream")
            if time.monotonic() > deadline:
                raise FetchError("player", "the player never opened the stream")
            time.sleep(0.01)
            continue
        st = os.fstat(fd)
        if not stat.S_ISFIFO(st.st_mode) or st.st_uid != os.getuid() or (st.st_dev, st.st_ino) != fifo_id:
            os.close(fd)
            raise FetchError("player", "the pipe changed before it opened")
        return fd
    raise FetchError("player", "stopped")


def run(spec, out, analyze, source=None, dir_fd=None, name=None):
    """Fetch `spec` into the pipe at `out`. Returns the process exit code."""
    started = time.monotonic()
    stop, halt, done = threading.Event(), threading.Event(), threading.Event()
    net_since = [0.0]

    def on_term(*_):
        stop.set()
        halt.set()

    prev_term = None
    if threading.current_thread() is threading.main_thread():
        prev_term = signal.signal(signal.SIGTERM, on_term)

    owns_dfd = dir_fd is None
    dfd = dir_fd
    fifo_name = name
    fifo_id = None
    analyzer = None
    fd, sent, code = None, 0, 0
    chunks, failure, wire = queue.Queue(maxsize=QUEUE_CHUNKS), [], [0]

    try:
        if dfd is None:
            parent = os.path.dirname(os.path.abspath(out))
            fifo_name = os.path.basename(out)
            os.makedirs(parent, mode=0o700, exist_ok=True)
            dfd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            _check_private_dir(dfd)
        try:
            existing = os.lstat(fifo_name, dir_fd=dfd)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISFIFO(existing.st_mode):
                raise ValueError("something that is not a pipe is in the way")
            os.unlink(fifo_name, dir_fd=dfd)
        os.mkfifo(fifo_name, 0o600, dir_fd=dfd)
        fifo_st = os.lstat(fifo_name, dir_fd=dfd)
        fifo_id = (fifo_st.st_dev, fifo_st.st_ino)

        analyzer = Analyzer(spec.get("format", "mp3"), spec.get("trim", 0)) if analyze else None

        def download():
            gen = None
            try:
                gen = source(spec) if source else (track_zip if spec["kind"] == "zip" else track_url)(spec, counter=wire)
                while not halt.is_set():
                    net_since[0] = time.monotonic()
                    try:
                        piece = next(gen)
                    except StopIteration:
                        break
                    finally:
                        net_since[0] = 0.0
                    if halt.is_set():
                        return
                    if not piece:
                        continue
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
                net_since[0] = 0.0
                if gen is not None and hasattr(gen, "close"):
                    try:
                        gen.close()
                    except Exception:
                        pass
                done.set()

        say(ev="ready")
        worker = threading.Thread(target=download, daemon=True)
        worker.start()

        try:
            fd = open_pipe(dfd, fifo_name, fifo_id, alive=lambda: not stop.is_set())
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
                        since = net_since[0]
                        if since and (time.monotonic() - since) > STALL_LIMIT:
                            halt.set()
                            failure.append(("offline", "the source stalled"))
                            break
                        continue
                view = memoryview(piece)
                stalled = False
                while view and not stop.is_set():
                    events = poller.poll(100)
                    if not events:
                        since = net_since[0]
                        if since and (time.monotonic() - since) > STALL_LIMIT:
                            halt.set()
                            failure.append(("offline", "the source stalled"))
                            stalled = True
                            break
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
                if stalled:
                    break
        except BrokenPipeError:
            stop.set()            # the player moved on; nothing is wrong
            halt.set()
        except FetchError as e:
            halt.set()
            if not stop.is_set():
                failure.append((e.kind, e.detail))
        except OSError:
            halt.set()
            if not stop.is_set():
                failure.append(("player", "the stream failed"))
        finally:
            halt.set()
            if failure and not stop.is_set():
                kind, detail = failure[0]
                if analyzer:
                    analyzer.kill()
                say(ev="error", kind=kind, detail=detail, bytes=sent)
            if fd is not None:
                os.close(fd)
                fd = None
            if fifo_id is not None and dfd is not None:
                try:
                    cur = os.lstat(fifo_name, dir_fd=dfd)
                    if (cur.st_dev, cur.st_ino) == fifo_id:
                        os.unlink(fifo_name, dir_fd=dfd)
                except OSError:
                    pass
                fifo_id = None

        if failure and not stop.is_set():
            return EXIT.get(failure[0][0], 5)
        if stop.is_set():
            if analyzer:
                analyzer.kill()
            return 0
        if analyzer:
            analyzer.finish(stop=stop)
        if stop.is_set():
            return 0
        say(ev="done", bytes=sent, wire=wire[0], verified=spec.get("verified"),
            ms=int((time.monotonic() - started) * 1000), cost=cost())
        return code
    finally:
        halt.set()
        if analyzer:
            analyzer.kill()
        if fifo_id is not None and dfd is not None:
            try:
                cur = os.lstat(fifo_name, dir_fd=dfd)
                if (cur.st_dev, cur.st_ino) == fifo_id:
                    os.unlink(fifo_name, dir_fd=dfd)
            except OSError:
                pass
        if owns_dfd and dfd is not None:
            os.close(dfd)
        if prev_term is not None:
            signal.signal(signal.SIGTERM, prev_term)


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
    dfd = None
    try:
        spec = validate_spec(json.loads(args.spec))
        runtime = os.environ.get("XDG_RUNTIME_DIR", "")
        dfd, fifo_name = open_runtime_dir(runtime, args.out)
    except (ValueError, TypeError, OSError) as e:
        if dfd is not None:
            os.close(dfd)
        say(ev="error", kind="source", detail=f"bad request: {e}"[:120])
        return 5
    try:
        return run(spec, args.out, args.analyze, dir_fd=dfd, name=fifo_name)
    finally:
        os.close(dfd)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
