// The pantry search. A literal substring missed "mandarins" for "mandarin" and anything filed under
// another name, so: words in any order, each one matching the start of a word (plurals folded, so
// "mandarins" and "mandarin" meet), part of a longer word (4+ letters), or with one typo (5+).
// Match against every name an item goes by, not just its row name.

const norm = (s) => String(s || '').toLowerCase().normalize('NFKD').replace(/[̀-ͯ]/g, '')
  .replace(/&/g, ' and ').replace(/[^a-z0-9]+/g, ' ').trim()

function stem(t) {
  if (t.length > 4 && t.endsWith('ies')) return `${t.slice(0, -3)}y`        // berries -> berry
  if (t.length > 4 && /(ches|shes|sses|xes|oes)$/.test(t)) return t.slice(0, -2) // tomatoes -> tomato
  if (t.length > 3 && t.endsWith('s') && !t.endsWith('ss')) return t.slice(0, -1) // mandarins -> mandarin
  return t
}

export const words = (s) => norm(s).split(' ').filter(Boolean).map(stem)

// at most one insertion, deletion or substitution apart
function oneEdit(a, b) {
  if (a === b) return true
  if (Math.abs(a.length - b.length) > 1) return false
  let i = 0, j = 0, edits = 0
  while (i < a.length && j < b.length) {
    if (a[i] === b[j]) { i++; j++; continue }
    if (++edits > 1) return false
    if (a.length > b.length) i++
    else if (a.length < b.length) j++
    else { i++; j++ }
  }
  return edits + (a.length - i) + (b.length - j) <= 1
}

const hit = (q, w) => w.startsWith(q) || (q.length >= 4 && w.includes(q)) || (q.length >= 5 && oneEdit(q, w))

// matcher('soft mandarin')(text) -> every query word is found among the text's words
export function matcher(query) {
  const qs = words(query)
  if (!qs.length) return null
  const cache = new Map()
  return (text) => {
    let ws = cache.get(text)
    if (!ws) { ws = words(text); cache.set(text, ws) }
    return qs.every((q) => ws.some((w) => hit(q, w)))
  }
}
