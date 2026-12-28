import { readFileSync, readdirSync, statSync } from 'node:fs'
import { dirname, posix } from 'node:path'
import { Marked, Renderer } from 'marked'
import { parseFragment } from 'parse5'
import hljs from 'highlight.js'

// Keep the labels short enough for the sidebar. Page titles come from the documents.
const chapters = {
  'Get started': {
    overview: 'Overview', install: 'Installation', authentication: 'Authentication',
    deployment: 'Deployment', hardening: 'Deployment checklist',
  },
  'Configure Rift': {
    lua: 'Lua configuration', 'server-list': 'Server and tab lists', text: 'Player displays',
    bungeecord: 'BungeeCord messaging', queues: 'Queues and capacity',
  },
  'Operations': {
    admin: 'Admin commands', operations: 'Daily operations', http: 'Dashboard and HTTP API',
    monitoring: 'Monitoring', performance: 'Measuring performance', database: 'Databases',
  },
  'Hosting': {
    'managed-servers': 'Managed servers', 'managed-peers': 'Multiple hosts', nodes: 'Game-only hosts',
    templates: 'Git templates', backups: 'Backups and restores',
  },
  'Clusters': {
    clustering: 'Running multiple proxies', 'cluster-configuration': 'Configuration rollout',
    'shared-data': 'Shared data and recovery',
  },
  'Permissions': {
    permissions: 'Permissions', 'permissions-clients': 'Backend clients',
    'permissions-backends': 'Paper and Pumpkin',
  },
  'Plugins and interfaces': {
    plugins: 'Plugin overview', 'plugins-lua': 'LuaJIT plugins', 'plugins-c': 'C components',
    'plugins-go': 'Go components', 'plugins-rust': 'Rust components', dialogs: 'Dialogs',
    menus: 'Inventory menus', 'menus-internals': 'Menu delivery',
  },
  'Network services': {
    'host-services': 'Lua host services', messaging: 'Messaging', 'messaging-subjects': 'Messaging subjects',
    'bus-logins': 'Instance logins',
    'messaging-storage': 'Retained messages', 'remote-decisions': 'Remote decisions',
    'network-java': 'Java clients', 'network-protocol': 'Network protocol',
  },
  'Version support': {
    translation: 'Protocol translation', 'translation-flatten': 'Java 1.12.2 to 1.14',
    'translation-caves': 'Nether and Caves', 'translation-wild': 'Wild and Trails',
    'translation-trails': 'Java 1.20 to 1.20.2', 'translation-armored': 'Java 1.20.2 to 1.20.6',
    'translation-trials': 'Java 1.20.5 to 1.21.4',
  },
  'Contribute': { development: 'Development' },
}

export const root = dirname(import.meta.dirname)
export const esc = text => String(text).replaceAll('&', '&amp;').replaceAll('<', '&lt;')
  .replaceAll('>', '&gt;').replaceAll('"', '&quot;')

function plain(node) {
  if (node.nodeName === '#text') return node.value
  if (node.tagName === 'button') return ''
  const separator = ['tr', 'table', 'ol', 'ul', 'tbody', 'div', 'li'].includes(node.tagName) ? ' ' : ''
  return (node.childNodes || []).map(plain).join(separator).replace(/\s+/g, ' ').trim()
}

function rewrite(href, file, site, routes) {
  if (/^(https?:\/\/|mailto:|#)/i.test(href)) return href
  const [, path, suffix] = href.match(/^([^?#]*)(.*)$/)
  const target = posix.join(posix.dirname(file), decodeURIComponent(path))
  if (target.startsWith('../') || /[:\\]/.test(path) || path.startsWith('/')) {
    throw new Error(`${file}: invalid link ${href}`)
  }
  if (routes.has(target)) return routes.get(target) + suffix
  const kind = statSync(`${root}/${target}`).isDirectory() ? 'tree' : 'blob'
  return `${site.github}/${kind}/${site.ref}/${target.split('/').map(encodeURIComponent).join('/')}${suffix}`
}

export function codeBlock(text, lang = '') {
  const language = ({ sh: 'bash', toml: 'ini' })[lang] || lang
  const source = language && hljs.getLanguage(language)
    ? hljs.highlight(text, { language }).value : esc(text)
  return `<div class="code-block"><div class="code-bar"><span>${esc(lang || 'text')}</span>
    <button type="button" data-copy>Copy</button></div><pre tabindex="0"><code>${source}</code></pre></div>`
}

function render(page, site, routes) {
  const headings = [], ids = new Set()
  const md = new Marked({ renderer: {
    html: ({ text }) => esc(text),
    heading({ text, depth, tokens }) {
      const content = this.parser.parseInline(tokens)
      const slug = text.trim().toLowerCase().replace(/[^\p{L}\p{N}_ -]/gu, '').replaceAll(' ', '-') || 'section'
      let id = slug
      for (let i = 1; ids.has(id); i++) id = `${slug}-${i}`
      ids.add(id)
      headings.push({ depth, id, label: plain(parseFragment(content)) })
      const anchor = depth === 1 ? '' :
        `<a class="permalink" href="#${id}" aria-label="Link to this section">#</a>`
      return `<h${depth} id="${id}">${content}${anchor}</h${depth}>\n`
    },
    link({ href, title, tokens }) {
      const url = esc(rewrite(href, page.file, site, routes))
      const hint = title ? ` title="${esc(title)}"` : ''
      return `<a href="${url}"${hint}>${this.parser.parseInline(tokens)}</a>`
    },
    code: ({ text, lang }) => codeBlock(text, lang),
    table(token) {
      return `<div class="table-scroll" tabindex="0">${Renderer.prototype.table.call(this, token)}</div>`
    },
  } })
  page.content = md.parse(readFileSync(`${root}/${page.file}`, 'utf8'))
  if (headings[0]?.depth !== 1 || headings.filter(h => h.depth === 1).length !== 1) {
    throw new Error(`${page.file}: expected one top-level heading`)
  }
  page.title = headings[0].label
  page.toc = headings.filter(h => h.depth === 2 || h.depth === 3)
  // Index rendered text so syntax markup and copy buttons never become search results.
  const sections = []
  let heading = 0
  for (const node of parseFragment(page.content).childNodes) {
    if (/^h[1-6]$/.test(node.tagName)) {
      const { depth, id, label } = headings[heading++]
      sections.push({
        title: page.title, section: depth === 1 ? '' : label, group: page.group,
        href: page.href + (depth === 1 ? '' : '#' + id), text: '',
      })
    } else if (sections.length) {
      const section = sections.at(-1)
      section.text = (section.text + ' ' + plain(node)).trim()
    }
  }
  page.summary = sections[0].text.slice(0, 170) || page.title
  site.index.push(...sections)
}

export function guides(site) {
  const routes = new Map()
  site.pages = []
  site.chapters = Object.entries(chapters).map(([group, entries]) => ({
    group,
    pages: Object.entries(entries).map(([slug, label]) => {
      const file = slug === 'overview' ? 'README.md' : `docs/${slug}.md`
      const href = `${site.base}docs/${slug}/`
      if (routes.has(file)) throw new Error('Duplicate guide ' + file)
      routes.set(file, href)
      const page = { group, slug, label, file, href }
      site.pages.push(page)
      return page
    }),
  }))
  for (const file of readdirSync(`${root}/docs`)) {
    if (file.endsWith('.md') && !routes.has('docs/' + file)) throw new Error('Unlisted guide ' + file)
  }
  site.index = []
  for (const page of site.pages) render(page, site, routes)
}
