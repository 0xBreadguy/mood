"""The catalog generator and the track fetcher, checked with no network and no player.

A small ZIP is built in memory and served by a stand-in for the HTTP layer that honours
byte ranges the way the real servers were seen to.

    python3 -m unittest discover -s test
"""
import hashlib, http.server, importlib.util, io, json, os, shutil, signal, socket, ssl, struct, subprocess, sys, tempfile
import threading, time, unittest, zipfile, zlib
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


catalog = load("build_catalog", "tools/build_catalog.py")
fetch = load("mood_fetch", "plugin/bin/mood_fetch.py")


def noise(n, seed):
    """Bytes that barely compress, like audio."""
    out, x = bytearray(), seed
    for _ in range(n):
        x = (x * 1103515245 + 12345) & 0x7FFFFFFF
        out.append((x >> 16) & 0xFF)
    return bytes(out)


TRACKS = {
    "calm/first-light.mp3": noise(40000, 1) + b"\x00" * 9000,
    "calm/second-wind.mp3": noise(70000, 2),
    "busy/third-rail.mp3": noise(30000, 3),
}


def make_zip(stored=()):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in TRACKS.items():
            z.writestr(zipfile.ZipInfo(name), data,
                       zipfile.ZIP_STORED if name in stored else zipfile.ZIP_DEFLATED)
    return buf.getvalue()


class Response:
    """Enough of an HTTP response for both tools."""

    def __init__(self, body, status=200, headers=None, cut=None):
        self.body, self.status, self.headers, self.pos = body, status, headers or {}, 0
        self.cut = cut

    def read(self, n=-1):
        end = len(self.body) if self.cut is None else min(len(self.body), self.cut)
        n = end - self.pos if n is None or n < 0 else min(n, end - self.pos)
        piece = self.body[self.pos:self.pos + n]
        self.pos += n
        return piece

    read1 = read

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class Server:
    def __init__(self, files, ranges=True, cut=None):
        self.files, self.ranges, self.cut, self.requests = files, ranges, cut, []

    def open(self, url, start=None, end=None):
        self.requests.append((url, start, end))
        body = self.files[url]
        if start is None or not self.ranges:
            return Response(body, 200, {"Content-Length": str(len(body))}, self.cut)
        end = len(body) - 1 if end is None else end
        return Response(body[start:end + 1], 206, {"Content-Range": f"bytes {start}-{end}/{len(body)}"}, self.cut)

    def get(self, url, start=None, end=None):
        """The generator's fetch(): (body, headers)."""
        r = self.open(url, start, end)
        return r.read(), r.headers


ZIP_URL = "https://github.com/btahir/open-lofi/releases/download/v1.0.0/openlofi.zip"


def openlofi_server(archive):
    listing = {"name": "OpenLo-Fi", "categories": [{"slug": "calm", "label": "Calm & Quiet", "trackCount": 2},
                                                   {"slug": "busy", "label": "Busy", "trackCount": 1}],
               "tracks": [{"title": "First Light", "filename": "first-light.mp3", "category": "calm"},
                          {"title": "Second <b>Wind</b>", "filename": "second-wind.mp3", "category": "calm"},
                          {"title": "Third Rail", "filename": "third-rail.mp3", "category": "busy"}]}
    api = "https://api.github.com/repos/btahir/open-lofi"
    return Server({
        f"{api}/commits/main": json.dumps({"sha": "abc123"}).encode(),
        f"{api}/releases/tags/v1.0.0": json.dumps({"assets": [{"id": 9, "name": "openlofi.zip", "size": len(archive),
                                                               "updated_at": "2026-03-14T20:20:27Z", "digest": "sha256:00",
                                                               "browser_download_url": ZIP_URL}]}).encode(),
        "https://raw.githubusercontent.com/btahir/open-lofi/abc123/catalog.json": json.dumps(listing).encode(),
        ZIP_URL: archive,
    })


IA_META = {
    "metadata": {"title": "Somebody · Slow", "creator": "Somebody", "subject": ["Slow", "x"],
                 "licenseurl": "https://creativecommons.org/publicdomain/zero/1.0/", "uploader": "person@example.org"},
    "item_last_updated": 1792473632,
    "files": [
        {"name": "A Song.mp3", "source": "original", "size": "2000", "length": "131.95", "crc32": "C8DA0601", "title": "A Song"},
        {"name": "A Song.png", "source": "derivative", "size": "10"},
        {"name": "No Length.mp3", "source": "original", "size": "3000", "crc32": "00000001"},
    ],
}


class ZipIndex(unittest.TestCase):
    def test_index_matches_what_zipfile_wrote(self):
        archive = make_zip()
        index = catalog.parse_zip_index(archive[-4096:], len(archive))
        with zipfile.ZipFile(io.BytesIO(archive)) as z:
            for info in z.infolist():
                e = index[info.filename]
                self.assertEqual((e["header"], e["length"], e["size"], e["crc32"], e["method"]),
                                 (info.header_offset, info.compress_size, info.file_size, info.CRC, info.compress_type))

    def test_data_offset_is_past_the_header_name_and_extra_field(self):
        archive = make_zip()
        index = catalog.parse_zip_index(archive, len(archive))
        for name, e in index.items():
            start = catalog.local_data_offset(archive[e["header"]:e["header"] + 30 + len(name)], e["header"], name)
            raw = archive[start:start + e["length"]]
            self.assertEqual(zlib.decompressobj(-15).decompress(raw), TRACKS[name])

    def test_a_header_naming_another_file_is_refused(self):
        archive = make_zip()
        e = catalog.parse_zip_index(archive, len(archive))["calm/first-light.mp3"]
        with self.assertRaises(catalog.CatalogError):
            catalog.local_data_offset(archive[e["header"]:e["header"] + 60], e["header"], "calm/second-wind.mp3")

    def test_not_a_zip(self):
        with self.assertRaises(catalog.CatalogError):
            catalog.parse_zip_index(b"x" * 500, 500)


