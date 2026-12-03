import { describe, it, expect } from 'vitest'
import { h } from 'vue'
import { mount } from '@vue/test-utils'
import { TooltipProvider } from '@/components/ui/tooltip'
import ReviewChip from '@/components/curation/ReviewChip.vue'
import { Chip } from '@/components/shared'
import type { Association } from '@/api/curation'

type ReviewChipRecord = Pick<
  Association,
  'approval_kind' | 'approval_model' | 'human_reviewed_at' | 'human_reviewer_name' | 'review_state'
>

const mountChip = (record: ReviewChipRecord) =>
  mount({ render: () => h(TooltipProvider, () => h(ReviewChip, { record })) })

describe('ReviewChip', () => {
  it('renders nothing for non-AI approvals', () => {
    expect(mountChip({ approval_kind: 'human' }).findComponent(Chip).exists()).toBe(false)
    expect(mountChip({ approval_kind: null }).findComponent(Chip).exists()).toBe(false)
  })

  it('shows Human-reviewed with model, reviewer name, and date when human_reviewed_at is set', () => {
    const w = mountChip({
      approval_kind: 'ai',
      approval_model: 'claude-opus-5-5',
      human_reviewed_at: '2026-12-03T10:00:00Z',
      human_reviewer_name: 'Emilie Cornec-Le Gall',
      review_state: null
    })
    const chip = w.getComponent(Chip)
    expect(chip.props('status')).toBe('approved')
    expect(chip.props('label')).toBe('Human-reviewed')
    expect(chip.props('tooltip')).toBe(
      'First approved by an AI reviewer (claude-opus-5-5); reviewed by Emilie Cornec-Le Gall in KGDB on 2026-12-03.'
    )
    expect(w.text()).toContain('Human-reviewed')
  })

  it('omits reviewer name from tooltip when display consent is withheld (name is null)', () => {
    const w = mountChip({
      approval_kind: 'ai',
      approval_model: 'claude-opus-5-5',
      human_reviewed_at: '2026-12-03T10:00:00Z',
      human_reviewer_name: null,
      review_state: null
    })
    const chip = w.getComponent(Chip)
    expect(chip.props('tooltip')).toBe(
      'First approved by an AI reviewer (claude-opus-5-5); reviewed in KGDB on 2026-12-03.'
    )
  })

  it('shows In expert review when review_state is in_review', () => {
    const w = mountChip({
      approval_kind: 'ai',
      approval_model: 'claude-opus-5-5',
      human_reviewed_at: null,
      review_state: 'in_review'
    })
    const chip = w.getComponent(Chip)
    expect(chip.props('status')).toBe('in_expert_review')
    expect(chip.props('tooltip')).toBe('Assigned to a domain expert for review in KGDB.')
    expect(w.text()).toContain('In expert review')
  })

  it('shows Changes requested when review_state is changes_requested', () => {
    const w = mountChip({
      approval_kind: 'ai',
      human_reviewed_at: null,
      review_state: 'changes_requested'
    })
    const chip = w.getComponent(Chip)
    expect(chip.props('status')).toBe('changes_requested')
    expect(chip.props('tooltip')).toBe(
      'A domain expert requested minor edits in Gene Curator before release.'
    )
    expect(w.text()).toContain('Changes requested')
  })

  it('shows Under expert discussion when review_state is under_discussion', () => {
    const w = mountChip({
      approval_kind: 'ai',
      human_reviewed_at: null,
      review_state: 'under_discussion'
    })
    const chip = w.getComponent(Chip)
    expect(chip.props('status')).toBe('under_expert_discussion')
    expect(chip.props('tooltip')).toBe(
      'Under expert discussion; record remains visible until a new version is released.'
    )
    expect(w.text()).toContain('Under expert discussion')
  })

  it('falls back to AI-reviewed · pending human review when unreviewed and no review_state', () => {
    const w = mountChip({
      approval_kind: 'ai',
      approval_model: 'claude-opus-5-5',
      human_reviewed_at: null,
      review_state: null
    })
    const chip = w.getComponent(Chip)
    expect(chip.props('status')).toBe('warning')
    expect(chip.props('label')).toBe('AI-reviewed · pending human review')
    expect(chip.props('tooltip')).toBe(
      'Approved in Gene Curator by an AI reviewer (claude-opus-5-5); a KGDB curator has not reviewed it yet.'
    )
    expect(w.text()).toContain('AI-reviewed · pending human review')
  })
})
