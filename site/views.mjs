import { codeBlock, esc } from './guides.mjs'

const icons = {
  search: '<circle cx="10.5" cy="10.5" r="6.8"/><path d="m16 16 5 5"/>',
  arrow: '<path d="M3 12h17m-7-7 7 7-7 7"/>',
  external: '<path d="M5 19 19 5M6 5h13v13"/>',
  close: '<path d="m5 5 14 14m0-14L5 19"/>',
  theme: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5"/>',
}
const icon = name => `<svg width="20" height="20" aria-hidden="true" viewBox="0 0 24 24"
  stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" fill="none">${icons[name]}</svg>`

function layout(site, title, description, main, page = null) {
  const { base, github, version } = site
  return `<!doctype html>
<html lang="en" data-base="${base}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>${esc(title)} · Rift</title>
  <meta name="description" content="${esc(description)}">
  <link rel="icon" type="image/svg+xml" href="${base}assets/mark.svg">
  <link rel="preload" href="${base}assets/sans.woff2" as="font" type="font/woff2" crossorigin>
  <script src="${base}assets/theme.js"></script>
  <link rel="stylesheet" href="${base}assets/style.css">
  <script type="module" src="${base}assets/app.js"></script>
</head>
<body id="top">
<a class="skip" href="#main">Skip to content</a>
<header class="masthead">
  <nav class="wrap" aria-label="Main">
    <a class="brand" href="${base}"><img width="34" height="34" src="${base}assets/mark.svg" alt="">Rift</a>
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
</footer>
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
  const { base } = site
  const intro = 'Rift is a Minecraft Java Edition proxy. Give your servers one address and let players switch worlds without reconnecting.'
  const steps = [
    ['install', 'Install Rift', 'Get a release or build the proxy from source.'],
    ['lua', 'Configure routing', 'Choose a backend for each hostname in Lua.'],
    ['authentication', 'Open your network', 'Set up player authentication and forwarding before going public.'],
  ]
  return layout(site, 'Minecraft Java Edition proxy', intro, `
    <main id="main">
      <section class="hero wrap">
        <div>
          <h1>Route players<br>between <em>worlds.</em></h1>
          <p>${intro}</p>
          <div class="actions">
            <a class="primary" href="${base}docs/install/">Get started ${icon('arrow')}</a>
            <a href="${base}docs/">Browse guides</a>
          </div>
        </div>
        <img src="${base}assets/network.svg" width="600" height="432"
          alt="Rift routes players from a single proxy to the Lobby and Games servers.">
      </section>
      <section class="first-run">
        <div class="wrap">
          <div>
            <h2>Start a network</h2>
            <ol>
              ${steps.map(([slug, name, summary]) => `<li><a href="${base}docs/${slug}/">${name} ${icon('arrow')}</a><p>${summary}</p></li>`).join('')}
            </ol>
          </div>
          <div>
            <h2>Try it locally</h2>
            <p>Start a private offline-mode backend on <code>127.0.0.1:25566</code>. With Rift on your path, run these commands in an empty directory.</p>
            ${codeBlock('rift init\nrift check\nrift --watch', 'sh')}
            <p>Connect Minecraft to <code>127.0.0.1:25565</code>. This starter accepts local connections only.</p>
          </div>
        </div>
      </section>
    </main>`)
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
