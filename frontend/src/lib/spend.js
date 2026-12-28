// When a run is big enough to ask first. Of 92 answers to these dialogs in
// two months, 90 were "Continue", so a small run just starts, says what it
// costs, and offers Stop. Deleting things always asks; that is not here.

export const AI_PER_LOT = 0.005
export const ASK_ABOVE_DOLLARS = 1
// Sold-comps lookups cost no AI, but each uses a request from the plan, and
// a whole-inventory press once came to 8,262 of them.
export const ASK_ABOVE_LOOKUPS = 500

export const aiCost = (lots, each = AI_PER_LOT) => lots * each
export const dollars = (n) => (n > 0 && n < 0.01 ? 'under $0.01' : `$${n.toFixed(2)}`)

export function shouldAsk({ cost = 0, lookups = 0 } = {}) {
  // Rounded to the cent shown, so 200 lots at $1.00 is not over $1.
  return Math.round(cost * 100) / 100 > ASK_ABOVE_DOLLARS || lookups > ASK_ABOVE_LOOKUPS
}

const lots = (n) => `${n.toLocaleString()} ${n === 1 ? 'lot' : 'lots'}`

// "Pricing 80 lots, then inspecting the ones worth it. Inspecting 12 lots now. Up to $0.46."
export function startedText({ pricing = 0, inspecting = 0, thenInspect = false, skipped = 0 }) {
  const cost = aiCost(inspecting + (thenInspect ? pricing : 0))
  return [
    pricing ? `Pricing ${lots(pricing)}${thenInspect ? ', then inspecting the ones worth it' : ' with sold comps, no AI cost'}.` : '',
    inspecting ? `Inspecting ${lots(inspecting)}${pricing ? ' now' : ''}.` : '',
    cost ? `${thenInspect && pricing ? 'Up to' : 'About'} ${dollars(cost)}.` : '',
    skipped ? `Skipped ${lots(skipped)} that can't be a gold mine (too big for your mailer or over 10 lb).` : '',
  ].filter(Boolean).join(' ')
}
