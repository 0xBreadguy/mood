# Contributing

Start with [README.md](README.md). The main bar surface shows only the current
mood and playback state — no track titles, album art, or queue clutter — and
the visual is also the control.

Keep changes focused and report actual test coverage and limits honestly
(silent Omabox runs do not substitute for listening to audio or checking
physical trackpads and monitors).

## Surfaces (looks)

To add or change the plugin's visual presentation, work inside a surface under
`plugin/surfaces/` and leave the playback and interaction mechanics alone.
Read [docs/surfaces.md](docs/surfaces.md) first for the full contract.

- Input handling, keyboard focus, accessible names, playback, and settings
  belong to the plugin core, not a surface.
- `plugin/surfaces/plain/` is the neutral reference and fallback, not a
  design.
- Verify custom surfaces against the behavior suite with
  `MOOD_SURFACE=<id> tools/box-check.sh`.

## Marketplace preview

`preview.png` is the plugin marketplace's card and detail image. The card
keeps only the middle band of it (about y 214–686 of 900), so the pitch lives
there. Regenerate it with `python3 -I tools/preview/compose.py preview.png`
from the native `@4x` Omabox captures beside that script; when `dolly` is on
`PATH`, `compose.py` renders both bar cards through `dolly-play.json` and
`dolly-name.json` (otherwise it falls back to crisp Lanczos scaling).
Recapture the `@4x` inputs if the bar item's look changes.

## Music catalog

- Do not edit `catalog/catalog.json` by hand. Regenerate it with
  `tools/build_catalog.py` and validate it with
  `tools/build_catalog.py --check`.
- Any new music source needs its source page, creator, verified license (see
  [docs/playback.md](docs/playback.md#music-sources-and-licenses)), and a
  listening pass. Do not equate an open code license with rights to its audio.

## Development and testing

Develop and test GUI changes inside an Omabox hidden desktop
(`omabox up --stock --audio --plugin "$PWD"`) rather than on a live desktop.
Cloning or pulling this repository must have no live-desktop side effects.

Run the checks before calling plugin work done:

```sh
bun install --frozen-lockfile
node --test test/*.test.mjs
bun run test:tear
python3 -m unittest discover -s test
tools/build_catalog.py --check
tools/box-check.sh
```

`package.json` is dev-only (for `@anomaly/tear` model tests) and is not required
to install or run the plugin on Omarchy.

## What stays out of Git

Do not commit credentials, local playback state, caches, downloaded music, or
machine-specific paths.

## License

Plugin code and documentation in this repository are released under the
[MIT License](LICENSE). Linked music tracks are not bundled here and remain
under their upstream CC0 dedications.
