// What is running at each auction, from the status poll the bar already
// makes. A store rather than App state: it changes every second during a
// run, and only the headers it belongs to should redraw, not a table of
// four thousand lots.

export function makeRuns() {
  let at = {}
  const peak = {}
  const listeners = new Set()
  const emit = () => { for (const fn of listeners) fn() }

  // Takes one /status answer. Returns the auctions whose run just ended, so
  // the page can fetch their new prices once. A single lot sent from its own
  // row isn't a run: the row looks after itself.
  function update(status) {
    const live = status?.auctions || {}
    const jobs = status?.jobs || []
    const next = {}
    const ended = []
    let changed = false
    for (const [id, c] of Object.entries(live)) {
      const mine = jobs.filter((j) => j.auctions?.includes(Number(id)))
      const own = mine.filter((j) => j.auctions.length === 1)
      const running = mine.length > 0 || c.queued > 1
      peak[id] = Boolean(peak[id] || running)
      next[id] = {
        ...c, running,
        stoppable: own.some((j) => !j.cancelled) || (running && c.queued > 0),
      }
    }
    for (const [id, was] of Object.entries(at)) {
      if (next[id]) continue
      // Kept, not dropped: the auction's own numbers are minutes old until
      // the page refetches them, and the count would jump backwards.
      next[id] = was.running || was.queued ? { ...was, running: false, stoppable: false, queued: 0 } : was
      if (peak[id]) { ended.push(Number(id)); delete peak[id] }
    }
    for (const id of new Set([...Object.keys(next), ...Object.keys(at)])) {
      if (JSON.stringify(next[id]) === JSON.stringify(at[id])) next[id] = at[id]
      else changed = true
    }
    if (changed) { at = next; emit() }
    return ended
  }

  // The auction list was refetched, so finished runs' numbers are in it.
  function forgetFinished() {
    const kept = Object.entries(at).filter(([, r]) => r.running || r.queued)
    if (kept.length === Object.keys(at).length) return
    at = Object.fromEntries(kept)
    emit()
  }

  return {
    update, forgetFinished,
    get: (id) => at[id],
    subscribe: (fn) => { listeners.add(fn); return () => listeners.delete(fn) },
  }
}

export const runs = makeRuns()

// "Priced 80 of 118, 12 gold mines". At rest the gold count is left off: the
// header already gives it on the right, next to what they cost.
export function progressText(auction, run) {
  const open = run?.open ?? auction?.lots_open ?? 0
  const priced = run?.priced ?? auction?.lots_priced ?? 0
  if (!open) return ''
  const text = `Priced ${priced.toLocaleString()} of ${open.toLocaleString()}`
  if (!run?.running) return text
  const gold = `${run.gold.toLocaleString()} gold ${run.gold === 1 ? 'mine' : 'mines'}`
  return `${text}, ${gold}${run.queued ? `, ${run.queued.toLocaleString()} left to inspect` : ''}`
}
