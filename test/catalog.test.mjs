// Reading the catalog files into moods and fetch requests, without trusting them.
import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { test } from "node:test"
import { load } from "./load.mjs"

const C = load("Catalog", ["build", "fetchSpec", "playerSpec", "plain"])
const read = name => readFileSync(new URL(`../catalog/${name}`, import.meta.url), "utf8")

const zip = (over = {}) => ({ kind: "zip", archive: "a", name: "x.mp3", header: 100, offset: 140, length: 500, method: 8, crc32: "0123abcd", ...over })
const track = (over = {}) => ({ id: "s:one", category: "calm", title: "One", creator: "Someone", page: "https://example.org/one",
  license: "CC0-1.0", location: { kind: "url", url: "https://example.org/one.mp3", crc32: "0123abcd" }, size: 1000, seconds: 60, ...over })
const doc = (tracks, extra = {}) => JSON.stringify({ version: 1, generated: "2026-11-21",
  archives: [{ id: "a", url: "https://example.org/a.zip", size: 10000 }],
  categories: [{ id: "calm", source: "s", label: "Calm & Quiet Rooms" }, { id: "busy", source: "s", label: "Busy" }],
  tracks, ...extra })

test("the catalog in the repo reads cleanly: nineteen moods, 554 tracks, both location kinds", () => {
  const c = C.build(read("catalog.json"), read("categories.json"))
  assert.equal(c.error, "")
  assert.equal(c.skipped, 0)
  assert.equal(c.moods.length, 19)
  assert.equal(Object.keys(c.tracks).length, 554)
  assert.deepEqual(c.moods.map(m => m.id), JSON.parse(read("categories.json")).order)
  for (const m of c.moods) {
    assert.ok(m.label.length > 0 && m.label.length <= 24, m.label)
    assert.ok(m.tracks.length > 0)
  }
  const additions = Object.values(c.tracks).filter(t => t.id.startsWith("mood-audio:"))
  assert.equal(additions.length, 26)
  const counts = {}
  for (const track of additions) {
    assert.equal(track.license, "CC0-1.0")
    const spec = C.fetchSpec(track, 0)
    assert.equal(spec.kind, "url")
    const ext = track.format === "ogg" ? ".ogg" : ".mp3"
    assert.equal(spec.url, "https://github.com/0xBreadguy/mood-audio/releases/download/v0.2.0/" +
      track.id.split(":")[1] + ext)
    counts[track.mood] = (counts[track.mood] ?? 0) + 1
  }
  assert.deepEqual(counts, {
    "deep-focus": 4, terminal: 4, orbit: 4, synthwave: 2, chillstep: 2,
    chillhop: 1, "asian-lofi": 1, hybrid: 1, jazzhop: 1, nature: 6
  })
  const kinds = new Set(Object.values(c.tracks).map(t => t.location.kind))
  assert.deepEqual([...kinds].sort(), ["url", "zip"])
  const openLofi = Object.values(c.tracks).filter(t => t.id.startsWith("open-lofi:"))
  assert.equal(openLofi.length, 166)
  assert.ok(openLofi.every(t => t.location.url.startsWith("https://github.com/btahir/open-lofi/releases/download/")))
})

test("display names come from categories.json, in its order; the collection's label is the fallback", () => {
  const c = C.build(doc([track(), track({ id: "s:two", category: "busy" })]),
    JSON.stringify({ order: ["busy", "calm"], names: { calm: "Calm" } }))
  assert.deepEqual(c.moods.map(m => [m.id, m.label]), [["busy", "Busy"], ["calm", "Calm"]])
  assert.equal(c.moods[1].sourceLabel, "Calm & Quiet Rooms")
  const noNames = C.build(doc([track()]), "not json")
  assert.equal(noNames.moods[0].label, "Calm & Quiet Rooms")
})

test("markup-shaped and control text is neutralized before it can reach a label or tooltip", () => {
  const evil = '<img src="https://example.invalid/t">\u202e\x1b[31mevil\n'
  const c = C.build(doc([track({ title: evil, creator: "<b>x</b>" })]), JSON.stringify({ names: { calm: "<i>Calm</i>" } }))
  const t = c.tracks["s:one"]
  assert.ok(!/[<>]/.test(t.title + t.creator + c.moods[0].label))
  assert.ok(!/[\u0000-\u001f\u202e]/.test(t.title))
  assert.ok(C.plain("x".repeat(500)).length <= 120)
})