class Generator(unittest.TestCase):
    def test_open_lofi_tracks_point_into_the_archive(self):
        archive = make_zip()
        source, archives, cats, tracks = catalog.openlofi(openlofi_server(archive).get)
        self.assertEqual([t["id"] for t in tracks], ["open-lofi:calm:first-light", "open-lofi:calm:second-wind",
                                                     "open-lofi:busy:third-rail"])
        self.assertEqual(archives, [{"id": "open-lofi-v1.0.0", "url": ZIP_URL, "size": len(archive)}])
        self.assertEqual(source["revision"]["repositoryCommit"], "abc123")
        for t in tracks:
            loc = t["location"]
            data = zlib.decompressobj(-15).decompress(archive[loc["offset"]:loc["offset"] + loc["length"]])
            self.assertEqual(data, TRACKS[loc["name"]])
            self.assertEqual(loc["crc32"], f"{zlib.crc32(data):08x}")
            self.assertEqual(t["size"], len(data))
            self.assertIsNone(t["seconds"], "the collection gives no lengths")
        self.assertNotIn("<", tracks[1]["title"])

    def test_no_whole_archive_is_ever_requested(self):
        server = openlofi_server(make_zip())
        catalog.openlofi(server.get)
        for url, start, end in server.requests:
            if url == ZIP_URL:
                self.assertIsNotNone(start)
        asked = sum(end - start + 1 for url, start, end in server.requests if url == ZIP_URL)
        self.assertLess(asked, 70000, "only the index and the small headers")

    def test_internet_archive_item(self):
        source, cat, tracks = catalog.archive_item("somebody-slow", IA_META)
        self.assertEqual(cat, {"id": "slow", "source": "somebody-slow", "label": "Slow"})
        self.assertEqual([t["id"] for t in tracks], ["ia:somebody-slow:a-song", "ia:somebody-slow:no-length"])
        self.assertEqual(tracks[0]["location"], {"kind": "url", "crc32": "c8da0601",
                                                 "url": "https://archive.org/download/somebody-slow/A%20Song.mp3"})
        self.assertEqual((tracks[0]["seconds"], tracks[1]["seconds"]), (131.95, None))
        self.assertEqual(source["revision"], {"itemLastUpdated": 1792473632})
        self.assertNotIn("example.org", json.dumps([source, cat, tracks]), "the uploader's address is not copied")

    def test_an_item_that_is_not_cc0_is_refused(self):
        meta = json.loads(json.dumps(IA_META))
        meta["metadata"]["licenseurl"] = "https://creativecommons.org/licenses/by-nc/4.0/"
        with self.assertRaises(catalog.CatalogError):
            catalog.archive_item("somebody-slow", meta)

    def test_mood_audio_checks_the_pin_and_license_and_reuses_categories(self):
        index = {"version": 1, "release": catalog.MOOD_AUDIO_TAG, "creator": "mood-audio",
                 "license": "CC0-1.0", "licenseUrl": catalog.CC0,
                 "categories": {"orbit": "Orbit", "chillhop": "Chillhop"},
                 "tracks": [{"id": "mood-audio:one", "category": "chillhop", "title": "One",
                             "file": "one.mp3", "size": 3000, "seconds": 125, "crc32": "12345678"}]}
        raw = json.dumps(index).encode()
        get = lambda url: (raw, {})
        with self.assertRaisesRegex(catalog.CatalogError, "index changed"):
            catalog.mood_audio(get, {"chillhop"})
        with mock.patch.object(catalog, "MOOD_AUDIO_SHA256", hashlib.sha256(raw).hexdigest()):
            _, cats, tracks = catalog.mood_audio(get, {"chillhop"})
        self.assertEqual([c["id"] for c in cats], ["orbit"])
        self.assertEqual(tracks[0]["category"], "chillhop")
        index["license"] = "CC-BY-4.0"
        raw = json.dumps(index).encode()
        with mock.patch.object(catalog, "MOOD_AUDIO_SHA256", hashlib.sha256(raw).hexdigest()):
            with self.assertRaisesRegex(catalog.CatalogError, "CC0"):
                catalog.mood_audio(get, {"chillhop"})

    def test_mood_audio_supports_ogg_and_bounded_gain_db(self):
        index = {"version": 1, "release": catalog.MOOD_AUDIO_TAG, "creator": "mood-audio",
                 "license": "CC0-1.0", "licenseUrl": catalog.CC0,
                 "categories": {"nature": "Nature", "orbit": "Orbit"},
                 "tracks": [
                     {"id": "mood-audio:soft-rain", "category": "nature", "title": "Soft Rain",
                      "file": "soft-rain.ogg", "format": "ogg", "gainDb": -1.5,
                      "size": 900000, "seconds": 90, "crc32": "12345678"},
                     {"id": "mood-audio:drift", "category": "orbit", "title": "Drift",
                      "file": "drift.mp3", "gainDb": 0.0,
                      "size": 3000000, "seconds": 150, "crc32": "87654321"},
                 ]}
        raw = json.dumps(index).encode()
        with mock.patch.object(catalog, "MOOD_AUDIO_SHA256", hashlib.sha256(raw).hexdigest()):
            _, _, tracks = catalog.mood_audio(lambda _url: (raw, {}), set())
        self.assertEqual(tracks[0]["format"], "ogg")
        self.assertEqual(tracks[0]["gainDb"], -1.5)
        self.assertNotIn("format", tracks[1])
        self.assertNotIn("gainDb", tracks[1])
        index["tracks"][0]["gainDb"] = 25
        bad = json.dumps(index).encode()
        with mock.patch.object(catalog, "MOOD_AUDIO_SHA256", hashlib.sha256(bad).hexdigest()):
            with self.assertRaisesRegex(catalog.CatalogError, "gainDb"):
                catalog.mood_audio(lambda _url: (bad, {}), set())

    def test_nature_selection_requires_pinned_cc0_field_recordings(self):
        raw = json.dumps({"sounds": [{"sound_id": key, "license": "CC-BY-4.0"}
                                    for key in catalog.NATURE_SELECTION]}).encode()
        with self.assertRaisesRegex(catalog.CatalogError, "index changed"):
            catalog.nature_recordings(lambda url: (raw, {}))
        with mock.patch.object(catalog, "NATURE_SHA256", hashlib.sha256(raw).hexdigest()):
            with self.assertRaisesRegex(catalog.CatalogError, "CC0"):
                catalog.nature_recordings(lambda url: (raw, {}))

    def test_the_catalog_in_the_repo_is_valid_and_dump_round_trips(self):
        with open(os.path.join(ROOT, "catalog", "catalog.json"), encoding="utf-8") as f:
            text = f.read()
        with open(os.path.join(ROOT, "catalog", "categories.json"), encoding="utf-8") as f:
            names = json.load(f)
        doc = json.loads(text)
        summary = catalog.validate(doc, names)
        self.assertEqual((summary["tracks"], summary["categories"]), (547, 19))
        self.assertEqual(catalog.dump(doc), text, "the file is exactly what the generator writes")
        self.assertNotIn("@", text, "no addresses")

    def test_validation_catches_a_range_outside_the_archive(self):
        archive = make_zip()
        source, archives, cats, tracks = catalog.openlofi(openlofi_server(archive).get)
        for c in cats:
            c["tracks"] = sum(1 for t in tracks if t["category"] == c["id"])
        doc = {"version": 1, "sources": [source], "archives": archives, "categories": cats, "tracks": tracks}
        catalog.validate(doc)
        tracks[0]["location"]["length"] = len(archive)
        with self.assertRaises(catalog.CatalogError):
            catalog.validate(doc)


def zip_spec(archive, name, **over):
    index = catalog.parse_zip_index(archive, len(archive))
    e = index[name]
    offset = catalog.local_data_offset(archive[e["header"]:e["header"] + 30 + len(name)], e["header"], name)
    spec = {"kind": "zip", "url": ZIP_URL, "archive_size": len(archive), "name": name, "header": e["header"],
            "offset": offset, "length": e["length"], "method": e["method"], "crc32": f"{e['crc32']:08x}",
            "size": e["size"], "start": 0.0}
    spec.update(over)
    return spec


