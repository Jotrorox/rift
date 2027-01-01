import { esc } from './guides.mjs'
import { landing } from './home.mjs'

const icons = {
  search: '<circle cx="10.5" cy="10.5" r="6.8"/><path d="m16 16 5 5"/>',
  external: '<path d="M5 19 19 5M6 5h13v13"/>',
  close: '<path d="m5 5 14 14m0-14L5 19"/>',
  theme: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5"/>',
}
const icon = name => `<svg width="20" height="20" aria-hidden="true" viewBox="0 0 24 24"
  stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" fill="none">${icons[name]}</svg>`

function document({ base }, title, description, body, home = false) {
  return `<!doctype html>
<html lang="en" data-base="${base}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>${esc(title)}</title>
  <meta name="description" content="${esc(description)}">
  <link rel="icon" type="image/svg+xml" href="${base}assets/rift.svg">
  <link rel="preload" href="${base}assets/plus-jakarta-sans.woff2" as="font" type="font/woff2" crossorigin>
  ${home ? '<meta name="theme-color" content="#090c20">' : `<script src="${base}assets/theme.js"></script>`}
  <link rel="stylesheet" href="${base}assets/common.css">
  <link rel="stylesheet" href="${base}assets/${home ? 'home' : 'style'}.css">
  <script type="module" src="${base}assets/app.js"></script>
  ${home ? `<script type="module" src="${base}assets/home.js"></script>` : ''}
</head>
<body id="top"${home ? ' class="starwell"' : ''}>
<a class="skip" href="#main">Skip to content</a>
${body}
<dialog id="search" aria-label="Search guides">
  <form method="dialog">
    ${icon('search')}
    <input type="search" autofocus placeholder="Search guides, settings, commands…" autocomplete="off"
      aria-label="Search guides" role="combobox" aria-controls="matches" aria-expanded="true" aria-autocomplete="list">
    <button aria-label="Close search" type="submit">${icon('close')}</button>
  </form>
  <p role="status"></p>
  <div role="listbox" aria-label="Search results" id="matches"></div>
</dialog>
</body>
</html>`
}

export function home(site) {
  return document(site, 'Rift — Minecraft Java Edition proxy',
    'Rift is an open-source Minecraft Java Edition proxy. Connect multiple servers on one port and route players with Lua.',
    landing(site), true)
}

function layout(site, title, description, main, page = null) {
  const { base, github, version } = site
  return document(site, `${title} · Rift`, description, `
<header class="masthead">
  <nav class="wrap" aria-label="Main">
    <a class="brand" href="${base}"><img width="34" height="34" src="${base}assets/rift.svg" alt="">Rift</a>
    <a class="version" href="${github}/releases">v${esc(version)}</a>
    <a class="guides-link" href="${base}docs/">Guides</a>
    <button class="open-search" type="button" aria-label="Search guides" aria-haspopup="dialog" data-search>
      ${icon('search')}<span>Search guides</span><kbd>/</kbd>
    </button>
    <a class="source" href="${github}">GitHub ${icon('external')}</a>
    <button type="button" class="theme" aria-label="Toggle color theme" title="Toggle color theme" data-theme-button>${icon('theme')}</button>
  </nav>
</header>
${main}
<footer>
  <div class="wrap">
    <a href="${base}docs/">Rift documentation</a>
    ${page ? `<a href="${github}/blob/${site.ref}/${page.file}">View source ${icon('external')}</a>` : `<a href="${github}">GitHub ${icon('external')}</a>`}
    <a href="#top">Back to top ↑</a>
  </div>
</footer>`)
}

function chapterLinks(pages, current) {
  return pages.map(p => `<a href="${p.href}"${p === current ? ' aria-current="page"' : ''}>${esc(p.label)}</a>`).join('')
}

export function directory(site) {
  return layout(site, 'Guides', 'Setup instructions, operator guides, and plugin references for Rift.', `
    <main id="main" class="directory wrap">
      <h1>Guides</h1>
      <p>New to Rift? Read the <a href="${site.base}docs/overview/">overview</a> or go straight to <a href="${site.base}docs/install/">installation</a>.</p>
      <div>${site.chapters.map(({ group, pages }) => `<section>
        <h2>${esc(group)}</h2>${chapterLinks(pages)}</section>`).join('')}</div>
    </main>`)
}

export function guide(site, page, index) {
  const sidebar = site.chapters.map(({ group, pages }) =>
    `<details${group === page.group ? ' open' : ''}><summary>${esc(group)}</summary>${chapterLinks(pages, page)}</details>`).join('')
  const toc = page.toc.map(h =>
    `<a class="level-${h.depth}" href="#${h.id}">${esc(h.label)}</a>`).join('')
  function step(target, direction) {
    return target ? `<a href="${target.href}"><small>${direction}</small>${esc(target.label)}</a>` : '<span></span>'
  }
  return layout(site, page.slug === 'overview' ? page.label : page.title, page.summary, `
    <main id="main" class="reading wrap">
      <nav class="sidebar" aria-label="Chapters">
        <a href="${site.base}docs/">All guides</a>${sidebar}
      </nav>
      <div class="body">
        <nav class="crumbs" aria-label="Breadcrumb"><a href="${site.base}docs/">Guides</a> / ${esc(page.group)}</nav>
        ${toc ? `<details class="mobile-toc"><summary>On this page</summary>${toc}</details>` : ''}
        <article>${page.content}</article>
        <nav class="steps" aria-label="Adjacent guides">
          ${step(site.pages[index - 1], '← Previous')}${step(site.pages[index + 1], 'Next →')}
        </nav>
      </div>
      ${toc ? `<nav class="toc" aria-label="On this page"><strong>On this page</strong>${toc}</nav>` : ''}
    </main>`, page)
}

export function missing(site) {
  return layout(site, 'Page not found', 'Look up a Rift guide.', `
    <main id="main" class="missing wrap">
      <h1>Page not found</h1>
      <p>Try the <a href="${site.base}docs/">guide directory</a> or search for a title or command.</p>
    </main>`)
}