test("tracks with locations that could not be the plugin's own are dropped, not played", () => {
  const bad = [
    track({ id: "a", location: { kind: "url", url: "http://example.org/a.mp3", crc32: "0123abcd" } }),
    track({ id: "b", location: { kind: "url", url: "file:///etc/passwd", crc32: "0123abcd" } }),
    track({ id: "c", location: { kind: "url", url: "https://example.org/a b.mp3", crc32: "0123abcd" } }),
    track({ id: "c2", location: { kind: "url", url: "https://user:pass@example.org/a.mp3", crc32: "0123abcd" } }),
    track({ id: "c3", location: { kind: "url", url: "https://example.org:99999/a.mp3", crc32: "0123abcd" } }),
    track({ id: "d", location: zip({ archive: "missing" }) }),
    track({ id: "e", location: zip({ offset: 9900, length: 500 }) }),
    track({ id: "f", location: zip({ header: 200, offset: 140 }) }),
    track({ id: "f2", location: zip({ header: 100, offset: 120 }) }),
    track({ id: "f3", location: zip({ length: 0 }) }),
    track({ id: "f4", size: 1000, location: zip({ method: 0, length: 500 }) }),
    track({ id: "f5", size: 1000, location: zip({ method: 8, length: 5000 }) }),
    track({ id: "g", location: zip({ method: 99 }) }),
    track({ id: "h", location: zip({ crc32: "nope" }) }),
    track({ id: "i", size: 0 }),
    track({ id: "j", category: "unknown" }),
    track({ id: "j2", category: "constructor" }),
    track({ id: "j3", category: "toString" }),
    track({ id: "k", location: { kind: "exec", url: "https://example.org/x" } }),
    track({ id: "ok" }), track({ id: "ok" }),
  ]
  const c = C.build(doc(bad), "{}")
  assert.deepEqual(Object.keys(c.tracks), ["ok"])
  assert.equal(c.skipped, bad.length - 1)
})

test("an unusable catalog says so instead of yielding an empty player", () => {
  assert.notEqual(C.build("{", "{}").error, "")
  assert.notEqual(C.build(JSON.stringify({ version: 2 }), "{}").error, "")
  assert.notEqual(C.build(doc([]), "{}").error, "")
})

test("the fetch request carries the location, the size and where to start", () => {
  const c = C.build(doc([track(), track({ id: "s:z", location: zip() })]), "{}")
  assert.deepEqual(C.fetchSpec(c.tracks["s:one"], 0),
    { kind: "url", url: "https://example.org/one.mp3", crc32: "0123abcd", size: 1000, start: 0 })
  const z = C.fetchSpec(c.tracks["s:z"], 0.25)
  assert.equal(z.url, "https://example.org/a.zip")
  assert.equal(z.archive_size, 10000)
  assert.equal(z.start, 0.25)
  assert.equal(C.fetchSpec(c.tracks["s:z"], 5).start, 0, "an absurd start is ignored")
})

test("new sources expand the existing moods and combine fieldscapes in Nature", () => {
  const c = C.build(read("catalog.json"), read("categories.json"))
  const tracks = Object.values(c.tracks)
  for (const [prefix, mood, count] of [
    ["ia:alecpennradio-chillstep:", "chillstep", 39], ["ia:alecpennradio-synthwave:", "synthwave", 11],
    ["ia:alecpennradio-meditation-zen:", "asian-lofi", 21], ["leminno:", "nature", 3],
    ["mood-audio:", "nature", 6], ["cc0-media:", "ambient-lofi", 2], ["cc0-media:", "jazzhop", 1]
  ]) {
    assert.equal(tracks.filter(t => t.id.startsWith(prefix) && t.mood === mood).length, count)
  }
  for (const t of tracks) {
    const spec = C.fetchSpec(t, 0.5)
    if (t.format === "mp3") { assert.equal(spec.start, 0.5); continue }
    assert.equal(spec.format, t.id.startsWith("leminno:") ? "wav" : "ogg")
    assert.equal(spec.start, 0)
    assert.equal(spec.trim, t.seconds / 2)
  }
  assert.equal(C.build(doc([track({ format: "unknown" })]), "{}").skipped, 1)
})

test("playerSpec carries optional gainDb, resume trim, and paused state without leaking them to fetchSpec", () => {
  const c = C.build(doc([
    track({ id: "s:gain", format: "ogg", gainDb: -3.256 }),
    track({ id: "s:oob", gainDb: 99 }),
  ]), "{}")
  assert.equal(c.tracks["s:gain"].gainDb, -3.26)
  assert.equal(c.tracks["s:oob"].gainDb, 0)
  assert.equal("gainDb" in C.fetchSpec(c.tracks["s:gain"], 0.25), false)
  assert.deepEqual(C.playerSpec(c.tracks["s:gain"], 0.25, true),
    { format: "ogg", trim: 15, gainDb: -3.26, paused: true })
  assert.deepEqual(C.playerSpec(c.tracks["s:oob"], 0, false), {})
})