class Slice(unittest.TestCase):
    def test_a_track_comes_out_of_the_zip_whole_and_verified(self):
        archive = make_zip()
        server = Server({ZIP_URL: archive})
        for name, data in TRACKS.items():
            spec = zip_spec(archive, name)
            self.assertEqual(b"".join(fetch.track_zip(spec, server.open)), data)
            self.assertTrue(spec["verified"])
        self.assertEqual(len(server.requests), 3, "one request per track")
        for _, start, end in server.requests:
            self.assertLess(end - start, 80000)

    def test_a_stored_member_needs_no_unpacking(self):
        archive = make_zip(stored=("busy/third-rail.mp3",))
        spec = zip_spec(archive, "busy/third-rail.mp3")
        self.assertEqual(spec["method"], 0)
        self.assertEqual(b"".join(fetch.track_zip(spec, Server({ZIP_URL: archive}).open)), TRACKS["busy/third-rail.mp3"])

    def test_bytes_are_handed_on_as_they_arrive(self):
        archive = make_zip()
        pieces = list(fetch.track_zip(zip_spec(archive, "calm/second-wind.mp3"), Server({ZIP_URL: archive}).open))
        self.assertGreater(len(pieces), 1)

    def test_a_changed_archive_is_noticed_before_anything_is_played(self):
        archive = make_zip()
        spec = zip_spec(archive, "calm/first-light.mp3")
        grown = archive + b"extra"
        with self.assertRaises(fetch.FetchError) as cm:
            next(fetch.track_zip(dict(spec), Server({ZIP_URL: grown}).open))
        self.assertEqual(cm.exception.kind, "changed")
        other = dict(zip_spec(archive, "calm/second-wind.mp3"), name="calm/first-light.mp3")
        with self.assertRaises(fetch.FetchError) as cm:
            next(fetch.track_zip(other, Server({ZIP_URL: archive}).open))
        self.assertEqual(cm.exception.kind, "changed")

    def test_a_wrong_checksum_is_reported(self):
        archive = make_zip()
        spec = zip_spec(archive, "calm/first-light.mp3", crc32="deadbeef")
        with self.assertRaises(fetch.FetchError) as cm:
            list(fetch.track_zip(spec, Server({ZIP_URL: archive}).open))
        self.assertEqual(cm.exception.kind, "changed")

    def test_a_server_that_ignores_ranges_is_refused_rather_than_downloaded(self):
        archive = make_zip()
        with self.assertRaises(fetch.FetchError) as cm:
            next(fetch.track_zip(zip_spec(archive, "calm/first-light.mp3"), Server({ZIP_URL: archive}, ranges=False).open))
        self.assertEqual(cm.exception.kind, "source")

    def test_a_transfer_that_stops_short_is_offline_not_a_bad_source(self):
        archive = make_zip()
        with self.assertRaises(fetch.FetchError) as cm:
            list(fetch.track_zip(zip_spec(archive, "calm/second-wind.mp3"), Server({ZIP_URL: archive}, cut=20000).open))
        self.assertEqual(cm.exception.kind, "offline")

    def test_resuming_part_way_skips_the_start(self):
        archive = make_zip()
        name = "calm/second-wind.mp3"
        got = b"".join(fetch.track_zip(zip_spec(archive, name, start=0.5), Server({ZIP_URL: archive}).open))
        self.assertEqual(got, TRACKS[name][len(TRACKS[name]) // 2:])

    def _raw_zip_entry(self, name, comp, size, crc, method=8, flags=0):
        """Build a minimal single-entry local header + payload for edge-case ZIP tests."""
        nb = name.encode("utf-8")
        lh_crc, lh_csize, lh_usize = (0, 0, 0) if (flags & 0x08) else (crc, len(comp), size)
        head = struct.pack("<IHHHHHIIIHH", 0x04034B50, 20, flags, method, 0, 0,
                           lh_crc, lh_csize, lh_usize, len(nb), 0) + nb
        archive = head + comp
        spec = {"kind": "zip", "url": ZIP_URL, "archive_size": len(archive), "name": name,
                "header": 0, "offset": len(head), "length": len(comp), "method": method,
                "crc32": f"{crc:08x}", "size": size, "start": 0.0}
        return archive, spec

    def test_a_member_that_unpacks_past_its_recorded_size_is_cut_off(self):
        payload = b"\x00" * (8 * 1024 * 1024)
        comp = zlib.compressobj(9, zlib.DEFLATED, -15)
        deflated = comp.compress(payload) + comp.flush()
        # Use data-descriptor flag (0x08) so local header sizes are 0 and streaming decompression is exercised.
        archive, spec = self._raw_zip_entry("calm/bomb.mp3", deflated, size=40000, crc=0x12345678, flags=0x08)
        for start in (0.0, 0.5):
            with self.subTest(start=start):
                yielded = []
                with self.assertRaises(fetch.FetchError) as cm:
                    for piece in fetch.track_zip(dict(spec, start=start), Server({ZIP_URL: archive}).open):
                        self.assertLessEqual(len(piece), fetch.CHUNK)
                        yielded.append(piece)
                self.assertEqual(cm.exception.kind, "changed")
                self.assertLessEqual(sum(len(p) for p in yielded), 40000)

    def test_no_single_unpack_call_is_unbounded(self):
        payload = b"\x00" * (fetch.CHUNK * 5 + 123)
        comp = zlib.compressobj(9, zlib.DEFLATED, -15)
        deflated = comp.compress(payload) + comp.flush()
        archive, spec = self._raw_zip_entry("calm/zeros.mp3", deflated, size=len(payload),
                                            crc=zlib.crc32(payload), flags=0x08)
        real_decomp = zlib.decompressobj
        max_out = [0]

        class CheckedInflate:
            def __init__(self, wbits):
                self._d = real_decomp(wbits)

            def decompress(self, data, max_length=0):
                assert 0 < max_length <= fetch.CHUNK, f"unexpected max_length={max_length}"
                out = self._d.decompress(data, max_length)
                max_out[0] = max(max_out[0], len(out))
                return out

            def flush(self, *a):
                raise AssertionError("inflate.flush() must not be called")

            @property
            def unconsumed_tail(self):
                return self._d.unconsumed_tail

            @property
            def unused_data(self):
                return self._d.unused_data

            @property
            def eof(self):
                return self._d.eof

        with mock.patch.object(fetch.zlib, "decompressobj", side_effect=CheckedInflate):
            s = dict(spec)
            pieces = list(fetch.track_zip(s, Server({ZIP_URL: archive}).open))
            self.assertEqual(b"".join(pieces), payload)
            self.assertTrue(s["verified"])
            self.assertLessEqual(max_out[0], fetch.CHUNK)
            self.assertGreater(len(pieces), 1)
            half = b"".join(fetch.track_zip(dict(spec, start=0.5), Server({ZIP_URL: archive}).open))
            self.assertEqual(half, payload[len(payload) // 2:])

    def test_trailing_or_truncated_deflate_streams_are_changed(self):
        payload = b"hello world" * 100
        comp = zlib.compressobj(9, zlib.DEFLATED, -15)
        deflated = comp.compress(payload) + comp.flush()
        # Trailing junk inside declared member length
        archive, spec = self._raw_zip_entry("calm/trail.mp3", deflated + b"JUNK", size=len(payload),
                                            crc=zlib.crc32(payload), flags=0x08)
        with self.assertRaises(fetch.FetchError) as cm:
            list(fetch.track_zip(spec, Server({ZIP_URL: archive}).open))
        self.assertEqual(cm.exception.kind, "changed")
        # Truncated deflate stream (missing EOB) whose decoded prefix matches size & CRC
        trunc = deflated[:-2]
        prefix = zlib.decompressobj(-15).decompress(trunc)
        archive2, spec2 = self._raw_zip_entry("calm/trunc.mp3", trunc, size=len(prefix),
                                              crc=zlib.crc32(prefix), flags=0x08)
        with self.assertRaises(fetch.FetchError) as cm:
            list(fetch.track_zip(spec2, Server({ZIP_URL: archive2}).open))
        self.assertEqual(cm.exception.kind, "changed")

    def test_local_header_mismatches_and_wrong_range_end_are_refused(self):
        archive = make_zip()
        spec = zip_spec(archive, "calm/first-light.mp3")
        # Wrong local header method / size / CRC caught before byte 0
        with self.assertRaises(fetch.FetchError) as cm:
            next(fetch.track_zip(dict(spec, size=spec["size"] + 1), Server({ZIP_URL: archive}).open))
        self.assertEqual(cm.exception.kind, "changed")
        # Wrong 206 range end
        class ShortRange(Server):
            def open(self, url, start=None, end=None):
                body = self.files[url]
                return Response(body[start:end], 206, {"Content-Range": f"bytes {start}-{end - 1}/{len(body)}"})
        with self.assertRaises(fetch.FetchError) as cm:
            next(fetch.track_zip(dict(spec), ShortRange({ZIP_URL: archive}).open))
        self.assertEqual(cm.exception.kind, "changed")

        # 206 without Content-Length carrying extra trailing bytes past the requested range
        class TrailingZipBody(Server):
            def open(self, url, start=None, end=None):
                body = self.files[url]
                return Response(body[start:end + 1] + b"EXTRA", 206,
                                {"Content-Range": f"bytes {start}-{end}/{len(body)}"})
        with self.assertRaises(fetch.FetchError) as cm:
            list(fetch.track_zip(dict(spec), TrailingZipBody({ZIP_URL: archive}).open))
        self.assertEqual(cm.exception.kind, "changed")

        # Multi-header Content-Encoding (identity + gzip) and conflicting Content-Length
        class MultiHeaders:
            def __init__(self, pairs):
                self._pairs = pairs

            def get(self, name, default=None):
                for k, v in self._pairs:
                    if k.lower() == name.lower():
                        return v
                return default

            def get_all(self, name):
                return [v for k, v in self._pairs if k.lower() == name.lower()]

        self.assertFalse(fetch._check_identity_encoding(MultiHeaders([("Content-Encoding", "identity"), ("Content-Encoding", "gzip")])))
        self.assertTrue(fetch._check_identity_encoding(MultiHeaders([("Content-Encoding", "identity")])))
        bad_cl_resp = Response(b"abc", 206, MultiHeaders([("Content-Length", "3"), ("Content-Length", "99")]))
        with self.assertRaises(fetch.FetchError) as cm:
            fetch._parse_content_length(bad_cl_resp)
        self.assertEqual(cm.exception.kind, "changed")

        class TimeoutResp:
            def read1(self, n):
                raise TimeoutError("timed out")
        with self.assertRaises(fetch.FetchError) as cm:
            fetch._read_chunk(TimeoutResp(), 16, fetch.NetClock(1.0))
        self.assertEqual(cm.exception.kind, "offline")


class Direct(unittest.TestCase):
    URL = "https://archive.org/download/item/A%20Song.mp3"
    DATA = noise(90000, 7)

    def spec(self, **over):
        return dict({"kind": "url", "url": self.URL, "size": len(self.DATA),
                     "crc32": f"{zlib.crc32(self.DATA):08x}", "start": 0.0}, **over)

    def test_a_direct_link_is_fetched_whole_and_verified(self):
        spec, wire = self.spec(), [0]
        self.assertEqual(b"".join(fetch.track_url(spec, Server({self.URL: self.DATA}).open, wire)), self.DATA)
        self.assertTrue(spec["verified"])
        self.assertEqual(wire[0], len(self.DATA), "data used is the track and nothing more")

    def test_a_different_file_at_the_link_is_refused_up_front(self):
        with self.assertRaises(fetch.FetchError) as cm:
            next(fetch.track_url(self.spec(size=5), Server({self.URL: self.DATA}).open))
        self.assertEqual(cm.exception.kind, "changed")

    def test_a_file_that_runs_past_its_recorded_size_is_cut_off(self):
        class Endless(Server):
            def open(self, url, start=None, end=None):
                return Response(self.files[url], 200, {})          # no Content-Length to check
        with self.assertRaises(fetch.FetchError) as cm:
            list(fetch.track_url(self.spec(size=5000), Endless({self.URL: self.DATA}).open))
        self.assertEqual(cm.exception.kind, "changed")

    def test_same_size_wrong_bytes_raises_changed(self):
        spec = self.spec(crc32="deadbeef")
        with self.assertRaises(fetch.FetchError) as cm:
            list(fetch.track_url(spec, Server({self.URL: self.DATA}).open))
        self.assertEqual(cm.exception.kind, "changed")

    def test_resuming_asks_only_for_the_rest(self):
        server, wire = Server({self.URL: self.DATA}), [0]
        got = b"".join(fetch.track_url(self.spec(start=0.5), server.open, wire))
        self.assertEqual(got, self.DATA[45000:])
        self.assertEqual(server.requests, [(self.URL, 45000, None)])
        self.assertEqual(wire[0], 45000)

    def test_resuming_against_a_server_without_ranges_still_starts_in_the_right_place(self):
        got = b"".join(fetch.track_url(self.spec(start=0.5), Server({self.URL: self.DATA}, ranges=False).open))
        self.assertEqual(got, self.DATA[45000:])

    def test_a_short_transfer_is_offline(self):
        with self.assertRaises(fetch.FetchError) as cm:
            list(fetch.track_url(self.spec(), Server({self.URL: self.DATA}, cut=1000).open))
        self.assertEqual(cm.exception.kind, "offline")

    def test_resumed_direct_transfer_enforces_exact_tail_size_and_range(self):
        with self.assertRaises(fetch.FetchError) as cm:
            list(fetch.track_url(self.spec(start=0.5), Server({self.URL: self.DATA}, cut=1000).open))
        self.assertEqual(cm.exception.kind, "offline")

        class BadRangeEnd(Server):
            def open(self, url, start=None, end=None):
                body = self.files[url]
                return Response(body[start:len(body) - 1], 206,
                                {"Content-Range": f"bytes {start}-{len(body) - 2}/{len(body)}"})
        with self.assertRaises(fetch.FetchError) as cm:
            next(fetch.track_url(self.spec(start=0.5), BadRangeEnd({self.URL: self.DATA}).open))
        self.assertEqual(cm.exception.kind, "changed")

        class OverlongTail(Server):
            def open(self, url, start=None, end=None):
                body = self.files[url]
                return Response(body[start:] + b"extra", 206,
                                {"Content-Range": f"bytes {start}-{len(body) - 1}/{len(body)}"})
        with self.assertRaises(fetch.FetchError) as cm:
            list(fetch.track_url(self.spec(start=0.5), OverlongTail({self.URL: self.DATA}).open))
        self.assertEqual(cm.exception.kind, "changed")

        class BadLengthHeader(Server):
            def open(self, url, start=None, end=None):
                return Response(self.files[url], 200, {"Content-Length": "bogus"})
        with self.assertRaises(fetch.FetchError) as cm:
            next(fetch.track_url(self.spec(), BadLengthHeader({self.URL: self.DATA}).open))
        self.assertEqual(cm.exception.kind, "changed")

        # Range-ignored 200 fallback reads the whole file and enforces its CRC
        spec = self.spec(start=0.5, crc32="deadbeef")
        with self.assertRaises(fetch.FetchError) as cm:
            list(fetch.track_url(spec, Server({self.URL: self.DATA}, ranges=False).open))
        self.assertEqual(cm.exception.kind, "changed")

        # 206 with mismatched Content-Length is rejected up front
        class Bad206Length(Server):
            def open(self, url, start=None, end=None):
                body = self.files[url]
                return Response(body[start:], 206,
                                {"Content-Range": f"bytes {start}-{len(body) - 1}/{len(body)}",
                                 "Content-Length": "12"})
        with self.assertRaises(fetch.FetchError) as cm:
            next(fetch.track_url(self.spec(start=0.5), Bad206Length({self.URL: self.DATA}).open))
        self.assertEqual(cm.exception.kind, "changed")

        # Unsolicited 206 when skip == 0 must still validate Content-Range
        class Unsolicited206(Server):
            def open(self, url, start=None, end=None):
                return Response(self.files[url], 206, {"Content-Range": f"bytes 10-{len(self.files[url]) - 1}/{len(self.files[url])}"})
        with self.assertRaises(fetch.FetchError) as cm:
            next(fetch.track_url(self.spec(), Unsolicited206({self.URL: self.DATA}).open))
        self.assertEqual(cm.exception.kind, "changed")


class Failures(unittest.TestCase):
    def test_unreachable_is_offline_and_an_answer_with_an_error_is_the_source(self):
        import urllib.error
        self.assertEqual(fetch.classify(urllib.error.URLError(socket.gaierror(-3, "name resolution")))[0], "offline")
        self.assertEqual(fetch.classify(urllib.error.URLError(OSError(101, "Network is unreachable")))[0], "offline")
        self.assertEqual(fetch.classify(TimeoutError())[0], "offline")
        self.assertEqual(fetch.classify(ConnectionResetError())[0], "offline")
        self.assertEqual(fetch.classify(urllib.error.URLError(ssl.SSLCertVerificationError("bad cert"))),
                         ("source", "TLS verification failed"))
        self.assertEqual(fetch.classify(urllib.error.URLError(ssl.SSLEOFError("eof")))[0], "offline")
        http = urllib.error.HTTPError("https://x", 404, "Not Found", {}, None)
        self.addCleanup(http.close)
        self.assertEqual(fetch.classify(http), ("source", "HTTP 404"))
        self.assertEqual(fetch.classify(fetch.FetchError("changed", "x")), ("changed", "x"))


class Pipe(unittest.TestCase):
    """run() end to end with a stand-in source and a reader standing in for the player."""

    def go(self, source, read=True):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "mood", "1.fifo")
            got, lines = [], []
            real_say = fetch.say
            fetch.say = lambda **m: lines.append(m)

            def reader():
                while not os.path.exists(path):
                    pass
                with open(path, "rb") as f:
                    got.append(f.read() if read else f.read(10))
            t = threading.Thread(target=reader)
            t.start()
            try:
                code = fetch.run({"kind": "url"}, path, analyze=False, source=source)
            finally:
                fetch.say = real_say
            t.join()
            return code, b"".join(got), lines, os.path.exists(path)

    def test_bytes_reach_the_reader_and_the_pipe_is_removed(self):
        data = [noise(50000, 1), noise(50000, 2)]
        code, got, lines, left = self.go(lambda spec: iter(data))
        self.assertEqual((code, got, left), (0, b"".join(data), False))
        self.assertEqual([m["ev"] for m in lines], ["ready", "first", "done"])
        self.assertEqual(lines[-1]["bytes"], 100000)
        self.assertGreaterEqual(lines[-1]["cost"]["peakKb"], 1000, "it says what it cost")

    def test_final_chunk_arriving_right_after_get_timeout_is_not_dropped(self):
        real_queue = fetch.queue.Queue

        class RacyQueue(real_queue):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                self._injected = False

            def get(self, block=True, timeout=None):
                if not self._injected:
                    self._injected = True
                    # Simulate a timeout right before the producer finishes and sets done.
                    time.sleep(0.15)
                    raise fetch.queue.Empty()
                return super().get(block=block, timeout=timeout)

        data = [b"HEAD" * 100, b"TAIL" * 100]
        with mock.patch.object(fetch.queue, "Queue", RacyQueue):
            code, got, lines, left = self.go(lambda spec: iter(data))
        self.assertEqual((code, got, left), (0, b"".join(data), False))
        self.assertEqual(lines[-1]["ev"], "done")
        self.assertEqual(lines[-1]["bytes"], len(b"".join(data)))

    def test_a_failure_part_way_is_reported_with_what_was_sent(self):
        def source(spec):
            yield b"x" * 1000
            raise fetch.FetchError("offline", "the transfer ended early")
        code, got, lines, left = self.go(source)
        self.assertEqual((code, got, left), (2, b"x" * 1000, False))
        self.assertEqual(lines[-1], {"ev": "error", "kind": "offline", "detail": "the transfer ended early", "bytes": 1000})

    def test_a_reader_that_walks_away_is_not_an_error(self):
        closed = threading.Event()

        def source(spec):
            try:
                while True:
                    yield noise(fetch.CHUNK, 3)
            finally:
                closed.set()

        code, got, lines, left = self.go(source, read=False)
        self.assertEqual((code, left), (0, False))
        self.assertNotIn("error", [m["ev"] for m in lines])
        self.assertTrue(closed.wait(2.0), "producer generator was closed on reader departure")

    def test_a_slow_reader_holds_the_download_back(self):
        release = threading.Event()
        opened = threading.Event()
        produced = [0]
        total_chunks = fetch.QUEUE_CHUNKS * 4
        chunk = b"a" * fetch.CHUNK

        def source(spec):
            for _ in range(total_chunks):
                produced[0] += 1
                yield chunk

        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "mood", "1.fifo")
            got, lines = [], []

            def reader():
                while not os.path.exists(path):
                    time.sleep(0.01)
                with open(path, "rb") as f:
                    opened.set()
                    release.wait(5.0)
                    got.append(f.read())

            def monitor():
                opened.wait(5.0)
                time.sleep(0.25)
                self.held_count = produced[0]
                release.set()

            self.held_count = 0
            r = threading.Thread(target=reader)
            m = threading.Thread(target=monitor)
            r.start()
            m.start()
            with mock.patch.object(fetch, "say", side_effect=lambda **msg: lines.append(msg)):
                code = fetch.run({"kind": "url"}, path, analyze=False, source=source)
            r.join(5.0)
            m.join(5.0)
            # Producer may fill QUEUE_CHUNKS plus kernel pipe buffer (~2 chunks) and 1 in-flight piece,
            # well below total_chunks.
            self.assertLessEqual(self.held_count, fetch.QUEUE_CHUNKS + 6)
            self.assertEqual(code, 0)
            self.assertEqual(len(b"".join(got)), total_chunks * fetch.CHUNK)
            self.assertEqual(lines[-1]["ev"], "done")

    def test_a_player_that_never_opens_stops_the_download(self):
        closed = threading.Event()

        def source(spec):
            try:
                while True:
                    yield b"z" * fetch.CHUNK
            finally:
                closed.set()

        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "mood", "1.fifo")
            lines = []
            with mock.patch.object(fetch, "OPEN_WAIT", 0.2), \
                 mock.patch.object(fetch, "say", side_effect=lambda **msg: lines.append(msg)):
                code = fetch.run({"kind": "url"}, path, analyze=False, source=source)
            self.assertEqual(code, 4)
            self.assertFalse(os.path.exists(path))
            self.assertEqual(lines[-1]["ev"], "error")
            self.assertEqual(lines[-1]["kind"], "player")
            self.assertTrue(closed.wait(2.0), "producer stopped after open_pipe timeout")

    def test_source_failure_while_queue_is_full_drains_and_reports_error(self):
        release = threading.Event()
        filled = threading.Event()
        n_chunks = fetch.QUEUE_CHUNKS + 3
        chunk = b"q" * fetch.CHUNK

        def source(spec):
            for i in range(n_chunks):
                if i == fetch.QUEUE_CHUNKS:
                    filled.set()
                yield chunk
            raise fetch.FetchError("offline", "connection dropped")

        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "mood", "1.fifo")
            got, lines = [], []

            def reader():
                while not os.path.exists(path):
                    time.sleep(0.01)
                with open(path, "rb") as f:
                    filled.wait(3.0)
                    release.wait(3.0)
                    got.append(f.read())

            r = threading.Thread(target=reader)
            r.start()
            release.set()
            with mock.patch.object(fetch, "say", side_effect=lambda **msg: lines.append(msg)):
                code = fetch.run({"kind": "url"}, path, analyze=False, source=source)
            r.join(5.0)
            self.assertEqual(code, 2)
            self.assertEqual(len(b"".join(got)), n_chunks * fetch.CHUNK)
            self.assertEqual(lines[-1], {"ev": "error", "kind": "offline",
                                         "detail": "connection dropped", "bytes": n_chunks * fetch.CHUNK})

    def test_sigterm_while_writer_is_stalled_exits_promptly(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "mood", "1.fifo")
            script = (
                "import importlib.util, sys\n"
                f"s = importlib.util.spec_from_file_location('mf', {os.path.join(ROOT, 'plugin/bin/mood_fetch.py')!r})\n"
                "m = importlib.util.module_from_spec(s); s.loader.exec_module(m)\n"
                "def src(spec):\n"
                "    while True:\n"
                "        yield b'x' * m.CHUNK\n"
                f"sys.exit(m.run({{'kind': 'url'}}, {path!r}, False, source=src))\n"
            )
            proc = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True)
            try:
                ready = proc.stdout.readline()
                self.assertIn('"ready"', ready)
                with open(path, "rb") as f:
                    # Do not drain: let writer block on a full pipe buffer.
                    first = proc.stdout.readline()
                    self.assertIn('"first"', first)
                    time.sleep(0.15)
                    t0 = time.monotonic()
                    proc.send_signal(signal.SIGTERM)
                    rc = proc.wait(timeout=3.0)
                    elapsed = time.monotonic() - t0
                out = proc.stdout.read()
                self.assertEqual(rc, 0)
                self.assertLess(elapsed, 2.5)
                self.assertNotIn('"done"', out)
                self.assertFalse(os.path.exists(path))
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=2.0)
                proc.stdout.close()
                proc.stderr.close()


