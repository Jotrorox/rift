// Apply the saved color before the stylesheet is loaded.
try {
  const mode = localStorage.getItem('rift-theme') || (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light')
  if (mode === 'light' || mode === 'dark') document.documentElement.dataset.theme = mode
} catch { /* Storage is optional. */ }
