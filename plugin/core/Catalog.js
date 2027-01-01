.pragma library

// Reads catalog/catalog.json and catalog/categories.json into what the plugin
// uses: the moods in stepping order, each with its tracks, and the request to
// hand the fetcher for a track. Both files are text from disk, so everything
// is bounded and checked here rather than trusted.

var MAX_MOODS = 64
var MAX_TRACKS = 8000
var MAX_SCAN_MOODS = 512
var MAX_SCAN_TRACKS = 20000
var MAX_TRACK_SIZE = 64 * 1024 * 1024
var MAX_WIRE_TRACK = MAX_TRACK_SIZE + 65536
var MAX_NAME = 24

function maxZipLength(size) {
  return Math.min(MAX_WIRE_TRACK, size + Math.max(1024, Math.floor(size / 1024)))
}

// One line of plain text. Markup brackets and control characters are replaced,
// so a title can never be read as rich text wherever it ends up.
function plain(value, limit) {
  var s = String(value === undefined || value === null ? "" : value)
  s = s.replace(/[\u0000-\u001f\u007f\u061c\u200b\u200e\u200f\u2028\u2029\u202a-\u202e\u2066-\u2069]/g, " ")
  s = s.replace(/</g, "\u2039").replace(/>/g, "\u203a")
  s = s.replace(/\s+/g, " ").trim()
  return s.slice(0, limit > 0 ? limit : 120)
}

