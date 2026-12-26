import { describe, expect, it } from 'vitest'
import { formatTimeRemaining } from '@/lib/estimate'

function words(low_seconds: number, high_seconds: number): string {
  return formatTimeRemaining({ low_seconds, high_seconds })
}

describe('formatTimeRemaining', () => {
  it('does not count seconds', () => {
    expect(words(0, 0)).toBe('Less than a minute left')
    expect(words(12, 60)).toBe('Less than a minute left')
  })

  it('gives a range in minutes, rounded outwards', () => {
    expect(words(185, 290)).toBe('About 3 to 5 minutes left')
  })

  it('gives one number when both ends agree', () => {
    expect(words(180, 180)).toBe('About 3 minutes left')
  })

  it('gives only the upper end when the lower one is under a minute', () => {
    expect(words(20, 100)).toBe('Up to about 2 minutes left')
  })

  it('counts long waits in hours', () => {
    expect(words(3600, 7200)).toBe('About 1 to 2 hours left')
    expect(words(600, 9000)).toBe('Up to about 3 hours left')
    expect(words(5400, 7199)).toBe('About 90 to 120 minutes left')
  })
})