class AnalyzerTests(unittest.TestCase):
    def _run_with_fake_ffmpeg(self, py_code):
        """Return a mock Popen factory running `py_code` under python3."""
        real_popen = subprocess.Popen

        def fake_popen(cmd, **kwargs):
            return real_popen([sys.executable, "-c", py_code], **kwargs)
        return fake_popen

    def test_a_stalled_analysis_is_dropped_not_waited_for(self):
        lines = []
        with mock.patch.object(fetch.shutil, "which", side_effect=lambda x: "/bin/true" if x == "ffmpeg" else None), \
             mock.patch.object(fetch.subprocess, "Popen", side_effect=self._run_with_fake_ffmpeg("import time; time.sleep(30)")), \
             mock.patch.object(fetch, "ANALYZER_WAIT", 0.25), \
             mock.patch.object(fetch, "QUEUE_CHUNKS", 2), \
             mock.patch.object(fetch, "say", side_effect=lambda **msg: lines.append(msg)):
            a = fetch.Analyzer()
            stop = threading.Event()
            t0 = time.monotonic()
            for _ in range(30):
                a.write(b"a" * fetch.CHUNK, stop)
            elapsed = time.monotonic() - t0
            a.finish(wait=1)
        self.assertLess(elapsed, 2.0)
        nofeatures = [m for m in lines if m["ev"] == "nofeatures"]
        self.assertEqual(len(nofeatures), 1)
        self.assertEqual(a.q.qsize(), 0)
        self.assertIsNotNone(a.proc.poll())

    def test_a_crashing_analysis_stops_queueing(self):
        lines = []
        with mock.patch.object(fetch.shutil, "which", side_effect=lambda x: "/bin/true" if x == "ffmpeg" else None), \
             mock.patch.object(fetch.subprocess, "Popen", side_effect=self._run_with_fake_ffmpeg("import sys; sys.exit(1)")), \
             mock.patch.object(fetch, "QUEUE_CHUNKS", 2), \
             mock.patch.object(fetch, "say", side_effect=lambda **msg: lines.append(msg)):
            a = fetch.Analyzer()
            stop = threading.Event()
            for _ in range(20):
                a.write(b"b" * fetch.CHUNK, stop)
                time.sleep(0.01)
            a.finish(wait=2)
        self.assertEqual(a.q.qsize(), 0)
        nofeatures = [m for m in lines if m["ev"] == "nofeatures"]
        self.assertEqual(len(nofeatures), 1)
        self.assertIsNotNone(a.proc.poll())

    def test_a_working_analysis_publishes_its_batches(self):
        lines = []
        script = (
            "import sys; sys.stdin.buffer.read(); "
            "print('frame:0 pts:0 pts_time:0.0'); "
            "print('lavfi.astats.1.RMS_level=-20'); print('lavfi.astats.2.RMS_level=-20'); "
            "print('lavfi.astats.3.RMS_level=-20'); print('lavfi.astats.4.RMS_level=-20')"
        )
        with mock.patch.object(fetch.shutil, "which", side_effect=lambda x: "/bin/true" if x == "ffmpeg" else None), \
             mock.patch.object(fetch.subprocess, "Popen", side_effect=self._run_with_fake_ffmpeg(script)), \
             mock.patch.object(fetch, "say", side_effect=lambda **msg: lines.append(msg)):
            a = fetch.Analyzer()
            stop = threading.Event()
            a.write(b"audio-bytes", stop)
            a.finish(wait=5)
        self.assertEqual([m["ev"] for m in lines], ["features"])
        self.assertIsNotNone(a.proc.poll())


