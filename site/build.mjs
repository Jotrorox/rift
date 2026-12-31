import { cpSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { root, guides } from './guides.mjs'
import { directory, guide, home, missing } from './views.mjs'

const source = import.meta.dirname

export function build({
  base = '/', repo = 'Jotrorox/rift', ref = 'master', out = join(source, 'dist'),
} = {}) {
  const parts = base.split('/').filter(Boolean)
  if (parts.some(p => !/^[\w.-]+$/.test(p) || p === '.' || p === '..') ||
      !/^[\w.-]+\/[\w.-]+$/.test(repo) || !/^[\w.-]+$/.test(ref)) {
    throw new Error('Invalid site base, repository, or revision')
  }
  const site = {
    base: parts.length ? `/${parts.join('/')}/` : '/',
    github: `https://github.com/${repo}`, ref,
    version: readFileSync(join(root, 'VERSION'), 'utf8').trim(),
  }
  guides(site)
  if (out === join(source, 'dist')) rmSync(out, { recursive: true, force: true })
  cpSync(join(source, 'assets'), join(out, 'assets'), { recursive: true })
  for (const [name, pkg, font] of [
    ['sans', '@fontsource-variable/ibm-plex-sans', 'ibm-plex-sans-latin-wght-normal.woff2'],
    ['mono', '@fontsource/ibm-plex-mono', 'ibm-plex-mono-latin-400-normal.woff2'],
  ]) {
    const dir = join(source, 'node_modules', pkg)
    cpSync(join(dir, 'files', font), join(out, 'assets', name + '.woff2'))
    cpSync(join(dir, 'LICENSE'), join(out, 'assets', name + '-LICENSE.txt'))
  }
  const write = (file, content) => writeFileSync(join(out, file), content)
  write('assets/search.json', JSON.stringify(site.index))
  write('index.html', home(site))
  write('404.html', missing(site))
  mkdirSync(join(out, 'docs'))
  write('docs/index.html', directory(site))
  site.pages.forEach((page, index) => {
    mkdirSync(join(out, 'docs', page.slug))
    write(`docs/${page.slug}/index.html`, guide(site, page, index))
  })
  return site
}

if (import.meta.main) {
  const result = build({
    base: process.env.SITE_BASE, repo: process.env.SITE_REPO, ref: process.env.SITE_REF,
  })
  console.log(`Built ${result.pages.length} guides and ${result.index.length} searchable sections for ${result.base}`)
}
