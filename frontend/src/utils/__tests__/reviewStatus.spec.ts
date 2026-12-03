import { describe, expect, it } from 'vitest'
import { getStatusConfig } from '@/utils/status'
import { SCORE_ANCHORS } from '@/api/reviews'

describe('expert review status vocabulary', () => {
  it('maps the three Phase 0 review states to exact labels and tones', () => {
    expect(getStatusConfig('in_expert_review')).toMatchObject({
      tone: 'info',
      label: 'In expert review'
    })
    expect(getStatusConfig('changes_requested')).toMatchObject({
      tone: 'neutral',
      label: 'Changes requested'
    })
    expect(getStatusConfig('under_expert_discussion')).toMatchObject({
      tone: 'warning',
      label: 'Under expert discussion'
    })
  })

  it('provides anchor text for every score from 0 to 10', () => {
    expect(SCORE_ANCHORS).toHaveLength(11)
    expect(SCORE_ANCHORS[0]).toBe('Wrong entity, or no kidney association')
    expect(SCORE_ANCHORS[10]).toBe('Fully agree, nothing to change')
  })
})
