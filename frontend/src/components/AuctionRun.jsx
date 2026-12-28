import { useSyncExternalStore } from 'react'
import { progressText, runs } from '../lib/runs'

const useRun = (id) => useSyncExternalStore(runs.subscribe, () => runs.get(id))

// The one pricing button in an auction's header. While a run is going it
// becomes Stop, so the same lots can't be sent twice.
export function AuctionRunButton({ auctionId, toPrice, toInspect, disabled, onStart, onStop }) {
  const run = useRun(auctionId)
  if (run?.running) {
    return run.stoppable ? (
      <button type="button" className="group-import" data-track="Stop this auction's run"
              title="Stop pricing and inspecting this auction. What's finished is kept."
              onClick={onStop}>
        Stop
      </button>
    ) : null
  }
  const n = toPrice + toInspect
  if (!n) return null
  return (
    <button type="button" className="group-import group-act" data-track="Price and inspect this auction"
            disabled={disabled} onClick={onStart}
            title={(toPrice ? `Looks up sold comps for ${toPrice.toLocaleString()} unpriced, then AI checks the photo and listing of every lot with a price.`
              : `AI checks the photo and listing of ${toInspect.toLocaleString()} priced lots, then prices them again.`)
              + ' Asks first only if it could cost over $1.'}>
      {toPrice ? 'Price and inspect' : 'Inspect'} {n.toLocaleString()}
    </button>
  )
}

export function AuctionProgress({ auctionId, auction }) {
  const run = useRun(auctionId)
  const text = progressText(auction, run)
  if (!text) return null
  return (
    <span className={`group-progress${run?.running ? ' running' : ''}`}
          title="Lots still open here, and how many have a price. Lots too big for your mailer or over 10 lb are never priced, so it may not reach the total.">
      {text}
    </span>
  )
}
