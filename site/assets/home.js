const $ = q => document.querySelector(q),
  all = q => [...document.querySelectorAll(q)]
const reduced = matchMedia('(prefers-reduced-motion: reduce)')
const menu = $('.mobile-nav'),
  nav = $('.bar nav')
function toggleMenu(open) {
  menu.setAttribute('aria-expanded', open)
  nav.classList.toggle('open', open)
  if (open) nav.querySelector('a').focus({ preventScroll: true })
}
menu.onclick = () => toggleMenu(!nav.classList.contains('open'))
document.addEventListener('click', e => {
  if (!menu.contains(e.target)) toggleMenu(false)
})
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && nav.classList.contains('open')) {
    toggleMenu(false)
    menu.focus()
  }
})
let messageTimer
function notify(msg) {
  clearTimeout(messageTimer)
  $('#status').textContent = msg
  messageTimer = setTimeout(() => ($('#status').textContent = ''), 2400)
}
for (const b of all('.clip'))
  b.onclick = async () => {
    const code = b.closest('.cmd').querySelector('code')
    let ok = false
    try {
      await navigator.clipboard.writeText(code.textContent)
      ok = true
    } catch {
      const range = document.createRange(),
        selection = window.getSelection()
      range.selectNodeContents(code)
      selection.removeAllRanges()
      selection.addRange(range)
      try {
        ok = document.execCommand('copy')
      } catch {}
      if (ok) selection.removeAllRanges()
    }
    if (ok) {
      b.classList.add('copied')
      setTimeout(() => b.classList.remove('copied'), 1800)
    }
    notify(ok ? 'Copied' : 'Select the code and copy it manually.')
  }
const platforms = all('.platform button')
for (const platform of platforms) {
  platform.onclick = () => {
    for (const button of platforms) button.setAttribute('aria-pressed', button === platform)
    for (const code of all('.cmd code')) code.textContent = platform.dataset.binary + code.dataset.args
  }
}

function stars() {
  const canvas = $('#sparks'),
    ctx = canvas.getContext('2d')
  if (!ctx) return
  let w,
    h,
    visible = true,
    f = 0,
    last = 0
  function size() {
    const scale = Math.min(2, devicePixelRatio)
    canvas.width = (w = canvas.clientWidth) * scale
    canvas.height = (h = canvas.clientHeight) * scale
    ctx.scale(scale, scale)
  }
  const points = Array.from({ length: 42 }, () => [
    Math.random(),
    Math.random(),
    0.14 + 0.24 * Math.random(),
    1 + Math.random() * 2,
  ])
  function paint(t) {
    f = requestAnimationFrame(paint)
    if (t - last < 32) return
    last = t
    ctx.clearRect(0, 0, w, h)
    ctx.fillStyle = '#ffeaff'
    ctx.shadowBlur = 9
    ctx.shadowColor = '#ad6dff'
    const vw = Math.max(w, h * 1.777),
      vh = Math.max(w / 1.777, h)
    const x0 = vw * 0.732 - (vw - w) * (innerWidth <= 640 ? 0.84 : 0.68)
    for (const [x0p, y0p, s, r] of points) {
      const u = (y0p + t * 0.000082 * s) % 1
      const x = x0 + (x0p - 0.5) * vw * 0.36 + Math.sin(t * 0.00075 + 17 * x0p) * 9
      const y = h * 0.5 + (0.39 - u * 0.77) * vh
      ctx.globalAlpha = Math.sin(Math.PI * u) * (0.58 + 0.33 * Math.sin(t * 0.002 + 15 * y0p))
      ctx.fillRect(x, y, r, r)
    }
  }
  const sync = () => {
    const running = visible && !reduced.matches && !document.hidden
    cancelAnimationFrame(f)
    if (running) f = requestAnimationFrame(paint)
    else ctx.clearRect(0, 0, w, h)
  }
  size()
  new ResizeObserver(size).observe(canvas)
  new IntersectionObserver(([e]) => {
    visible = e.isIntersecting
    sync()
  }).observe(canvas)
  reduced.addEventListener('change', sync)
  document.addEventListener('visibilitychange', sync)
}
function sound() {
  const button = $('.ambience')
  let ac,
    volume,
    playing = false,
    task,
    stopTimer
  function note(hz, start, length, gain) {
    const osc = ac.createOscillator(),
      v = ac.createGain()
    osc.type = 'sine'
    osc.frequency.value = hz
    v.gain.setValueAtTime(0.0001, start)
    v.gain.exponentialRampToValueAtTime(gain, start + length * 0.23)
    v.gain.exponentialRampToValueAtTime(0.0001, start + length)
    osc.connect(v).connect(volume)
    osc.start(start)
    osc.stop(start + length)
  }
  function phrase() {
    const t = ac.currentTime
    ;[146.83, 220, 293.66, 369.99, 554.36].forEach((f, n) =>
      note(f, t + n * 0.37, 11, 0.026 / (1 + n * 0.18)),
    )
    ;[659.25, 554.36, 880, 739.99, 440].forEach((f, n) => note(f, t + 1.5 + n * 1.42, 3, 0.011))
  }
  function mute() {
    playing = false
    volume.gain.setTargetAtTime(0, ac.currentTime, 0.065)
    stopTimer = setTimeout(() => {
      clearInterval(task)
      task = null
      ac.close()
      ac = null
    }, 410)
    button.setAttribute('aria-pressed', 'false')
    button.querySelector('span').textContent = 'Sound off'
  }
  button.onclick = async () => {
    if (playing) return mute()
    button.disabled = true
    try {
      if (!ac) {
        ac = new AudioContext()
        volume = ac.createGain()
        volume.connect(ac.destination)
        volume.gain.value = 0
      }
      clearTimeout(stopTimer)
      await ac.resume()
      volume.gain.setTargetAtTime(0.8, ac.currentTime, 0.1)
      if (!task) {
        phrase()
        task = setInterval(phrase, 9000)
      }
      playing = true
      button.setAttribute('aria-pressed', 'true')
      button.querySelector('span').textContent = 'Sound on'
    } catch {
      notify('Audio is unavailable in this browser.')
    } finally {
      button.disabled = false
    }
  }
  document.addEventListener('visibilitychange', () => {
    if (document.hidden && playing) mute()
  })
}
stars()
sound()
