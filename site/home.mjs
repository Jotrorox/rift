// Lucide v0.468.0, ISC license in assets/lucide-license.txt.
const icons = {
  github: '<path d="M15 22v-4a4.8 4.8 0 0 0-1-3.5c3 0 6-2 6-5.5.08-1.25-.27-2.48-1-3.5.28-1.15.28-2.35 0-3.5 0 0-1 0-3 1.5-2.64-.5-5.36-.5-8 0C6 2 5 2 5 2c-.3 1.15-.3 2.35 0 3.5A5.403 5.403 0 0 0 4 9c0 3.5 3 5.5 6 5.5-.39.49-.68 1.05-.85 1.65-.17.6-.22 1.23-.15 1.85v4"/><path d="M9 18c-4.51 2-5-2-7-2"/>',
  menu: '<line x1="4" x2="20" y1="12" y2="12"/><line x1="4" x2="20" y1="6" y2="6"/><line x1="4" x2="20" y1="18" y2="18"/>',
  close: '<path d="M18 6 6 18"/><path d="m6 6 12 12"/>',
  download: '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" x2="12" y1="15" y2="3"/>',
  book: '<path d="M12 7v14"/><path d="M3 18a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h5a4 4 0 0 1 4 4 4 4 0 0 1 4-4h5a1 1 0 0 1 1 1v13a1 1 0 0 1-1 1h-6a3 3 0 0 0-3 3 3 3 0 0 0-3-3z"/>',
  mute: '<path d="M11 4.702a.705.705 0 0 0-1.203-.498L6.413 7.587A1.4 1.4 0 0 1 5.416 8H3a1 1 0 0 0-1 1v6a1 1 0 0 0 1 1h2.416a1.4 1.4 0 0 1 .997.413l3.383 3.384A.705.705 0 0 0 11 19.298z"/><line x1="22" x2="16" y1="9" y2="15"/><line x1="16" x2="22" y1="9" y2="15"/>',
  sound: '<path d="M11 4.702a.705.705 0 0 0-1.203-.498L6.413 7.587A1.4 1.4 0 0 1 5.416 8H3a1 1 0 0 0-1 1v6a1 1 0 0 0 1 1h2.416a1.4 1.4 0 0 1 .997.413l3.383 3.384A.705.705 0 0 0 11 19.298z"/><path d="M16 9a5 5 0 0 1 0 6"/><path d="M19.364 18.364a9 9 0 0 0 0-12.728"/>',
  plus: '<path d="M5 12h14"/><path d="M12 5v14"/>',
  copy: '<rect width="14" height="14" x="8" y="8" rx="2" ry="2"/><path d="M4 16c-1.1 0-2-.9-2-2V4c0-1.1.9-2 2-2h10c1.1 0 2 .9 2 2"/>',
  check: '<path d="M20 6 9 17l-5-5"/>',
}
const icon = name => `<svg aria-hidden="true" class="icon ${name}" viewBox="0 0 24 24"
  stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" fill="none">${icons[name]}</svg>`

const features = [
  ['Hostname routing', 'Point a few addresses at the same port. Rift checks for an exact match, then a wildcard, then your default server.',
    'Set up routes', 'lua/#routing'],
  ['Player transfers', 'Players can use /server to join another world or /hub to come back. If a backend crashes, Rift can send them to a fallback.',
    'Manage transfers', 'network-protocol/#proxy-commands'],
  ['Server management', 'Let Rift start a server when the first player joins and stop it once everyone leaves. Use templates to give new instances the same settings.',
    'Configure managed servers', 'managed-servers/'],
  ['Web dashboard', 'Watch a server log, send a console command or roll back a configuration change from the same browser window.',
    'Explore the dashboard', 'http/'],
]
const commands = [
  ['Create rift.lua and edit your addresses', ' init'],
  ['Check the configuration', ' check'],
  ['Start the proxy', ''],
]

export function landing({ base, github, ref }) {
  const docs = base + 'docs/'
  const brand = `<a class="brand" href="#top" aria-label="Rift home"><img class="mark" src="${base}assets/rift.svg" alt="">Rift</a>`
  const download = `<a class="button primary" href="${github}/releases/latest">${icon('download')}Download Rift</a>`
  return `<main>
  <section class="hero">
    <div class="landscape">
      <img fetchpriority="high" src="${base}assets/starwell.webp" alt="">
      <canvas aria-hidden="true" id="sparks"></canvas>
    </div>
    <header class="frame bar">
      ${brand}
      <nav id="navigation" aria-label="Main">
        <a href="#features">Features</a>
        <a href="#start">Quick start</a>
        <a href="${docs}">Documentation</a>
      </nav>
      <div class="bar-actions">
        <a class="git" href="${github}" aria-label="GitHub">${icon('github')}<span>GitHub</span></a>
        <button class="mobile-nav" aria-label="Menu" aria-controls="navigation" aria-expanded="false">
          ${icon('menu')}${icon('close')}
        </button>
      </div>
    </header>
    <div class="frame main-intro" id="main">
      <div class="intro">
        <h1>One port.<br>Many worlds.</h1>
        <p>Rift is a lightweight Minecraft Java proxy built in Gyr. Connect your servers and let players switch worlds without reconnecting.</p>
        <div class="actions">
          ${download}
          <a class="button secondary" href="${docs}">${icon('book')}Read the docs</a>
        </div>
      </div>
    </div>
    <div class="frame sound-row">
      <button class="ambience" aria-pressed="false">${icon('mute')}${icon('sound')}<span>Sound off</span></button>
    </div>
  </section>
  <section class="chapter" id="features">
    <div class="frame split">
      <div>
        <h2>From login<br>to lobby.</h2>
        <p>Choose where players arrive, what happens when they switch worlds, and which servers stay online.</p>
      </div>
      <div class="questions">
        ${features.map(([title, text, label, target], index) => `<details name="topics"${index === 0 ? ' open' : ''}>
          <summary>${title}${icon('plus')}</summary>
          <p>${text}</p>
          <a class="text-link" href="${docs}${target}">${label}</a>
        </details>`).join('\n        ')}
      </div>
    </div>
  </section>
  <section class="setup" id="start">
    <div class="frame split">
      <div>
        <h2>Start locally.</h2>
        <p>Download and extract Rift. Start a private, offline-mode Java server on <code>127.0.0.1:25566</code>.
          See the <a href="${docs}install/">installation guide</a> for settings.</p>
        <p>After starting Rift, connect Minecraft to <code>127.0.0.1:25565</code>. Keep backend ports private.
          <a href="${docs}authentication/">Enable authentication</a> before accepting public connections.</p>
        ${download}
      </div>
      <div class="terminal-panel">
        <div class="platform" role="group" aria-label="Operating system">
          <button aria-pressed="true" data-binary="./rift">macOS / Linux</button>
          <button aria-pressed="false" data-binary=".\\rift.exe">Windows</button>
        </div>
        ${commands.map(([label, args]) => `<div class="cmd">
          <span>${label}</span><code data-args="${args}">./rift${args}</code>
          <button class="clip" aria-label="Copy code">${icon('copy')}${icon('check')}</button>
        </div>`).join('\n        ')}
      </div>
    </div>
  </section>
</main>
<footer class="frame">
  ${brand}
  <div>
    <a href="${docs}">Documentation</a>
    <button data-search aria-haspopup="dialog">Search guides</button>
    <a href="${github}">GitHub</a>
    <a href="${github}/blob/${ref}/LICENSE">BSD 2-Clause</a>
  </div>
  <small>Rift is independent of Mojang and Microsoft.</small>
</footer>
<div id="status" role="status"></div>`
}
