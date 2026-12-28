import { describe, expect, it } from 'vitest'
import { aiCost, dollars, shouldAsk, startedText } from './spend'

describe('shouldAsk', () => {
  it('lets a run of $1 or less start', () => {
    expect(shouldAsk({ cost: aiCost(200) })).toBe(false)
    expect(shouldAsk({ cost: aiCost(202) })).toBe(true)
  })
  it('asks before a very large comps run, which has no AI cost', () => {
    expect(shouldAsk({ lookups: 500 })).toBe(false)
    expect(shouldAsk({ lookups: 8262 })).toBe(true)
  })
})

describe('startedText', () => {
  it('says what one AI run costs', () => {
    expect(startedText({ inspecting: 40 })).toBe('Inspecting 40 lots. About $0.20.')
  })
  it('gives the most a combined run could cost', () => {
    expect(startedText({ pricing: 80, inspecting: 12, thenInspect: true }))
      .toBe('Pricing 80 lots, then inspecting the ones worth it. Inspecting 12 lots now. Up to $0.46.')
  })
  it('names no price for comps alone, and says what was left out', () => {
    expect(startedText({ pricing: 1, skipped: 2 })).toBe(
      "Pricing 1 lot with sold comps, no AI cost. Skipped 2 lots that can't be a gold mine (too big for your mailer or over 10 lb).")
  })
  it('never shows a tiny cost as free', () => expect(dollars(0.005)).toBe('under $0.01'))
})
