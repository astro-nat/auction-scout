import { describe, expect, it } from 'vitest'
import {
  CLOSING_RANGES, MONEY_RANGES, ROI_RANGES, hoursUntil, matchesFilter, optionOf, presetsFor, roiPercent, isGoldMine, isOverMaxBid,
  isOverBidLimit, closesWithin,
} from './filters'

describe('matchesFilter', () => {
  it('reads > as more than and < as less than', () => {
    expect(matchesFilter(76, '>50')).toBe(true)
    expect(matchesFilter(40, '>50')).toBe(false)
    expect(matchesFilter(4, '<5')).toBe(true)
    expect(matchesFilter(5, '<5')).toBe(false)
  })

  it('comparisons never match a missing value', () => {
    expect(matchesFilter(null, '>0')).toBe(false)
    expect(matchesFilter(undefined, '<100')).toBe(false)
  })

  it('an empty query matches everything', () => {
    expect(matchesFilter(null, '')).toBe(true)
    expect(matchesFilter('anything', undefined)).toBe(true)
  })

  it('a plain query is a case-insensitive substring', () => {
    expect(matchesFilter('Swarovski SCS Egg', 'scs')).toBe(true)
    expect(matchesFilter('Swarovski SCS Egg', 'lego')).toBe(false)
  })
})

describe('the ROI presets', () => {
  it('are all "at least", where the money presets are all "under"', () => {
    // The ask: the ROI filter offered "<" and only ">" makes sense for it.
    expect(ROI_RANGES.every((r) => r.startsWith('>'))).toBe(true)
    expect(MONEY_RANGES.every((r) => r.startsWith('<'))).toBe(true)
  })

  it('work in percent, the units the cell shows', () => {
    // est_roi is stored as a ratio. Filtering the ratio with the money
    // presets made "<5" mean "under 500%", which matched every lot.
    expect(roiPercent(0.76)).toBe(76)
    expect(roiPercent(-0.8901)).toBe(-89)
    expect(roiPercent(null)).toBeNull()
    expect(matchesFilter(roiPercent(0.76), '>50')).toBe(true)
    expect(matchesFilter(roiPercent(0.76), '>100')).toBe(false)
    expect(matchesFilter(roiPercent(1.5), '>100')).toBe(true)
  })
})

describe('closing-time presets', () => {
  const NOW = Date.parse('2026-09-23T12:00:00Z')
  const at = (hours) => new Date(NOW + hours * 3600000).toISOString()
  const inWindow = (hours, preset) => matchesFilter(hoursUntil(at(hours), NOW), preset)

  it('measure hours until close', () => {
    expect(hoursUntil(at(3), NOW)).toBeCloseTo(3)
    expect(hoursUntil(at(0.5), NOW)).toBeCloseTo(0.5)
  })

  it('treat a closed or unknown close time as nothing to count down to', () => {
    // Null matches no preset: "< 1 hr" means closing within the hour,
    // not closed an hour ago - you cannot bid on that.
    expect(hoursUntil(at(-1), NOW)).toBeNull()
    expect(hoursUntil(null, NOW)).toBeNull()
    expect(hoursUntil('not a date', NOW)).toBeNull()
    expect(matchesFilter(hoursUntil(at(-1), NOW), '<1')).toBe(false)
  })

  it('bucket the way the labels promise', () => {
    expect(inWindow(0.5, '<1')).toBe(true)
    expect(inWindow(0.5, '<24')).toBe(true)
    expect(inWindow(0.5, '>168')).toBe(false)
    expect(inWindow(30, '<24')).toBe(false)
    expect(inWindow(30, '<48')).toBe(true)
    expect(inWindow(6 * 24, '<168')).toBe(true)
    expect(inWindow(10 * 24, '<168')).toBe(false)
    expect(inWindow(10 * 24, '>168')).toBe(true)
  })

  it('carry a label distinct from the value they compare', () => {
    expect(CLOSING_RANGES.map((r) => optionOf(r).label)).toEqual(
      ['< 1 hr', '< 2 hrs', '< 24 hrs', '< 2 days', '< 7 days', '> 7 days'])
    expect(CLOSING_RANGES.map((r) => optionOf(r).value)).toEqual(
      ['<1', '<2', '<24', '<48', '<168', '>168'])
    // Money presets stay plain strings and normalise to themselves.
    expect(optionOf('<5')).toEqual({ value: '<5', label: '<5' })
  })
})

describe('presetsFor', () => {
  // One rule for the desktop header and the phone panel, so the phone can
  // generate its filters from the column list instead of hand-maintaining
  // a subset - which had no bid, cost, resale, max-bid, ROI or auction
  // filter at all.
  it('gives a range column its own presets, or money by default', () => {
    expect(presetsFor({ key: 'closes', filter: 'range', ranges: CLOSING_RANGES }).map((o) => o.label))
      .toEqual(['< 1 hr', '< 2 hrs', '< 24 hrs', '< 2 days', '< 7 days', '> 7 days'])
    expect(presetsFor({ key: 'bid', filter: 'range' }).map((o) => o.value)).toEqual(MONEY_RANGES)
  })

  it('gives a values column the distinct values seen', () => {
    const distinct = { ship: ['EASY', 'HARD', 'NEUTRAL'] }
    expect(presetsFor({ key: 'ship', filter: 'values' }, distinct))
      .toEqual([{ value: 'EASY', label: 'EASY' }, { value: 'HARD', label: 'HARD' },
                { value: 'NEUTRAL', label: 'NEUTRAL' }])
    expect(presetsFor({ key: 'ship', filter: 'values' }, {})).toEqual([])
  })

  it('gives a text column nothing - it gets a search box, not a dropdown', () => {
    expect(presetsFor({ key: 'title', filter: 'text' })).toEqual([])
    expect(presetsFor({ key: 'lot_number', filter: null })).toEqual([])
  })
})

