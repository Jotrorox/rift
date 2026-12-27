// The index is already in reading order. Break ties in that order.
export function search(index, input) {
  const query = input.trim().toLowerCase().replace(/\s+/g, ' ')
  if (!query) return index.filter(item => !item.section).slice(0, 5)
  const terms = [...new Set(query.split(' '))]
  const hits = []
  for (const item of index) {
    const title = item.title.toLowerCase(), section = item.section.toLowerCase()
    const body = item.text.toLowerCase()
    const heading = title + ' ' + section
    if (!terms.every(t => heading.includes(t) || body.includes(t))) continue
    let weight = 0
    if (section === query || (!section && title === query)) weight += 100
    if ((section || title).includes(query)) weight += 45
    const match = body.indexOf(query)
    if (match >= 0) {
      weight += 15
      if (body.includes(query, match + query.length)) weight += 4
    }
    for (const term of terms) {
      if (section.includes(term)) weight += 10
      if (title.includes(term)) weight += section ? 4 : 9
      if (body.includes(term)) weight += 2
    }
    const position = match >= 0 ? match : body.indexOf(terms.find(t => body.includes(t)) || '')
    const start = Math.max(position - 48, 0)
    const excerpt = (start ? '…' : '') + item.text.slice(start, start + 140) +
      (start + 140 < item.text.length ? '…' : '')
    hits.push({ ...item, weight, text: excerpt })
  }
  return hits.sort((a, b) => b.weight - a.weight).slice(0, 14)
}
