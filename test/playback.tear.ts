// Model-based test of the coupled playback core (Engine.js + Mpv.js + Queue.js + Catalog.js)
// under adversarial interleavings of user input, delayed/out-of-order mpv IPC,
// fetcher failures, player crashes, and virtual-clock timer expirations.
import { readFileSync } from "node:fs"
import { fileURLToPath } from "node:url"
import { assert, choice, expect, host, test, type Choice } from "@anomaly/tear/mbt"

function loadCore<T>(name: string, exports: string[]): T {
  const path = fileURLToPath(new URL(`../plugin/core/${name}.js`, import.meta.url))
  const source = readFileSync(path, "utf8").replace(/^\.pragma library\s*$/m, "")
  return new Function(`${source}\nreturn { ${exports.join(", ")} }`)() as T
}

function seeded(seed: number) {
  let s = seed >>> 0
  return () => {
    s = (s + 0x6D2B79F5) >>> 0
    let t = Math.imul(s ^ (s >>> 15), 1 | s)
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}

const Engine = loadCore<any>("Engine", ["create", "COALESCE_MS", "LOAD_TIMEOUT_MS", "RELEASE_MS", "IDLE_RELEASE_MS"])
const Mpv = loadCore<any>("Mpv", ["create"])
const Queue = loadCore<any>("Queue", ["create"])
const Catalog = loadCore<any>("Catalog", ["playerSpec"])

type Act =
  | { op: "play" }
  | { op: "pause" }
  | { op: "toggle" }
  | { op: "stop" }
  | { op: "skip" }
  | { op: "back" }
  | { op: "stepMood"; delta: 1 | -1 }
  | { op: "setMood"; id: string }
  | { op: "playerReady" }
  | { op: "playerCrash" }
  | { op: "fetcherReady" }
  | { op: "fetcherError"; kind: "offline" | "source" | "changed" }
  | { op: "fetcherExit"; code: number }
  | { op: "staleFetcherError" }
  | { op: "mpvDeliverReplies" }
  | { op: "mpvStarted" }
  | { op: "mpvPauseEcho"; value: boolean }
  | { op: "mpvEof" }
  | { op: "mpvJump"; dir: 1 | -1 }
  | { op: "mpvIdle" }
  | { op: "advance"; ms: number }

interface Snap {
  status: string
  wantPlay: boolean
  player: string
  playerPaused: boolean
  seq: number
  loadedSeq: number
  playingSeq: number
  released: boolean
  posRunning: boolean
  position: number
  trackPosition: number
  trackSerial: number
  moodIndex: number
  moodCount: number
  trackId: string | null
  canBack: boolean
  failureKind: string | null
  hasFetch: boolean
  fetchSeq: number | null
  timers: string[]
  pendingReplies: number
  hasTrackEntry: boolean
  hasSkipEntry: boolean
  hasBackEntry: boolean
  desiredMpvPause: boolean | null
}

interface PlaybackRig {
  e: any
  mpv: any
  now: number
  timers: Record<string, number>
  fetch: { seq: number; id: string; start: number } | null
  nextEntryId: number
  pendingReplies: Array<{ request_id: number; role: string }>
  trackEntryId: number | null
  skipEntryId: number | null
  backEntryId: number | null
  desiredMpvPause: boolean | null
  plantStalePause: boolean
  apply(a: Act): { ok: boolean; status: string; trackSerial: number }
  snapshot(): Snap
}

function makeCatalog() {
  const sizes: Record<string, number> = { calm: 4, pulse: 3, nature: 2 }
  const moods: any[] = []
  const tracks: Record<string, any> = {}
  for (const [id, n] of Object.entries(sizes)) {
    const ids = Array.from({ length: n }, (_, i) => `${id}-${i}`)
    for (const tid of ids) {
      tracks[tid] = {
        id: tid,
        mood: id,
        format: id === "nature" ? "ogg" : "mp3",
        title: tid,
        creator: "c",
        size: 100000,
        seconds: 120,
        gainDb: id === "nature" ? -2.0 : 0,
        location: { kind: "url", url: `https://example.org/${tid}`, crc32: "0123abcd" },
      }
    }
    moods.push({ id, label: id.toUpperCase(), tracks: ids })
  }
  return { moods, tracks }
}

function createRig(plantStalePause: boolean): PlaybackRig {
  const cat = makeCatalog()
  const rig: PlaybackRig = {
    e: null,
    mpv: null,
    now: 0,
    timers: {},
    fetch: null,
    nextEntryId: 1,
    pendingReplies: [],
    trackEntryId: null,
    skipEntryId: null,
    backEntryId: null,
    desiredMpvPause: null,
    plantStalePause,
    apply(a) {
      const feed = (msg: any) => {
        if (!rig.mpv) return
        for (const ev of rig.mpv.feed(msg)) rig.e.onPlayer(ev)
      }
      switch (a.op) {
        case "play": rig.e.play(); break
        case "pause": rig.e.pause(); break
        case "toggle": rig.e.toggle(); break
        case "stop": rig.e.stop(); break
        case "skip": rig.e.skip(); break
        case "back": rig.e.back(); break
        case "stepMood": rig.e.stepMood(a.delta); break
        case "setMood": rig.e.setMood(a.id); break
        case "playerReady":
          if (rig.e.player === "starting") {
            rig.mpv = Mpv.create()
            rig.mpv.hello()
            rig.pendingReplies = []
            rig.trackEntryId = null
            rig.skipEntryId = null
            rig.backEntryId = null
            rig.desiredMpvPause = false
            const savedPaused = rig.e.playerPaused
            rig.e.onPlayerReady()
            if (rig.plantStalePause) rig.e.playerPaused = savedPaused
          }
          break
        case "playerCrash":
          if (rig.e.player !== "down") {
            rig.mpv = null
            rig.pendingReplies = []
            rig.trackEntryId = null
            rig.skipEntryId = null
            rig.backEntryId = null
            rig.desiredMpvPause = null
            const savedPaused = rig.e.playerPaused
            rig.e.onPlayerExit({ expected: false, missing: false })
            if (rig.plantStalePause) rig.e.playerPaused = savedPaused
          }
          break
        case "fetcherReady":
          if (rig.fetch) rig.e.onFetcher(rig.fetch.seq, { ev: "ready" })
          break
        case "fetcherError":
          if (rig.fetch) rig.e.onFetcher(rig.fetch.seq, { ev: "error", kind: a.kind, detail: a.kind })
          break
        case "fetcherExit":
          if (rig.fetch) {
            const seq = rig.fetch.seq
            rig.fetch = null
            rig.e.onFetcherExit(seq, a.code)
          }
          break
        case "staleFetcherError":
          rig.e.onFetcher(Math.max(0, rig.e.seq - 1), { ev: "error", kind: "offline", detail: "stale" })
          break
        case "mpvDeliverReplies":
          if (rig.mpv && rig.pendingReplies.length > 0) {
            const replies = rig.pendingReplies.splice(0)
            for (const r of replies) {
              const eid = rig.nextEntryId++
              if (r.role === "track") rig.trackEntryId = eid
              else if (r.role === "skip") rig.skipEntryId = eid
              else if (r.role === "back") rig.backEntryId = eid
              feed({ request_id: r.request_id, error: "success", data: { playlist_entry_id: eid } })
            }
          }
          break
        case "mpvStarted":
          if (rig.mpv && rig.trackEntryId !== null) {
            feed({ event: "start-file", playlist_entry_id: rig.trackEntryId })
            feed({ event: "file-loaded" })
            feed({ event: "playback-restart" })
          }
          break
        case "mpvPauseEcho":
          if (rig.mpv) {
            feed({ event: "property-change", id: 1, name: "pause", data: a.value })
          }
          break
        case "mpvEof":
          if (rig.mpv && rig.trackEntryId !== null) {
            feed({ event: "end-file", reason: "eof", playlist_entry_id: rig.trackEntryId })
            if (rig.skipEntryId !== null) feed({ event: "start-file", playlist_entry_id: rig.skipEntryId })
          }
          break
        case "mpvJump":
          if (rig.mpv) {
            const marker = a.dir > 0 ? rig.skipEntryId : rig.backEntryId
            if (marker !== null) feed({ event: "start-file", playlist_entry_id: marker })
          }
          break
        case "mpvIdle":
          if (rig.mpv) feed({ event: "property-change", id: 2, name: "idle-active", data: true })
          break
        case "advance": {
          const end = rig.now + a.ms
          for (;;) {
            const due = Object.entries(rig.timers)
              .filter(([, t]) => t <= end)
              .sort((x, y) => x[1] - y[1])[0]
            if (!due) break
            rig.now = due[1]
            delete rig.timers[due[0]]
            rig.e.onTimer(due[0])
          }
          rig.now = end
          break
        }
      }
      return { ok: true, status: rig.e.status, trackSerial: rig.e.trackSerial }
    },
    snapshot() {
      const t = rig.e.track()
      return {
        status: rig.e.status,
        wantPlay: rig.e.wantPlay,
        player: rig.e.player,
        playerPaused: rig.e.playerPaused,
        seq: rig.e.seq,
        loadedSeq: rig.e.loadedSeq,
        playingSeq: rig.e.playingSeq,
        released: rig.e.released,
        posRunning: rig.e.posRunning,
        position: rig.e.position(),
        trackPosition: rig.e.trackPosition(),
        trackSerial: rig.e.trackSerial,
        moodIndex: rig.e.moodIndex,
        moodCount: cat.moods.length,
        trackId: t ? t.id : null,
        canBack: rig.e.canBack(),
        failureKind: rig.e.failure ? rig.e.failure.kind : null,
        hasFetch: rig.fetch !== null,
        fetchSeq: rig.fetch ? rig.fetch.seq : null,
        timers: Object.keys(rig.timers).sort(),
        pendingReplies: rig.pendingReplies.length,
        hasTrackEntry: rig.trackEntryId !== null,
        hasSkipEntry: rig.skipEntryId !== null,
        hasBackEntry: rig.backEntryId !== null,
        desiredMpvPause: rig.desiredMpvPause,
      }
    },
  }

  const fx = {
    now: () => rig.now,
    timer: (name: string, ms: number) => {
      if (ms < 0) delete rig.timers[name]
      else rig.timers[name] = rig.now + ms
    },
    startPlayer: () => {},
    stopPlayer: () => {
      rig.mpv = null
      rig.pendingReplies = []
      rig.trackEntryId = null
      rig.skipEntryId = null
      rig.backEntryId = null
      rig.desiredMpvPause = null
    },
    playerLoad: (seq: number, title: string, track: any, startFraction: number, startPaused: boolean) => {
      if (!rig.mpv) return
      const spec = Catalog.playerSpec(track, startFraction, startPaused)
      const cmds = rig.mpv.load(seq, `/run/mood/${seq}.fifo`, title, spec)
      rig.pendingReplies = [
        { request_id: cmds[1].request_id, role: "track" },
        { request_id: cmds[2].request_id, role: "skip" },
        { request_id: cmds[3].request_id, role: "back" },
      ]
      rig.trackEntryId = null
      rig.skipEntryId = null
      rig.backEntryId = null
      rig.desiredMpvPause = !!spec.paused
    },
    playerCommand: (command: any[]) => {
      if (command[0] === "set_property" && command[1] === "pause") {
        rig.desiredMpvPause = !!command[2]
      } else if (command[0] === "stop") {
        rig.trackEntryId = null
        rig.skipEntryId = null
        rig.backEntryId = null
      }
    },
    playerAsk: () => {},
    startFetcher: (seq: number, track: any, start: number) => {
      rig.fetch = { seq, id: track.id, start }
    },
    stopFetcher: () => { rig.fetch = null },
    featuresReset: () => {},
    save: () => {},
    emit: () => {},
    changed: () => {},
  }

  let qSeed = 1
  rig.e = Engine.create(fx, cat, { makeQueue: (ids: string[]) => Queue.create(ids, seeded(qSeed++)) })
  return rig
}

const playback = host<PlaybackRig, Act, { ok: boolean; status: string; trackSerial: number }, Snap>({
  open: (ctx) => createRig(ctx?.bug === "stale-player-paused"),
  act: (rig, a) => rig.apply(a),
  observe: (rig) => rig.snapshot(),
})

interface TrackState {
  prevSerial: number
}

const VALID_STATUSES = new Set(["stopped", "loading", "playing", "paused", "failed", "offline"])

export default test<Act, TrackState, { playback: typeof playback }>({
  id: "playback-state-machine",
  bug: "stale-player-paused",
  maxSteps: 48,
  hosts: { playback },
  state: () => ({ prevSerial: 0 }),
  cover: {
    "state:playing": 35,
    "state:paused": 20,
    "state:offline": 20,
    "state:failed": 20,
    "state:released-pause": 5,
  },
  choices(w): Choice<Act>[] {
    const s = w.snapshots.playback
    const list: Choice<Act>[] = [
      choice<Act>({ op: "play" }, s.status === "stopped" || s.status === "paused" ? 12 : 2),
      choice<Act>({ op: "pause" }, s.status === "playing" ? 14 : 1),
      choice<Act>({ op: "toggle" }, s.status === "playing" || s.status === "paused" ? 8 : 2),
      choice<Act>({ op: "skip" }, s.status === "playing" ? 4 : 1),
      choice<Act>({ op: "back" }, s.canBack ? 4 : 1),
      choice<Act>({ op: "stop" }, 1),
      choice<Act>({ op: "stepMood", delta: 1 }, 2),
      choice<Act>({ op: "stepMood", delta: -1 }, 1),
      choice<Act>({ op: "setMood", id: "nature" }, 1),
      choice<Act>({ op: "advance", ms: 100 }, 2),
      choice<Act>({ op: "advance", ms: 300 }, s.timers.includes("load") ? 22 : 2),
      choice<Act>({ op: "advance", ms: 5000 }, s.status === "offline" || s.status === "failed" ? 6 : 2),
      choice<Act>({ op: "advance", ms: 30000 }, s.status === "loading" ? 1 : 2),
      choice<Act>({ op: "advance", ms: 600000 }, s.status === "paused" && !s.released ? 18 : 1),
      choice<Act>({ op: "staleFetcherError" }, 1),
    ]
    if (s.player === "starting") {
      list.push(choice<Act>({ op: "playerReady" }, 22))
      list.push(choice<Act>({ op: "playerCrash" }, 2))
    }
    if (s.player === "ready") {
      list.push(choice<Act>({ op: "playerCrash" }, 1))
      list.push(choice<Act>({ op: "mpvIdle" }, 1))
      if (s.desiredMpvPause !== null && s.desiredMpvPause !== s.playerPaused) {
        list.push(choice<Act>({ op: "mpvPauseEcho", value: s.desiredMpvPause }, 18))
      } else if (s.desiredMpvPause !== null) {
        list.push(choice<Act>({ op: "mpvPauseEcho", value: s.desiredMpvPause }, 2))
      }
      list.push(choice<Act>({ op: "mpvPauseEcho", value: !s.playerPaused }, 2))
    }
    if (s.hasFetch) {
      list.push(choice<Act>({ op: "fetcherReady" }, s.status === "loading" && s.loadedSeq !== s.seq ? 22 : 2))
      list.push(choice<Act>({ op: "fetcherError", kind: "offline" }, 3))
      list.push(choice<Act>({ op: "fetcherError", kind: "source" }, 3))
      list.push(choice<Act>({ op: "fetcherError", kind: "changed" }, 1))
      list.push(choice<Act>({ op: "fetcherExit", code: 2 }, 1))
    }
    if (s.pendingReplies > 0) {
      list.push(choice<Act>({ op: "mpvDeliverReplies" }, 24))
    }
    if (s.hasTrackEntry) {
      list.push(choice<Act>({ op: "mpvStarted" }, s.status === "loading" ? 26 : 2))
      list.push(choice<Act>({ op: "mpvEof" }, s.status === "playing" ? 4 : 1))
    }
    if (s.hasSkipEntry) list.push(choice<Act>({ op: "mpvJump", dir: 1 }, 2))
    if (s.hasBackEntry) list.push(choice<Act>({ op: "mpvJump", dir: -1 }, 2))
    return list
  },
  act(w, a) {
    w.hosts.playback.send(a)
  },
  reply(w, _sent, reply) {
    assert(reply.trackSerial >= w.state.prevSerial, "monotonic-track-serial", `${reply.trackSerial} < ${w.state.prevSerial}`)
    w.state.prevSerial = reply.trackSerial
  },
  check(w) {
    const s = w.snapshots.playback
    assert(VALID_STATUSES.has(s.status), "valid-status", `unexpected status ${s.status}`)
    assert(s.moodIndex >= 0 && s.moodIndex < s.moodCount, "valid-mood-index", `moodIndex=${s.moodIndex}`)
    assert(s.trackSerial >= w.state.prevSerial, "monotonic-track-serial-snap", `${s.trackSerial} < ${w.state.prevSerial}`)
    assert(Number.isFinite(s.position) && s.position >= 0, "non-negative-position", `pos=${s.position}`)
    assert(Number.isFinite(s.trackPosition) && s.trackPosition >= 0, "non-negative-track-position", `tpos=${s.trackPosition}`)

    w.collect(`state:${s.status}`)
    if (s.status === "paused" && s.released) w.collect("state:released-pause")

    if (s.player === "down") {
      assert(!s.playerPaused, "down-clears-player-paused", "playerPaused stayed true while player is down")
      expect(s.loadedSeq, "down-clears-loaded-seq").toEqual(-1)
    }

    if (s.status === "playing") {
      expect(s.player, "playing-requires-ready-player").toEqual("ready")
      expect(s.loadedSeq, "playing-loaded-matches-seq").toEqual(s.seq)
      expect(s.playingSeq, "playing-seq-matches-seq").toEqual(s.seq)
      expect(s.posRunning, "playing-runs-position").toEqual(true)
      expect(s.failureKind, "playing-clears-failure").toEqual(null)
      assert(s.trackId !== null, "playing-has-track", "playing with null track")
    }

    if (s.status === "paused") {
      expect(s.posRunning, "paused-freezes-position").toEqual(false)
      if (s.released) {
        expect(s.player, "released-pause-player-down").toEqual("down")
        expect(s.loadedSeq, "released-pause-no-loaded-seq").toEqual(-1)
      } else {
        expect(s.player, "held-pause-player-ready").toEqual("ready")
        expect(s.loadedSeq, "held-pause-loaded-matches-seq").toEqual(s.seq)
        assert(!s.wantPlay || s.desiredMpvPause === false, "play-not-lost",
          `paused with wantPlay=true while mpv pause intent is ${s.desiredMpvPause}`)
      }
    }

    if (s.status === "stopped") {
      expect(s.posRunning, "stopped-freezes-position").toEqual(false)
      expect(s.hasFetch, "stopped-has-no-fetch").toEqual(false)
      for (const forbidden of ["load", "retry", "watchdog", "sync"]) {
        assert(!s.timers.includes(forbidden), "stopped-no-active-timers", `timer ${forbidden} still set while stopped`)
      }
    }

    if (s.status === "loading") {
      assert(
        s.timers.includes("load") || s.timers.includes("watchdog"),
        "loading-always-bounded",
        `loading has neither load nor watchdog timer (player=${s.player}, timers=${s.timers.join(",")})`
      )
    }

    if (s.status === "offline" || s.status === "failed") {
      assert(s.failureKind !== null, "error-has-failure-kind", `${s.status} with null failure`)
      if (s.wantPlay) {
        assert(s.timers.includes("retry"), "error-with-wantPlay-schedules-retry", `${s.status} with wantPlay=true has no retry timer`)
      }
    }
  },
})