describe('isGoldMine', () => {
  it('reads the stored grade', () => {
    expect(isGoldMine({ enrichment: { roi_status: 'GOLD MINE' } })).toBe(true)
    expect(isGoldMine({ enrichment: { roi_status: 'PASS' } })).toBe(false)
  })

  it('is false for a lot with no grade yet', () => {
    expect(isGoldMine({ enrichment: { roi_status: null } })).toBe(false)
    expect(isGoldMine({ enrichment: {} })).toBe(false)
    expect(isGoldMine({})).toBe(false)
  })

  it('never throws on a missing lot', () => {
    expect(isGoldMine(null)).toBe(false)
    expect(isGoldMine(undefined)).toBe(false)
  })

  it('counts a set without the server being asked', () => {
    const lots = [
      { enrichment: { roi_status: 'GOLD MINE' } },
      { enrichment: { roi_status: 'PASS' } },
      { enrichment: { roi_status: 'GOLD MINE' } },
    ]
    expect(lots.filter(isGoldMine)).toHaveLength(2)
  })
})

describe('isOverMaxBid', () => {
  const lot = (est_roi, price_source = 'sold (SoldComps)') =>
    ({ enrichment: { est_roi, price_source } })

  it('is the red ROI cell: the bid has passed what it could earn', () => {
    expect(isOverMaxBid(lot(-0.42))).toBe(true)
    expect(isOverMaxBid(lot(-0.01))).toBe(true)
  })

  it('leaves a lot that still earns, including break-even', () => {
    expect(isOverMaxBid(lot(0))).toBe(false)
    expect(isOverMaxBid(lot(1.4))).toBe(false)
  })

  it('never hides a lot priced by guess', () => {
    // The same reasoning as isConfirmedLowValue: act on observed prices only.
    expect(isOverMaxBid(lot(-0.5, 'ai estimate'))).toBe(false)
    expect(isOverMaxBid(lot(-0.5, 'house estimate'))).toBe(false)
    expect(isOverMaxBid(lot(-0.5, ''))).toBe(false)
  })

  it('accepts every trusted source', () => {
    for (const src of ['sold (SoldComps)', 'retail', 'audit-corrected (comps said $46.5)',
                       'itemized']) {
      expect(isOverMaxBid(lot(-0.5, src)), src).toBe(true)
    }
  })

  it('says nothing about a lot with no verdict yet', () => {
    expect(isOverMaxBid({ enrichment: { est_roi: null } })).toBe(false)
    expect(isOverMaxBid({ enrichment: {} })).toBe(false)
    expect(isOverMaxBid({})).toBe(false)
    expect(isOverMaxBid(null)).toBe(false)
  })
})

describe('isOverBidLimit', () => {
  it('hides a lot whose next bid is over the limit, not one at it', () => {
    expect(isOverBidLimit({ next_bid: 525, current_bid: 500 }, 500)).toBe(true)
    expect(isOverBidLimit({ next_bid: 500, current_bid: 475 }, 500)).toBe(false)
  })

  it('reads the bids as numbers, the way the API sends them', () => {
    expect(isOverBidLimit({ next_bid: '1360.0' }, 500)).toBe(true)
    expect(isOverBidLimit({ next_bid: '70.0' }, '500')).toBe(false)
  })

  it('keeps a lot with no bid on file, and does nothing without a limit', () => {
    expect(isOverBidLimit({ next_bid: null, current_bid: null }, 500)).toBe(false)
    expect(isOverBidLimit({ next_bid: 9999 }, 0)).toBe(false)
    expect(isOverBidLimit(null, 500)).toBe(false)
  })
})

describe('closesWithin', () => {
  const NOW = Date.parse('2026-12-29T18:00:00Z')
  const lot = (h) => ({ closes_at: new Date(NOW + h * 3600000).toISOString() })

  it('keeps lots closing inside the window, the edge included', () => {
    expect(closesWithin(lot(1.5), 2, NOW)).toBe(true)
    expect(closesWithin(lot(2), 2, NOW)).toBe(true)
    expect(closesWithin(lot(2.1), 2, NOW)).toBe(false)
    expect(closesWithin(lot(2.1), 24, NOW)).toBe(true)
  })

  it('leaves out a lot that already closed or has no closing time', () => {
    expect(closesWithin(lot(-0.1), 2, NOW)).toBe(false)
    expect(closesWithin({ closes_at: null }, 2, NOW)).toBe(false)
  })

  it('shows everything when set to any time', () => {
    expect(closesWithin(lot(900), 0, NOW)).toBe(true)
    expect(closesWithin({ closes_at: null }, 0, NOW)).toBe(true)
  })
})