class Request(unittest.TestCase):
    def test_a_bad_request_is_refused_before_touching_fifo_or_network(self):
        good_url = {"kind": "url", "url": "https://archive.org/download/x/a.mp3",
                    "size": 1000, "crc32": "01234567", "start": 0.0}
        good_zip = {"kind": "zip", "url": ZIP_URL, "archive_size": 10000, "name": "a.mp3",
                    "header": 0, "offset": 35, "length": 500, "method": 8, "crc32": "01234567",
                    "size": 1000, "start": 0.0}
        bad_specs = [
            "[]",
            json.dumps(dict(good_url, format="unknown")),
            json.dumps(dict(good_url, format="wav", start=0.5)),
            json.dumps(dict(good_url, trim=1)),
            json.dumps(dict(good_zip, format="ogg", trim="invalid")),
            json.dumps(dict(good_zip, format="ogg", trim=3600)),
            json.dumps(dict(good_url, size=0)),
            json.dumps(dict(good_url, size=-1)),
            json.dumps(dict(good_url, size=True)),
            json.dumps(dict(good_url, size=fetch.MAX_TRACK + 1)),
            json.dumps(dict(good_url, start=float("nan"))).replace("NaN", "1e999"),
            '{"kind":"url","url":"https://archive.org/download/x/a.mp3","size":1000,"crc32":"01234567","start":' + ("9" * 400) + "}",
            json.dumps(dict(good_url, start=True)),
            json.dumps(dict(good_url, crc32="not-hex!")),
            json.dumps({k: v for k, v in good_url.items() if k != "crc32"}),
            json.dumps(dict(good_url, url="https://")),
            json.dumps(dict(good_url, url="https://user:pass@archive.org/download/x/a.mp3")),
            json.dumps(dict(good_url, url="https://archive.org/a\x07b.mp3")),
            json.dumps(dict(good_zip, method=9)),
            json.dumps(dict(good_zip, offset=20)),
            json.dumps(dict(good_zip, offset=fetch.MAX_HEADER_SPAN + 1)),
            json.dumps(dict(good_zip, length=20000)),
            json.dumps(dict(good_zip, archive_size=10**8, length=500000, size=1000)),
            json.dumps(dict(good_zip, method=0, length=500, size=1000)),
            json.dumps(dict(good_zip, name="")),
            json.dumps(dict(good_zip, crc32="ABCDEF01")),
        ]
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "mood", "bad.fifo")
            with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": d}):
                for raw in bad_specs:
                    with self.subTest(spec=raw):
                        lines = []
                        with mock.patch.object(fetch, "say", side_effect=lambda **msg: lines.append(msg)):
                            rc = fetch.main(["--out", out, "--spec", raw])
                        self.assertEqual(rc, 5)
                        self.assertEqual(lines[-1]["ev"], "error")
                        self.assertEqual(lines[-1]["kind"], "source")
                        self.assertFalse(os.path.exists(out))

    def test_runtime_dir_and_fifo_containment_are_enforced(self):
        good_url = json.dumps({"kind": "url", "url": "https://archive.org/download/x/a.mp3",
                               "size": 1000, "crc32": "01234567", "start": 0.0})
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as outside:
            # Symlink parent directory under XDG_RUNTIME_DIR is refused
            os.symlink(outside, os.path.join(d, "mood"))
            lines = []
            with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": d}), \
                 mock.patch.object(fetch, "say", side_effect=lambda **msg: lines.append(msg)):
                rc = fetch.main(["--out", os.path.join(d, "mood", "1.fifo"), "--spec", good_url])
            self.assertEqual(rc, 5)
            self.assertEqual(lines[-1]["ev"], "error")
            self.assertFalse(os.path.exists(os.path.join(outside, "1.fifo")))

        with tempfile.TemporaryDirectory() as d:
            # Group/world-writable runtime dir is refused
            os.chmod(d, 0o777)
            lines = []
            with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": d}), \
                 mock.patch.object(fetch, "say", side_effect=lambda **msg: lines.append(msg)):
                rc = fetch.main(["--out", os.path.join(d, "mood", "1.fifo"), "--spec", good_url])
            self.assertEqual(rc, 5)

        with tempfile.TemporaryDirectory() as d:
            # Regular file at --out is refused without deleting it
            mood_dir = os.path.join(d, "mood")
            os.makedirs(mood_dir, mode=0o700)
            target = os.path.join(mood_dir, "keep.txt")
            with open(target, "wb") as f:
                f.write(b"keep")
            lines = []
            with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": d}), \
                 mock.patch.object(fetch, "say", side_effect=lambda **msg: lines.append(msg)):
                rc = fetch.main(["--out", target, "--spec", good_url])
            self.assertEqual(rc, 5)
            self.assertTrue(os.path.isfile(target))

        # Missing or relative XDG_RUNTIME_DIR is refused
        for bad_env in ("", "relative/dir"):
            lines = []
            with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": bad_env}), \
                 mock.patch.object(fetch, "say", side_effect=lambda **msg: lines.append(msg)):
                rc = fetch.main(["--out", "/tmp/mood/1.fifo", "--spec", good_url])
            self.assertEqual(rc, 5)

    def test_every_track_in_the_shipped_catalog_passes_validation(self):
        with open(os.path.join(ROOT, "catalog", "catalog.json"), encoding="utf-8") as f:
            doc = json.load(f)
        archives = {a["id"]: a for a in doc["archives"]}
        for t in doc["tracks"]:
            loc = dict(t["location"])
            if loc["kind"] == "zip":
                arc = archives[loc.pop("archive")]
                loc["url"] = arc["url"]
                loc["archive_size"] = arc["size"]
            loc["size"] = t["size"]
            loc["start"] = 0.0
            validated = fetch.validate_spec(loc)
            self.assertNotIn("verified", validated)


