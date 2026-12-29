// The photo check on gold mines (backend services/photo_check): do the sold
// listings' photos show this item? Shown, never graded on. It misses about
// half the good matches, so "none" says look, not wrong.
export function photoLabel(e) {
  if (e?.roi_status !== 'GOLD MINE') return null
  if (e.photo_check === 'none') return 'No sold photo match'
  if (e.photo_check === 'match') return 'Sold photo match'
  return null
}

export function photoTitle(e) {
  if (!photoLabel(e)) return undefined
  const found = `AI compared the photos: ${e.photo_check_note || 'no details saved'}.`
  return e.photo_check === 'none'
    ? `${found} The price may rest on different items. It can miss a good match, so look at the comps before you bid.`
    : `${found} Compare that with the resale value before you bid.`
}

const WORDS = { twin: 'same item', close: 'close match', similar: 'similar, not a match', different: 'different item' }

// What the check said about one comp, found by its photo link.
export function photoVerdict(labels, image) {
  const hit = image && (labels || []).find((l) => l.image === image)
  if (!hit || !WORDS[hit.label]) return null
  return `photo: ${WORDS[hit.label]}${hit.why ? ` (${hit.why})` : ''}`
}
