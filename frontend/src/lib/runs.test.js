import { describe, expect, it, vi } from 'vitest'
import { makeRuns, progressText } from './runs'

const c = (over = {}) => ({ open: 118, priced: 80, gold: 12, queued: 0, ...over })
const job = (auctions, cancelled = false) => ({ id: 'j', auctions, cancelled })

describe('runs', () => {
  it('follows a run from pricing to inspecting to done, ending once', () => {
    const r = makeRuns()
    expect(r.update({ jobs: [job([7])], auctions: { 7: c() } })).toEqual([])
    expect(r.get(7)).toMatchObject({ running: true, stoppable: true })
    expect(r.update({ jobs: [], auctions: { 7: c({ queued: 1 }) } })).toEqual([])
    expect(r.update({ jobs: [], auctions: {} })).toEqual([7])
    expect(r.update({ jobs: [], auctions: {} })).toEqual([])
    // Last known numbers stay until the page has fresh ones.
    expect(r.get(7)).toMatchObject({ running: false, priced: 80 })
    r.forgetFinished()
    expect(r.get(7)).toBeUndefined()
  })
  it('does not call one lot sent from its row a run', () => {
    const r = makeRuns()
    r.update({ jobs: [], auctions: { 7: c({ queued: 1 }) } })
    expect(r.get(7).running).toBe(false)
    expect(r.update({ jobs: [], auctions: {} })).toEqual([])
  })
  it('offers no Stop on a job shared with other auctions, or one stopping', () => {
    const r = makeRuns()
    r.update({ jobs: [job([7, 8])], auctions: { 7: c() } })
    expect(r.get(7)).toMatchObject({ running: true, stoppable: false })
    r.update({ jobs: [job([7], true)], auctions: { 7: c() } })
    expect(r.get(7).stoppable).toBe(false)
  })
  it('redraws only when something moved', () => {
    const r = makeRuns()
    const fn = vi.fn()
    r.subscribe(fn)
    const s = () => ({ jobs: [job([7])], auctions: { 7: c() } })
    r.update(s()); r.update(s())
    expect(fn).toHaveBeenCalledTimes(1)
  })
  it('survives a backend that does not send auctions yet', () => {
    expect(makeRuns().update({ jobs: [] })).toEqual([])
  })
})

describe('progressText', () => {
  it('uses the auction row at rest and the live count during a run', () => {
    const a = { lots_open: 118, lots_priced: 10 }
    expect(progressText(a)).toBe('Priced 10 of 118')
    expect(progressText(a, c({ running: true }))).toBe('Priced 80 of 118, 12 gold mines')
    expect(progressText(a, c({ running: true, gold: 1, queued: 9 })))
      .toBe('Priced 80 of 118, 1 gold mine, 9 left to inspect')
  })
  it('says nothing with nothing open', () => expect(progressText({ lots_open: 0 })).toBe(''))
})
