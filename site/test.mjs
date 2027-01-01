import assert from 'node:assert/strict'
import { test } from 'node:test'
import { mkdtempSync, readdirSync, readFileSync, rmSync, statSync } from 'node:fs'
import { join } from 'node:path'
import { parse } from 'parse5'
import { build } from './build.mjs'
import { codeBlock } from './guides.mjs'
import { search } from './assets/search.js'

function *traverse(node) {
  if (node.tagName) yield node
  for (const child of node.childNodes || []) yield *traverse(child)
}

function verify(out, site) {
  const anchors = new Map(), links = []
  const files = readdirSync(out, { recursive: true }).sort()
  for (const file of files.filter(f => f.endsWith('.html'))) {
    const ids = new Set()
    anchors.set(file, ids)
    let heads = 0
    const doc = parse(readFileSync(join(out, file), 'utf8'))
    for (const node of traverse(doc)) {
      if (node.tagName === 'h1') heads++
      const attrs = Object.fromEntries(node.attrs.map(a => [a.name, a.value]))
      if (attrs.id) {
        assert(!ids.has(attrs.id), `Duplicate anchor ${file}#${attrs.id}`)
        ids.add(attrs.id)
      }
      if (node.tagName === 'html') assert.equal(attrs['data-base'], site.base)
      for (const link of [attrs.href, attrs.src]) if (link !== undefined) links.push([file, link])
    }
    assert.equal(heads, 1, file)
  }
  assert.equal(anchors.size, site.pages.length + 3)
  for (const { href } of site.index) links.push(['assets/search.json', href])
  for (const file of files.filter(f => f.endsWith('.css'))) {
    const css = readFileSync(join(out, file), 'utf8')
    for (const [, href] of css.matchAll(/url\(["']?([^)"']+)["']?\)/g)) links.push([file, href])
  }
  const base = 'https://docs.example' + site.base
  for (const [file, link] of links) {
    const url = new URL(link, base + file)
    assert(['https:', 'http:', 'mailto:'].includes(url.protocol), `Unexpected URL ${link}`)
    if (url.origin !== 'https://docs.example') continue
    assert(url.pathname.startsWith(site.base), `${file}: outside base ${url}`)
    const target = decodeURIComponent(url.pathname.slice(site.base.length)) +
      (url.pathname.endsWith('/') ? 'index.html' : '')
    assert(files.includes(target), `${file}: missing ${target}`)
    if (url.hash) {
      const fragment = decodeURIComponent(url.hash.slice(1))
      assert(anchors.get(target)?.has(fragment), `${file}: missing ${target}#${fragment}`)
    }
  }
  return files.filter(file => statSync(join(out, file)).isFile())
}

test('reproducible site, every internal link, fragment, search target and static asset', t => {
  const tmp = mkdtempSync(join(import.meta.dirname, '.test-'))
  t.after(() => rmSync(tmp, { recursive: true, force: true }))
  const first = join(tmp, 'a'), second = join(tmp, 'b')
  const site = build({ base: '/group/rift', out: first })
  assert.equal(site.base, '/group/rift/')
  const files = verify(first, site)
  const home = readFileSync(join(first, 'index.html'), 'utf8')
  assert(home.includes(`href="${site.base}docs/"`))
  assert(home.includes(`src="${site.base}assets/starwell.webp"`))
  assert(home.includes(`href="${site.base}assets/rift.svg"`))
  assert.deepEqual(readFileSync(join(first, 'assets/rift.svg')),
    readFileSync(join(import.meta.dirname, '../src/web/rift.svg')))
  const repeat = build({ base: 'group/rift/', out: second })
  assert.deepEqual(files, verify(second, repeat))
  for (const file of files) {
    assert(readFileSync(join(first, file)).equals(readFileSync(join(second, file))), 'Changed output ' + file)
  }
  const index = JSON.parse(readFileSync(join(first, 'assets/search.json'), 'utf8'))
  assert.deepEqual(index, site.index)
  const routes = new Set(index.map(result => result.href))
  for (const page of site.pages) {
    assert(routes.has(page.href))
    for (const { id } of page.toc) assert(routes.has(page.href + '#' + id))
  }
  assert.equal(search(index, '  INSTALLATION  ')[0].href, site.base + 'docs/install/')
  assert(search(index, 'plugins restart').some(hit => hit.href.includes('docs/plugins/#')))
  assert(search(index, 'signed_chat').some(hit => hit.href.includes('authentication/')))
  assert.deepEqual(search(index, 'nonesuchcommand-not-present-77'), [])
  assert(search(index, '').length > 0)
  t.diagnostic(`Verified ${site.pages.length} guides, ${index.length} sections and ${files.length} files`)
})

test('root deployment and pinned source references', t => {
  const out = mkdtempSync(join(import.meta.dirname, '.test-'))
  t.after(() => rmSync(out, { recursive: true, force: true }))
  const site = build({ ref: 'a1b2c3', repo: 'fork/project', out })
  assert.equal(site.base, '/')
  verify(out, site)
  const home = readFileSync(join(out, 'index.html'), 'utf8')
  assert(home.includes('href="https://github.com/fork/project/releases/latest"'))
  assert(home.includes('href="https://github.com/fork/project/blob/a1b2c3/LICENSE"'))
  const overview = readFileSync(join(out, 'docs/overview/index.html'), 'utf8')
  assert.match(overview, /href="https:\/\/github\.com\/fork\/project\/blob\/a1b2c3\/README.md"/)
  assert.match(overview, /href="\/docs\/install\/"/)
  assert.match(overview, /href="https:\/\/github\.com\/fork\/project\/blob\/a1b2c3\/gyr.version"/)
})

test('configuration and unhighlighted code are safe to embed', () => {
  assert.throws(() => build({ base: '/rift/../test' }), /Invalid site base/)
  assert.throws(() => build({ ref: '" onload="bad' }), /Invalid site base/)
  assert.match(codeBlock('<bad>&', 'unrecognized'), /&lt;bad&gt;&amp;/)
})