class Onsets(unittest.TestCase):
    def stats(self, levels):
        """ffmpeg's printed statistics for frames of [full, low, mid, high] dB."""
        out = []
        for n, row in enumerate(levels):
            out.append(f"frame:{n}    pts:{n * 882}    pts_time:{n * 0.04}")
            out += [f"lavfi.astats.{c + 1}.RMS_level={v}" for c, v in enumerate(row)]
        return out

    def test_levels_become_bytes_and_silence_is_zero(self):
        rows = list(fetch.frames_from_stats(self.stats([[-84, -90, "-inf", 0], [-42, -42, -42, -42],
                                                        ["inf", "nan", "-inf", 12]])))
        self.assertEqual([r[:4] for r in rows], [[0, 0, 0, 255], [128, 128, 128, 128], [255, 0, 0, 255]])

    def test_a_hit_in_steady_music_is_one_onset_on_the_right_frame(self):
        levels = [[-30, -30, -30, -30]] * 40 + [[-12, -12, -14, -20]] + [[-28, -28, -29, -30]] * 40
        rows = list(fetch.frames_from_stats(self.stats(levels)))
        self.assertEqual(len(rows), len(levels))
        self.assertEqual([i for i, r in enumerate(rows) if r[4]], [40])

    def test_steady_sound_and_a_slow_swell_are_not_onsets(self):
        steady = list(fetch.frames_from_stats(self.stats([[-25, -26, -27, -28]] * 100)))
        swell = list(fetch.frames_from_stats(self.stats([[-60 + i * 0.3] * 4 for i in range(100)])))
        self.assertFalse(any(r[4] for r in steady + swell))

    def test_a_beat_gives_about_one_onset_per_beat(self):
        levels = []
        for i in range(300):                      # twelve seconds at 120 bpm: a hit every 12.5 frames
            hit = i % 25 in (0, 12)
            levels.append([-10, -8, -14, -18] if hit else [-26, -30, -27, -28])
        rows = list(fetch.frames_from_stats(self.stats(levels)))
        count = sum(1 for r in rows if r[4])
        self.assertTrue(20 <= count <= 24, count)


