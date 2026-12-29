// What a lot's bid and ceiling say on screen.
//
// The app led with the CURRENT bid, which is $0 until somebody bids: 1,613
// of 5,157 lots on 2026-12-29, every one with a next bid on file. The next
// bid is what it would cost to bid now, so that is the number shown.

const isClosed = (lot) => Boolean(lot?.item_closed ?? lot?.auction_closed)

// What bidding now would cost, or null when there is no figure to show.
export function nextBid(lot) {
  return Math.max(Number(lot?.next_bid) || 0, Number(lot?.current_bid) || 0) || null
}

// The bid line. A closed lot has no next bid, only what it went for.
export function bidText(lot, money) {
  if (isClosed(lot)) {
    return Number(lot.current_bid) > 0 ? `Last bid ${money(lot.current_bid)}` : 'No bids'
  }
  const next = nextBid(lot)
  return next === null ? 'No bid listed' : `Next bid ${money(next)}`
}

// Where the bidding stands, as the quieter second line.
export function standingText(lot, money) {
  if (isClosed(lot)) return 'closed'
  return Number(lot?.current_bid) > 0 ? `now ${money(lot.current_bid)}` : 'no bids yet'
}

// A ceiling of $0 is the grader saying no bid works, not a price.
export function maxText(max, money, prefix = '') {
  if (max === null || max === undefined) return '—'
  return Number(max) > 0 ? `${prefix}${money(max)}` : "don't bid"
}
