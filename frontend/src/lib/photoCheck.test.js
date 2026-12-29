import { describe, expect, it } from 'vitest'

import { compRows } from './comps'
import { photoLabel, photoTitle, photoVerdict } from './photoCheck'

const gold = { roi_status: 'GOLD MINE', photo_check: 'none', photo_check_note: 'none of 8 sold photos match this item' }

describe('photo check label', () => {
  it('warns when no sold photo matched', () => {
    expect(photoLabel(gold)).toBe('No sold photo match')
    expect(photoTitle(gold)).toContain('none of 8 sold photos match this item.')
  })

  it('says when some did, and what they sold for', () => {
    const e = { ...gold, photo_check: 'match', photo_check_note: '2 of 8 sold photos match this item, sold at $40-55' }
    expect(photoLabel(e)).toBe('Sold photo match')
    expect(photoTitle(e)).toContain('$40-55')
  })

  it('says nothing for a lot that was not checked, or is no longer gold', () => {
    expect(photoLabel({ roi_status: 'GOLD MINE' })).toBeNull()
    expect(photoLabel({ ...gold, roi_status: 'PASS' })).toBeNull()
    expect(photoTitle({ roi_status: 'GOLD MINE' })).toBeUndefined()
    expect(photoLabel(undefined)).toBeNull()
  })
})

describe('per-comp verdict', () => {
  const labels = [{ image: 'a.jpg', label: 'close', why: 'same style, other stone' }, { image: 'b.jpg', label: 'different', why: '' }]

  it('is found by the photo, not the position', () => {
    expect(photoVerdict(labels, 'b.jpg')).toBe('photo: different item')
    expect(photoVerdict(labels, 'a.jpg')).toBe('photo: close match (same style, other stone)')
    expect(photoVerdict(labels, 'c.jpg')).toBeNull()
    expect(photoVerdict(labels, null)).toBeNull()
    expect(photoVerdict(null, 'a.jpg')).toBeNull()
  })

  it('rides on the comp row, which keeps its photo link', () => {
    expect(compRows([{ price: 5, title: 'x', image: 'a.jpg' }])[0].image).toBe('a.jpg')
    expect(compRows([{ price: 5, title: 'x' }])[0].image).toBeNull()
  })
})