function isHttps(url) {
  if (typeof url !== "string" || url.length === 0 || url.length > 4096) return false
  if (!/^https:\/\/[^\x00-\x20\x7f"'<>\\]+$/.test(url)) return false
  var authority = url.slice(8).split(/[/?#]/, 1)[0]
  if (!authority || authority.indexOf("@") >= 0) return false
  var host, portStr = ""
  if (authority.charAt(0) === "[") {
    var end = authority.indexOf("]")
    if (end <= 1) return false
    host = authority.slice(0, end + 1)
    if (authority.length > end + 1) {
      if (authority.charAt(end + 1) !== ":") return false
      portStr = authority.slice(end + 2)
    }
  } else {
    var colon = authority.indexOf(":")
    if (colon >= 0) {
      host = authority.slice(0, colon)
      portStr = authority.slice(colon + 1)
    } else {
      host = authority
    }
  }
  if (!host) return false
  if (portStr !== "") {
    if (!/^[0-9]{1,5}$/.test(portStr)) return false
    var port = parseInt(portStr, 10)
    if (port < 1 || port > 65535) return false
  }
  return true
}
function isCrc(v) { return typeof v === "string" && /^[0-9a-f]{8}$/.test(v) }
function isCount(v, max) { return typeof v === "number" && isFinite(v) && v >= 0 && v <= max && Math.floor(v) === v }

function location(loc, archives, size) {
  if (!loc || !isCrc(loc.crc32)) return null
  if (loc.kind === "url") return isHttps(loc.url) ? { kind: "url", url: loc.url, crc32: loc.crc32 } : null
  if (loc.kind !== "zip") return null
  var a = archives[String(loc.archive)]
  if (!a) return null
  if (!isCount(loc.header, a.size) || !isCount(loc.offset, a.size) || !isCount(loc.length, a.size)) return null
  if (loc.header >= loc.offset || loc.offset - loc.header < 30 || loc.offset - loc.header > 4096) return null
  if (loc.length === 0 || loc.offset + loc.length > a.size) return null
  if (loc.method !== 0 && loc.method !== 8) return null
  if (loc.method === 0 && loc.length !== size) return null
  if (loc.method === 8 && loc.length > maxZipLength(size)) return null
  if (typeof loc.name !== "string" || loc.name.length === 0 || loc.name.length > 512) return null
  return { kind: "zip", url: a.url, archive_size: a.size, name: loc.name, header: loc.header,
           offset: loc.offset, length: loc.length, method: loc.method, crc32: loc.crc32 }
}

// { moods: [{ id, label, sourceLabel, tracks: [...] }], tracks: {id: track},
//   generated, skipped, error }. `error` is set when nothing usable was read.
function build(catalogText, categoriesText) {
  var out = { moods: [], tracks: Object.create(null), generated: "", skipped: 0, error: "" }
  var catalog, names
  try { catalog = JSON.parse(catalogText) } catch (e) { out.error = "the catalog is not valid JSON"; return out }
  try { names = JSON.parse(categoriesText) } catch (e2) { names = {} }
  if (!catalog || catalog.version !== 1 || !Array.isArray(catalog.tracks) || !Array.isArray(catalog.categories)) {
    out.error = "the catalog is not a version this plugin reads"
    return out
  }
  out.generated = plain(catalog.generated, 32)

  var archives = Object.create(null)
  var list = Array.isArray(catalog.archives) ? catalog.archives : []
  for (var a = 0; a < list.length && a < 16; a++) {
    var arc = list[a]
    if (arc && typeof arc.id === "string" && arc.id.length > 0 && isHttps(arc.url) && isCount(arc.size, 1e12) && arc.size > 0)
      archives[arc.id] = { url: arc.url, size: arc.size }
  }

  var byId = Object.create(null), order = []
  var nameMap = names && names.names && typeof names.names === "object" ? names.names : null
  for (var c = 0; c < catalog.categories.length && c < MAX_SCAN_MOODS && order.length < MAX_MOODS; c++) {
    var cat = catalog.categories[c]
    if (!cat || typeof cat.id !== "string" || !/^[a-z0-9][a-z0-9-]{0,40}$/.test(cat.id) || byId[cat.id]) continue
    var given = nameMap && Object.prototype.hasOwnProperty.call(nameMap, cat.id) ? nameMap[cat.id] : ""
    byId[cat.id] = { id: cat.id, label: plain(given || cat.label || cat.id, MAX_NAME),
                     sourceLabel: plain(cat.label, 80), tracks: [] }
    order.push(cat.id)
  }
  // The stepping order comes from categories.json where it names a category;
  // any it leaves out keep the catalog's order after those.
  var wanted = names && Array.isArray(names.order) ? names.order : []
  var sorted = [], used = Object.create(null)
  for (var w = 0; w < wanted.length && w < MAX_SCAN_MOODS; w++) {
    var id = String(wanted[w])
    if (byId[id] && !used[id]) { sorted.push(id); used[id] = true }
  }
  for (var o = 0; o < order.length; o++) if (!used[order[o]]) sorted.push(order[o])

  var count = 0
  for (var t = 0; t < catalog.tracks.length && t < MAX_SCAN_TRACKS && count < MAX_TRACKS; t++) {
    var raw = catalog.tracks[t]
    var size = raw && isCount(raw.size, MAX_TRACK_SIZE) && raw.size > 0 ? raw.size : 0
    var mood = raw && typeof raw.category === "string" ? byId[raw.category] : null
    var loc = raw && size > 0 ? location(raw.location, archives, size) : null
    if (!mood || !loc || typeof raw.id !== "string" || raw.id.length === 0 || raw.id.length > 200 || out.tracks[raw.id]) {
      out.skipped++
      continue
    }
    var seconds = typeof raw.seconds === "number" && raw.seconds > 0 && raw.seconds < 3600 ? raw.seconds : 0
    var format = raw.format === undefined ? "mp3" : raw.format
    if (format !== "mp3" && format !== "ogg" && format !== "wav") { out.skipped++; continue }
    var gainDb = typeof raw.gainDb === "number" && isFinite(raw.gainDb) && raw.gainDb >= -18 && raw.gainDb <= 12
      ? Math.round(raw.gainDb * 100) / 100 : 0
    var track = { id: raw.id, mood: mood.id, format: format, title: plain(raw.title), creator: plain(raw.creator),
                  page: isHttps(raw.page) ? raw.page : "", license: plain(raw.license, 40),
                  size: size, seconds: seconds, gainDb: gainDb, location: loc }
    out.tracks[track.id] = track
    mood.tracks.push(track.id)
    count++
  }
  for (var m = 0; m < sorted.length; m++) if (byId[sorted[m]].tracks.length > 0) out.moods.push(byId[sorted[m]])
  if (out.moods.length === 0) out.error = "the catalog has no playable tracks"
  return out
}

// What mood_fetch.py is asked for: the location plus the size and where to start.
function fetchSpec(track, startFraction) {
  var spec = {}
  for (var key in track.location) spec[key] = track.location[key]
  spec.size = track.size
  spec.start = startFraction > 0 && startFraction < 0.98 ? startFraction : 0
  // WAV and Ogg need their headers. Both decoders trim the same number of
  // seconds after opening the complete stream on a long-pause resume.
  if (track.format === "ogg" || track.format === "wav") {
    spec.format = track.format
    spec.trim = spec.start * track.seconds
    spec.start = 0
  }
  return spec
}

// What Mpv.load() needs for the same track: format, resume trim, loudness gain, and pause state.
function playerSpec(track, startFraction, paused) {
  var f = fetchSpec(track, startFraction)
  var spec = {}
  if (f.format) spec.format = f.format
  if (f.trim > 0) spec.trim = f.trim
  if (track && typeof track.gainDb === "number" && isFinite(track.gainDb)
      && track.gainDb >= -18 && track.gainDb <= 12 && Math.abs(track.gainDb) >= 0.05) {
    spec.gainDb = track.gainDb
  }
  if (paused) spec.paused = true
  return spec
}
