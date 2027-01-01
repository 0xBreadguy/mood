<p align="center">
  <img src="preview.png" alt="mood: background music that lives in your Omarchy bar" width="100%">
</p>

# mood

[![Version 0.2.0](https://img.shields.io/badge/version-0.2.0-555555?style=flat-square)](manifest.json)
[![CI](https://github.com/0xBreadguy/mood/actions/workflows/ci.yml/badge.svg)](https://github.com/0xBreadguy/mood/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue?style=flat-square)](LICENSE)
![Platform: Omarchy](https://img.shields.io/badge/platform-Omarchy-5c6b73?style=flat-square)
![Built with: QML & Python](https://img.shields.io/badge/built%20with-QML%20%26%20Python-4b6f92?style=flat-square)
[![Catalog: 19 moods · 554 CC0 tracks](https://img.shields.io/badge/catalog-19%20moods%20%C2%B7%20554%20CC0%20tracks-2ea44f?style=flat-square)](catalog/categories.json)

**Music beneath your work.** A quiet music plugin for [Omarchy](https://omarchy.org) that puts one small acoustic comb in your bar. Pick a mood, hit play, and get back to what you're doing. The comb shows the mood and playback state while doubling as the control, with zero song titles, album art, or queue clutter.

[How it looks](#how-it-looks) · [Install](#install) · [Controls](#controls) · [Go deeper](#go-deeper)

It streams 554 CC0 tracks on demand, one at a time, from
[Open Lo-Fi](https://github.com/btahir/open-lofi),
[Alec Penn Radio](https://archive.org/search?query=creator%3A%22Alec+Penn+Radio%22),
[mood-audio](https://github.com/0xBreadguy/mood-audio/releases/tag/v0.2.0),
[CC0 Media Library](https://github.com/jfpx/cc0-media-library), and
[Leminno](https://github.com/Leminno-org/ambient-sounds-library).
Try Chillstep or Synthwave for a beat, Zen for meditation, or Nature for
ambient fieldscapes. Nothing downloads in bulk, nothing touches disk, and
nothing plays until you ask.

> Checked on Omarchy 4.6.3. All 26 first-party `mood-audio` v0.2.0 tracks were
> audited for mastering and listening defects; a full listening pass across all
> 554 catalog tracks is still ahead.

## How it looks

![The mood bar item rolling through its states, gestures, and mood switches](docs/states.gif)

Right-click the bar item for all 19 moods, manual controls, and settings. You
can also sample a custom highlight color straight off your screen:

![The mood popup: first-open bar controls, manual controls, and custom highlight settings](docs/popup.png)

Three motion styles follow the plugin's own audio (never system sound):
**Resonance**, **Impulse**, or **Steady** (`0%` shell CPU):

![Resonance, Impulse, and Steady animations playing over the same track](docs/variants.gif)

## Install

Uses `mpv`, `python`, `ffmpeg`, and `hyprpicker`, all included in a stock
Omarchy install. Media keys also use `mpv-mpris` (also shipped by default);
without it everything else still works.

```sh
omarchy plugin add https://github.com/0xBreadguy/mood --enable
```

Update or remove it anytime:

```sh
omarchy plugin update 0xbreadguy.mood && omarchy restart shell
```

```sh
omarchy plugin remove 0xbreadguy.mood    # stops playback and removes the widget
rm -r ~/.local/state/mood                # clears saved last mood and guide state
```

Cloning or pulling this repo installs nothing by itself.

### What it touches

The plugin runs inside the Omarchy shell like any other plugin (unsandboxed,
as your user), so here's everything it touches outside its own folder:

- **Network:** only when you press play, and only over HTTPS (up to 5 HTTPS
  redirects) to fetch one track at a time from `archive.org` and GitHub
  Releases (plus their CDN redirect hosts). No accounts, no analytics.
- **Processes:** `mpv` plays, a stdlib Python fetcher streams the track into it,
  `ffmpeg` analyzes each track for a second or two, and `hyprpicker` runs only
  when you pick a highlight color off the screen. Removing the plugin shuts
  them all down.
- **Files:** writes `~/.local/state/mood/state.json` (last mood and first-open
  guide state), plus mpv's control socket and per-track pipes under
  `$XDG_RUNTIME_DIR/mood`. Track audio is never written to disk.
- **Your config:** untouched. `mpv` runs with `--no-config`, and widget
  settings live in your normal Omarchy bar entry.
- **No sudo, no background services, no installers.**

## Controls

| Input | Action |
| --- | --- |
| Click | Play or pause |
| Scroll down / up | Skip, or go back to the track you last heard |
| Scroll sideways | Next or previous mood (or hold right-click + scroll) |
| Right-click | Open the mood popup and settings |
| Media keys | Play/pause, skip, and back |

Swap vertical and sideways scroll in Settings, or script the plugin directly
(`omarchy-shell mood toggle | skip | back | step 1 | set late-night | popup | status`).

## Go deeper

- [Playback & sources](docs/playback.md): on-demand CC0 streaming, audio
  analysis, loudness leveling, and resource costs.
- [Surfaces](docs/surfaces.md): how the bar visual works and how to build a
  look of your own.
- [Contributing](CONTRIBUTING.md): local dev workflow, catalog updates, and
  tests (`node --test test/*.test.mjs`, `bun run test:tear`,
  `python3 -m unittest discover -s test`, `tools/box-check.sh`).

Omarchy only. [MIT](LICENSE) for the plugin code; streamed tracks keep their
upstream CC0 licenses, and no music files are bundled here. The name is the
premise: it's written lowercase.
