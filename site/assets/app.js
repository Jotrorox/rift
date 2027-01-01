import { search } from './search.js'

const root = document.documentElement
const theme = document.querySelector('[data-theme-button]')
theme?.addEventListener('click', () => {
  const dark = root.dataset.theme === 'dark' ||
    (!root.dataset.theme && matchMedia('(prefers-color-scheme: dark)').matches)
  root.dataset.theme = dark ? 'light' : 'dark'
  try { localStorage.setItem('rift-theme', root.dataset.theme) } catch { /* optional */ }
})

const dialog = document.querySelector('#search')
const input = dialog.querySelector('input')
const results = dialog.querySelector('#matches')
const status = dialog.querySelector('[role=status]')
let data, active = 0

function select(index) {
  if (!results.childElementCount) return
  const old = results.children[active]
  if (old) old.setAttribute('aria-selected', 'false')
  active = (index + results.childElementCount) % results.childElementCount
  const row = results.children[active]
  input.setAttribute('aria-activedescendant', row.id)
  row.setAttribute('aria-selected', 'true')
  row.scrollIntoView({ block: 'nearest' })
}

function render() {
  if (!data) return
  results.replaceChildren()
  input.removeAttribute('aria-activedescendant')
  const hits = search(data, input.value)
  status.textContent = !input.value.trim() ? 'Get started' :
    hits.length ? 'Matching sections' : 'No results. Try a shorter phrase or the name of a setting.'
  for (const [i, hit] of hits.entries()) {
    const row = document.createElement('a')
    row.id = 'match-' + i
    row.href = hit.href
    row.setAttribute('role', 'option')
    row.tabIndex = -1
    const name = document.createElement('strong')
    name.textContent = hit.section ? hit.title + ' › ' + hit.section : hit.title
    const detail = document.createElement('span')
    detail.textContent = hit.text || hit.group
    row.append(name, detail)
    row.addEventListener('click', () => dialog.close())
    results.append(row)
  }
  select(0)
}

async function openSearch() {
  dialog.showModal()
  input.focus()
  input.select()
  if (!data) {
    status.textContent = 'Loading guides…'
    try {
      const response = await fetch(root.dataset.base + 'assets/search.json')
      if (!response.ok) throw new Error('Search index unavailable')
      data = await response.json()
    } catch {
      status.textContent = 'Could not load search. Close and reopen to try again, or use Guides.'
      return
    }
  }
  render()
}

document.querySelector('[data-search]').addEventListener('click', openSearch)
document.addEventListener('keydown', event => {
  if (dialog.open || event.altKey || event.target.matches('input, textarea, [contenteditable]')) return
  if (event.key === '/' || ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k')) {
    event.preventDefault()
    openSearch()
  }
})
dialog.addEventListener('click', event => {
  if (event.target === dialog) dialog.close()
})
input.addEventListener('input', render)
input.addEventListener('keydown', event => {
  if (event.isComposing) return
  if (event.key === 'Escape') {
    event.preventDefault()
    dialog.close()
    return
  }
  if (event.key === 'Enter' || event.key === 'ArrowDown' || event.key === 'ArrowUp') {
    event.preventDefault()
    if (event.key === 'Enter') results.children[active]?.click()
    else select(active + (event.key === 'ArrowDown' ? 1 : -1))
  }
})

document.querySelectorAll('[data-copy]').forEach(button => {
  const code = button.closest('.code-block').querySelector('code')
  button.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(code.textContent)
      button.textContent = 'Copied'
    } catch {
      const range = document.createRange()
      range.selectNodeContents(code)
      const selection = window.getSelection()
      selection.removeAllRanges()
      selection.addRange(range)
      button.textContent = 'Selected'
    }
    setTimeout(() => { button.textContent = 'Copy' }, 1800)
  })
})

const toc = [...document.querySelectorAll('.toc a')]
if (toc.length) {
  let current
  const targets = toc.map(a => document.getElementById(decodeURIComponent(a.hash.slice(1))))
  const update = () => {
    const i = targets.findLastIndex(h => h.getBoundingClientRect().top <= 114)
    if (current === toc[i]) return
    current?.removeAttribute('aria-current')
    current = toc[i]
    if (current) {
      current.setAttribute('aria-current', 'location')
      const panel = current.closest('nav')
      if (current.offsetTop < panel.scrollTop ||
          current.offsetTop + current.offsetHeight > panel.scrollTop + panel.clientHeight) {
        panel.scrollTop = current.offsetTop - panel.clientHeight / 3
      }
    }
  }
  update()
  addEventListener('scroll', update, { passive: true })
}
document.querySelectorAll('.mobile-toc a').forEach(link => {
  link.addEventListener('click', () => { link.closest('details').open = false })
})
