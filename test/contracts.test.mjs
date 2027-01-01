// Mechanical contract checks for the plugin manifest, surfaces, QML safety,
// and i18n keys. Catches Omarchy plugin regressions offline in CI.
import assert from "node:assert/strict"
import { existsSync, lstatSync, readdirSync, readFileSync } from "node:fs"
import { join } from "node:path"
import { test } from "node:test"
import { fileURLToPath } from "node:url"

const ROOT = fileURLToPath(new URL("../", import.meta.url))

function qmlFiles(dir) {
  const out = []
  for (const ent of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, ent.name)
    if (ent.isDirectory()) out.push(...qmlFiles(full))
    else if (ent.name.endsWith(".qml")) out.push(full)
  }
  return out
}

test("manifest.json declares valid entry points and schema keys", () => {
  const manifest = JSON.parse(readFileSync(join(ROOT, "manifest.json"), "utf8"))
  assert.equal(manifest.schemaVersion, 1)
  assert.equal(manifest.id, "0xbreadguy.mood")
  assert.equal(manifest.name, "mood")
  assert.ok(existsSync(join(ROOT, manifest.entryPoints.service)))
  assert.ok(existsSync(join(ROOT, manifest.entryPoints.barWidget)))
  const defaults = Object.keys(manifest.barWidget.defaults).sort()
  const schemaKeys = manifest.barWidget.schema.map(s => s.key).sort()
  assert.deepEqual(schemaKeys, defaults, "every default setting must have a schema entry")
})

test("surfaces/index.json lists existing surfaces with Bar.qml and Popup.qml", () => {
  const idx = JSON.parse(readFileSync(join(ROOT, "plugin/surfaces/index.json"), "utf8"))
  assert.ok(Array.isArray(idx.surfaces) && idx.surfaces.length >= 1)
  for (const s of [...idx.surfaces, { id: "plain", name: "Plain" }]) {
    assert.match(s.id, /^[a-z0-9][a-z0-9-]{0,31}$/)
    assert.ok(existsSync(join(ROOT, "plugin/surfaces", s.id, "Bar.qml")), `${s.id}/Bar.qml missing`)
    assert.ok(existsSync(join(ROOT, "plugin/surfaces", s.id, "Popup.qml")), `${s.id}/Popup.qml missing`)
  }
})

test("every QML Text element sets textFormat: Text.PlainText", () => {
  for (const file of qmlFiles(join(ROOT, "plugin"))) {
    const src = readFileSync(file, "utf8")
    const matches = [...src.matchAll(/(?:^|[^A-Za-z0-9_])Text\s*\{/gm)]
    for (const m of matches) {
      const lineStart = src.lastIndexOf("\n", m.index) + 1
      if (src.slice(lineStart, m.index).includes("//")) continue
      const block = src.slice(m.index, m.index + 320)
      assert.match(block, /textFormat:\s*Text\.PlainText/, `${file} has a Text without textFormat: Text.PlainText`)
    }
  }
})

test("QML animations use Style.duration() instead of bare millisecond literals", () => {
  for (const file of qmlFiles(join(ROOT, "plugin"))) {
    const src = readFileSync(file, "utf8")
    const bare = [...src.matchAll(/\bduration:\s*[0-9]+/g)]
    assert.equal(bare.length, 0, `${file} has bare animation duration(s): ${bare.map(m => m[0]).join(", ")}`)
  }
})

test("surface Bar.qml files do not own pointer or wheel input", () => {
  const surfacesDir = join(ROOT, "plugin/surfaces")
  for (const ent of readdirSync(surfacesDir, { withFileTypes: true })) {
    if (!ent.isDirectory()) continue
    const bar = join(surfacesDir, ent.name, "Bar.qml")
    const src = readFileSync(bar, "utf8")
    assert.doesNotMatch(src, /\b(MouseArea|WheelHandler|TapHandler|DragHandler)\b/,
      `${bar} must not add its own input handler`)
  }
})

test("every static i18n key referenced in QML exists in plugin/i18n/en.json", () => {
  const catalog = JSON.parse(readFileSync(join(ROOT, "plugin/i18n/en.json"), "utf8"))
  for (const file of qmlFiles(join(ROOT, "plugin"))) {
    const src = readFileSync(file, "utf8")
    for (const m of src.matchAll(/\b(?:translations\.t|t)\("([a-z0-9._-]+)"\)/g)) {
      const key = m[1]
      assert.ok(Object.prototype.hasOwnProperty.call(catalog, key), `${file} references missing i18n key "${key}"`)
    }
  }
})

test("plugin checkout contains no symlinks (matches omarchy plugin validate)", () => {
  const symlinks = []
  function walk(dir) {
    for (const ent of readdirSync(dir)) {
      if (ent === ".git") continue
      const full = join(dir, ent)
      const st = lstatSync(full)
      if (st.isSymbolicLink()) symlinks.push(full)
      else if (st.isDirectory()) walk(full)
    }
  }
  walk(ROOT)
  assert.deepEqual(symlinks, [], `symlinks break omarchy plugin validate: ${symlinks.join(", ")}`)
})