class HttpOpen(unittest.TestCase):
    """Real loopback TLS and plaintext socket tests for http_open() and transfer budgets."""

    @classmethod
    def setUpClass(cls):
        if not shutil.which("openssl"):
            raise unittest.SkipTest("openssl is required for local TLS tests")
        cls._tmpdir = tempfile.TemporaryDirectory()
        cert = os.path.join(cls._tmpdir.name, "cert.pem")
        key = os.path.join(cls._tmpdir.name, "key.pem")
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-keyout", key, "-out", cert,
             "-days", "1", "-nodes", "-subj", "/CN=127.0.0.1",
             "-addext", "subjectAltName=IP:127.0.0.1"],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        cls.server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        cls.server_ctx.load_cert_chain(cert, key)
        cls.client_ctx = ssl.create_default_context(cafile=cert)
        cls.client_ctx.minimum_version = ssl.TLSVersion.TLSv1_2

    @classmethod
    def tearDownClass(cls):
        cls._tmpdir.cleanup()

    def _start_server(self, handler_cls, use_tls=True):
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        srv.daemon_threads = True
        if use_tls:
            srv.socket = self.server_ctx.wrap_socket(srv.socket, server_side=True)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv

    def test_https_redirects_preserve_range_and_close_huge_302_body_without_draining(self):
        seen_headers = []
        sent_302_bytes = [0]
        payload = noise(20000, 9)

        class Origin(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                seen_headers.append((self.path, self.headers.get("Range"),
                                     self.headers.get("Accept-Encoding"), self.headers.get("User-Agent")))
                if self.path == "/start":
                    self.send_response(302)
                    self.send_header("Location", "/rel-hop")
                    self.send_header("Content-Length", str(64 * 1024 * 1024))
                    self.end_headers()
                    chunk = b"R" * 65536
                    for _ in range(1024):
                        try:
                            self.wfile.write(chunk)
                            self.wfile.flush()
                            sent_302_bytes[0] += len(chunk)
                        except OSError:
                            break
                elif self.path == "/rel-hop":
                    self.send_response(307)
                    self.send_header("Location", f"https://127.0.0.1:{cdn_port}/final")
                    self.end_headers()

        class Cdn(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                seen_headers.append(("cdn:" + self.path, self.headers.get("Range"),
                                     self.headers.get("Accept-Encoding"), self.headers.get("User-Agent")))
                self.send_response(206)
                self.send_header("Content-Range", f"bytes 100-1999/{len(payload)}")
                self.send_header("Content-Length", "1900")
                self.end_headers()
                self.wfile.write(payload[100:2000])

        cdn = self._start_server(Cdn, use_tls=True)
        cdn_port = cdn.server_port
        origin = self._start_server(Origin, use_tls=True)
        t0 = time.monotonic()
        with mock.patch.dict(os.environ, {"https_proxy": "", "HTTPS_PROXY": ""}):
            with fetch.http_open(f"https://127.0.0.1:{origin.server_port}/start", 100, 1999,
                                 context=self.client_ctx) as resp:
                body = resp.read()
        elapsed = time.monotonic() - t0
        self.assertEqual(body, payload[100:2000])
        self.assertLess(elapsed, 2.0)
        self.assertLess(sent_302_bytes[0], 4 * 1024 * 1024, "302 body must not be drained")
        self.assertEqual(seen_headers[-1], ("cdn:/final", "bytes=100-1999", "identity", fetch.AGENT))

    def test_redirect_downgrade_to_http_or_other_schemes_is_refused(self):
        plain_hits = [0]

        class Plain(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                plain_hits[0] += 1
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"leak")

        plain = self._start_server(Plain, use_tls=False)
        targets = {
            "/to-http": f"http://127.0.0.1:{plain.server_port}/secret",
            "/to-ftp": "ftp://127.0.0.1/file",
            "/to-file": "file:///etc/hostname",
            "/to-userinfo": f"https://u:p@127.0.0.1:{plain.server_port}/x",
            "/no-loc": None,
            "/dup-loc": "DUP",
            "/gzip": "GZIP",
            "/err404": "ERR404",
        }

        class Redirector(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                target = targets[self.path]
                if target == "GZIP":
                    self.send_response(200)
                    self.send_header("Content-Encoding", "gzip")
                    self.end_headers()
                    return
                if target == "ERR404":
                    self.send_response(404)
                    self.send_header("Content-Length", str(64 * 1024 * 1024))
                    self.end_headers()
                    for _ in range(1024):
                        try:
                            self.wfile.write(b"E" * 65536)
                            self.wfile.flush()
                        except OSError:
                            break
                    return
                self.send_response(302)
                if target == "DUP":
                    self.send_header("Location", "https://127.0.0.1/a")
                    self.send_header("Location", "https://127.0.0.1/b")
                elif target is not None:
                    self.send_header("Location", target)
                self.end_headers()

        srv = self._start_server(Redirector, use_tls=True)
        with mock.patch.dict(os.environ, {"https_proxy": "", "HTTPS_PROXY": ""}):
            for path in targets:
                with self.subTest(path=path):
                    t0 = time.monotonic()
                    with self.assertRaises(fetch.FetchError) as cm:
                        fetch.http_open(f"https://127.0.0.1:{srv.server_port}{path}", context=self.client_ctx)
                    self.assertEqual(cm.exception.kind, "source")
                    self.assertLess(time.monotonic() - t0, 2.0)
            for direct_bad in (f"http://127.0.0.1:{plain.server_port}/x", "file:///etc/hostname", "ftp://127.0.0.1/x"):
                with self.assertRaises(fetch.FetchError) as cm:
                    fetch.http_open(direct_bad, context=self.client_ctx)
                self.assertEqual(cm.exception.kind, "source")
        self.assertEqual(plain_hits[0], 0, "plaintext HTTP server must receive zero requests")

    def test_hop_limit_and_redirect_loops_are_enforced(self):
        hits = [0]

        class Chain(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                hits[0] += 1
                if self.path == "/loop-a":
                    self.send_response(302)
                    self.send_header("Location", "/loop-b")
                    self.end_headers()
                elif self.path == "/loop-b":
                    self.send_response(302)
                    self.send_header("Location", "/loop-a")
                    self.end_headers()
                elif self.path.startswith("/hop/"):
                    n = int(self.path.split("/")[-1])
                    if n == 0:
                        self.send_response(200)
                        self.send_header("Content-Length", "2")
                        self.end_headers()
                        self.wfile.write(b"ok")
                    else:
                        self.send_response(302)
                        self.send_header("Location", f"/hop/{n - 1}")
                        self.end_headers()

        srv = self._start_server(Chain, use_tls=True)
        with mock.patch.dict(os.environ, {"https_proxy": "", "HTTPS_PROXY": ""}):
            with fetch.http_open(f"https://127.0.0.1:{srv.server_port}/hop/{fetch.MAX_REDIRECTS}",
                                 context=self.client_ctx) as resp:
                self.assertEqual(resp.read(), b"ok")
            hits[0] = 0
            with self.assertRaises(fetch.FetchError) as cm:
                fetch.http_open(f"https://127.0.0.1:{srv.server_port}/hop/{fetch.MAX_REDIRECTS + 1}",
                                context=self.client_ctx)
            self.assertEqual(cm.exception.kind, "source")
            self.assertEqual(hits[0], fetch.MAX_REDIRECTS + 1)
            hits[0] = 0
            with self.assertRaises(fetch.FetchError) as cm:
                fetch.http_open(f"https://127.0.0.1:{srv.server_port}/loop-a", context=self.client_ctx)
            self.assertEqual(cm.exception.kind, "source")
            self.assertEqual(hits[0], 2)

    def test_tls_cert_failure_is_source_and_refused_proxy_is_offline(self):
        class Ok(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(200)
                self.end_headers()

        srv = self._start_server(Ok, use_tls=True)
        # Default trust store rejects self-signed cert -> classified as source, not offline
        with mock.patch.dict(os.environ, {"https_proxy": "", "HTTPS_PROXY": ""}):
            with self.assertRaises(Exception) as cm:
                fetch.http_open(f"https://127.0.0.1:{srv.server_port}/")
            self.assertEqual(fetch.classify(cm.exception), ("source", "TLS verification failed"))

        # Closed proxy port (same pattern as tools/box-check.sh) -> offline
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]
        sock.close()
        with mock.patch.dict(os.environ, {"https_proxy": f"http://127.0.0.1:{closed_port}",
                                          "no_proxy": "", "NO_PROXY": ""}):
            with self.assertRaises(Exception) as cm:
                fetch.http_open("https://example.com/a.mp3")
            self.assertEqual(fetch.classify(cm.exception)[0], "offline")

    def test_trickle_transfer_is_cut_off_but_paused_reader_is_not_charged(self):
        payload = b"m" * 4096

        class Trickle(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                for i in range(0, len(payload), 64):
                    try:
                        self.wfile.write(payload[i:i + 64])
                        self.wfile.flush()
                        time.sleep(0.05)
                    except OSError:
                        break

        srv = self._start_server(Trickle, use_tls=True)
        spec = {"kind": "url", "url": f"https://127.0.0.1:{srv.server_port}/slow",
                "size": len(payload), "crc32": f"{zlib.crc32(payload):08x}", "start": 0.0}
        opener = lambda u, s=None, e=None: fetch.http_open(u, s, e, context=self.client_ctx)
        with mock.patch.dict(os.environ, {"https_proxy": "", "HTTPS_PROXY": ""}), \
             mock.patch.object(fetch, "TRANSFER_GRACE", 0.2), \
             mock.patch.object(fetch, "MAX_TRANSFER_TIME", 0.25):
            t0 = time.monotonic()
            with self.assertRaises(fetch.FetchError) as cm:
                list(fetch.track_url(dict(spec), opener=opener))
            self.assertEqual(cm.exception.kind, "offline")
            self.assertLess(time.monotonic() - t0, 2.0)

        # Fast source with a reader paused longer than TRANSFER_GRACE must still complete
        big = noise(fetch.CHUNK * 6, 11)

        class Fast(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", str(len(big)))
                self.end_headers()
                self.wfile.write(big)

        fast_srv = self._start_server(Fast, use_tls=True)
        fast_spec = {"kind": "url", "url": f"https://127.0.0.1:{fast_srv.server_port}/fast",
                     "size": len(big), "crc32": f"{zlib.crc32(big):08x}", "start": 0.0}
        with tempfile.TemporaryDirectory() as d, \
             mock.patch.dict(os.environ, {"https_proxy": "", "HTTPS_PROXY": ""}), \
             mock.patch.object(fetch, "QUEUE_CHUNKS", 2), \
             mock.patch.object(fetch, "TRANSFER_GRACE", 0.25), \
             mock.patch.object(fetch, "MAX_TRANSFER_TIME", 0.4):
            path = os.path.join(d, "mood", "1.fifo")
            got, lines = [], []

            def paused_reader():
                while not os.path.exists(path):
                    time.sleep(0.01)
                with open(path, "rb") as f:
                    time.sleep(0.6)
                    got.append(f.read())

            t = threading.Thread(target=paused_reader)
            t.start()
            with mock.patch.object(fetch, "say", side_effect=lambda **msg: lines.append(msg)):
                code = fetch.run(dict(fast_spec), path, analyze=False,
                                 source=lambda s: fetch.track_url(s, opener=opener))
            t.join(5.0)
            self.assertEqual(code, 0)
            self.assertEqual(b"".join(got), big)
            self.assertEqual(lines[-1]["ev"], "done")

    def test_stalled_headers_are_aborted_by_stall_limit(self):
        unblock = threading.Event()

        def stalled_source(spec):
            unblock.wait(5.0)
            yield b"never"

        with tempfile.TemporaryDirectory() as d, mock.patch.object(fetch, "STALL_LIMIT", 0.25):
            path = os.path.join(d, "mood", "1.fifo")
            lines = []

            def reader():
                while not os.path.exists(path):
                    time.sleep(0.01)
                with open(path, "rb") as f:
                    f.read()

            t = threading.Thread(target=reader)
            t.start()
            t0 = time.monotonic()
            with mock.patch.object(fetch, "say", side_effect=lambda **msg: lines.append(msg)):
                code = fetch.run({"kind": "url"}, path, analyze=False, source=stalled_source)
            elapsed = time.monotonic() - t0
            unblock.set()
            t.join(3.0)
            self.assertEqual(code, 2)
            self.assertLess(elapsed, 2.0)
            self.assertEqual(lines[-1]["ev"], "error")
            self.assertEqual(lines[-1]["kind"], "offline")


class MpvSafety(unittest.TestCase):
    def test_mpv_refuses_playlist_references_in_piped_bytes(self):
        mpv_exe = shutil.which("mpv")
        if not mpv_exe:
            self.skipTest("mpv is not installed")
        hits = [0]

        class Sentinel(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                hits[0] += 1
                self.send_response(200)
                self.end_headers()

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Sentinel)
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        m3u = f"#EXTM3U\nhttp://127.0.0.1:{srv.server_port}/evil.mp3\n".encode()
        with tempfile.TemporaryDirectory() as d:
            fifo = os.path.join(d, "track.fifo")
            os.mkfifo(fifo, 0o600)

            written = threading.Event()

            def writer():
                try:
                    with open(fifo, "wb") as f:
                        f.write(m3u)
                        written.set()
                except OSError:
                    pass

            wt = threading.Thread(target=writer, daemon=True)
            wt.start()
            cmd = [
                mpv_exe, "--no-config", "--no-terminal", "--vid=no", "--vo=null", "--ao=null",
                "--audio-display=no", "--sub=no", "--load-scripts=no", "--ytdl=no",
                "--access-references=no", "--autoload-files=no", "--load-unsafe-playlists=no",
                "--demuxer=lavf", "--demuxer-lavf-format=mp3", fifo,
            ]
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            wt.join(2.0)
            self.assertTrue(written.is_set(), "mpv must actually open and read the FIFO")
        self.assertEqual(hits[0], 0, "mpv must never fetch URLs embedded in track bytes")


if __name__ == "__main__":
    unittest.main()
