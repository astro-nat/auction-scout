import { describe, expect, it } from 'vitest'
import { bidText, maxText, nextBid, standingText } from './bids'

const money = (v) => `$${Number(v).toFixed(2)}`

describe('bids on screen', () => {
  it('shows the next bid, not $0, on a lot nobody has bid on', () => {
    const lot = { current_bid: '0.0', next_bid: '5.0' }
    expect(nextBid(lot)).toBe(5)
    expect(bidText(lot, money)).toBe('Next bid $5.00')
    expect(standingText(lot, money)).toBe('no bids yet')
  })

  it('says where the bidding stands once there is a bid', () => {
    const lot = { current_bid: '16', next_bid: '17' }
    expect(bidText(lot, money)).toBe('Next bid $17.00')
    expect(standingText(lot, money)).toBe('now $16.00')
  })

  it('falls back to the current bid, and never prints a made-up $0', () => {
    expect(nextBid({ current_bid: 12, next_bid: 0 })).toBe(12)
    expect(nextBid({ current_bid: null, next_bid: null })).toBeNull()
    expect(bidText({ current_bid: 0, next_bid: null }, money)).toBe('No bid listed')
  })

  it('shows what a closed lot went for', () => {
    expect(bidText({ current_bid: 40, next_bid: 42, item_closed: true }, money)).toBe('Last bid $40.00')
    expect(bidText({ current_bid: 0, next_bid: 5, item_closed: true }, money)).toBe('No bids')
  })

  it("reads a $0 ceiling as don't bid", () => {
    expect(maxText(0, money, 'max ')).toBe("don't bid")
    expect(maxText('25.12', money, 'max ')).toBe('max $25.12')
    expect(maxText(null, money)).toBe('—')
  })
})
