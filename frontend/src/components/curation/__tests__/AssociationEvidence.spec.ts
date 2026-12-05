import { h } from 'vue'
import { describe, expect, it } from 'vitest'
import { mount } from '@vue/test-utils'
import { TooltipProvider } from '@/components/ui/tooltip'
import AssociationEvidence from '../AssociationEvidence.vue'

function mountEvidence(props: {
  record: {
    id?: number
    evidence_data?: Record<string, unknown> | null
    external_url?: string | null
    citations: string[]
  }
  defaultOpen?: boolean
  commentable?: boolean
}) {
  return mount(
    { render: () => h(TooltipProvider, () => h(AssociationEvidence, props)) },
    { attachTo: document.body }
  )
}

describe('AssociationEvidence', () => {
  it('renders collapsible scored evidence rows, PubMed OntologyTerm links, and score trace', async () => {
    const wrapper = mountEvidence({
      record: {
        external_url: 'https://gene-curator.org/scopes/abc/curations/def',
        citations: ['PMID:31000001'],
        evidence_data: {
          genetic: {
            probands: [
              {
                proband_label: 'P1',
                variant: 'c.101G>A',
                zygosity: 'homozygous',
                pmid: '31000001',
                direction: 'supports',
                evidence_quote: 'Biallelic variant in affected sibling pair.'
              }
            ]
          },
          experimental: {
            models: [{ organism: 'mouse', mechanism_fit: 'yes', pmid: '31000020' }]
          },
          replicated_over_time: true,
          context_notes: 'Consistent kidney phenotype across cohorts.',
          score_trace: {
            total_score: 16,
            trace: {
              sections: [
                {
                  name: 'genetic',
                  categories: [{ name: 'case', types: [{ name: 'probands', count: 1, points: 2 }] }]
                }
              ]
            }
          }
        }
      },
      defaultOpen: false
    })

    const evidencePanel = wrapper.get('[data-testid="gda-evidence-panel"]')
    expect(evidencePanel.attributes('id')).toBe('evidence-rows')
    expect(evidencePanel.classes()).toContain('scroll-mt-24')

    const toggle = wrapper.get('button[aria-expanded]')
    expect(toggle.attributes('aria-expanded')).toBe('false')
    expect(toggle.text()).toContain('Show 2 scored evidence rows')

    await toggle.trigger('click')
    expect(toggle.attributes('aria-expanded')).toBe('true')
    expect(wrapper.text()).toContain('Genetic evidence — Probands')
    expect(wrapper.text()).toContain('c.101G>A')
    expect(wrapper.text()).toContain('PMID:31000001')
    expect(wrapper.text()).toContain('Experimental evidence — Models')
    expect(wrapper.text()).toContain('Point breakdown')
    expect(wrapper.text()).toContain('Replicated over time')
    expect(wrapper.text()).toContain('Consistent kidney phenotype across cohorts.')
    expect(wrapper.get('a[href="https://gene-curator.org/scopes/abc/curations/def"]')).toBeTruthy()
    wrapper.unmount()
  })

  it('shows a direct Gene Curator fallback link when evidence_data has not been imported yet', () => {
    const wrapper = mountEvidence({
      record: {
        external_url: 'https://gene-curator.org/scopes/abc/curations/legacy',
        citations: ['PMID:1'],
        evidence_data: null
      }
    })
    const fallback = wrapper.get('[data-testid="gda-evidence-fallback"]')
    expect(fallback.attributes('id')).toBe('evidence-rows')
    expect(fallback.classes()).toContain('scroll-mt-24')
    expect(
      wrapper.get('a[href="https://gene-curator.org/scopes/abc/curations/legacy"]').text()
    ).toContain('Inspect evidence rows in Gene Curator')
    wrapper.unmount()
  })

  it('renders precuration lumping/splitting decision, rationale, replaced MONDO terms, and comment anchor', async () => {
    const wrapper = mountEvidence({
      record: {
        external_url: 'https://gene-curator.org/scopes/abc/curations/def',
        citations: ['PMID:31000001'],
        evidence_data: {
          lumping_splitting: {
            applicable: true,
            decision: 'lump',
            rationale: 'Meckel and Joubert phenotypes form a single TMEM67 ciliopathy spectrum.',
            replaced_mondo_ids: ['MONDO:0009562', 'MONDO:0011518'],
            precuration_url: 'https://gene-curator.org/scopes/abc/precurations/p1'
          }
        }
      },
      defaultOpen: true,
      commentable: true
    })

    const panel = wrapper.get('[data-testid="gda-lumping-splitting"]')
    expect(panel.attributes('id')).toBe('lumping-splitting')
    expect(panel.classes()).toContain('scroll-mt-24')
    expect(panel.text()).toContain('Lumping & splitting (precuration)')
    expect(panel.text()).toContain('Lump')
    expect(panel.text()).toContain(
      'Meckel and Joubert phenotypes form a single TMEM67 ciliopathy spectrum.'
    )
    expect(panel.text()).toContain('MONDO:0009562')
    expect(panel.text()).toContain('MONDO:0011518')
    expect(panel.get('a[href="https://gene-curator.org/scopes/abc/precurations/p1"]')).toBeTruthy()

    await panel.get('button[aria-label="Comment on Lumping & splitting"]').trigger('click')
    expect(wrapper.getComponent(AssociationEvidence).emitted('anchor-comment')).toEqual([
      ['lumping_splitting']
    ])
    wrapper.unmount()
  })

  it('scopes evidence-rows and lumping-splitting IDs by record.id and right-aligns numeric columns with Points last', () => {
    const wrapper = mountEvidence({
      record: {
        id: 42,
        external_url: 'https://gene-curator.org/scopes/abc/curations/42',
        citations: ['PMID:31000001'],
        evidence_data: {
          lumping_splitting: { applicable: false },
          genetic: {
            segregation: [
              {
                family_label: 'Fam 1',
                lod_score: 3.6,
                pmid: '31000001',
                evidence_quote: 'Co-segregates in 12 meioses.',
                points: 3
              }
            ]
          }
        }
      },
      defaultOpen: true,
      commentable: true
    })

    expect(wrapper.get('[data-testid="gda-evidence-panel"]').attributes('id')).toBe(
      'evidence-rows-42'
    )
    expect(wrapper.get('[data-testid="gda-lumping-splitting"]').attributes('id')).toBe(
      'lumping-splitting-42'
    )

    const headers = wrapper.findAll('thead th')
    // Trailing column is the sr-only Comment column; Points must sit immediately before it
    const headerTexts = headers.map(h => h.text().trim())
    expect(headerTexts).toEqual([
      'Family',
      'LOD score',
      'PMID',
      'Evidence quote',
      'Points',
      'Comment'
    ])

    const lodHeader = headers[1]!
    const pointsHeader = headers[4]!
    expect(lodHeader.classes()).toEqual(expect.arrayContaining(['text-right', 'tabular-nums']))
    expect(pointsHeader.classes()).toEqual(expect.arrayContaining(['text-right', 'tabular-nums']))

    const cells = wrapper.findAll('tbody tr')[0]!.findAll('td')
    expect(cells[1]!.classes()).toEqual(
      expect.arrayContaining(['text-right', 'tabular-nums', 'whitespace-nowrap'])
    )
    expect(cells[4]!.classes()).toEqual(
      expect.arrayContaining(['text-right', 'tabular-nums', 'whitespace-nowrap'])
    )
    wrapper.unmount()
  })

  it('parses Gene Curator score_trace keys, humanizes review_flags warnings, and collapses long proband lists', async () => {
    const probands = Array.from({ length: 8 }, (_, idx) => ({
      proband_label: `Case ${idx + 1}`,
      variant: `NM_024426.6:c.${1000 + idx}C>T`,
      zygosity: 'heterozygous',
      variant_class: 'missense',
      af_checked: true,
      allele_frequency: 0,
      direction: 'supports',
      pmid: `3100000${idx}`,
      evidence_quote: `Quote for case ${idx + 1}.`,
      points: 1.5,
      alleles: [{ variant: 'dup' }]
    }))

    const wrapper = mountEvidence({
      record: {
        id: 663,
        external_url: 'https://gene-curator.org/scopes/abc/curations/663',
        citations: ['PMID:31000000'],
        evidence_data: {
          genetic: { probands },
          score_trace: {
            warnings: ['review_flags.hotspot: 8.8 of 15.8 proband points come from 2 variants'],
            trace: {
              sections: [
                {
                  key: 'genetic',
                  score: 12,
                  cap: 12,
                  categories: [
                    {
                      key: 'probands',
                      raw: 21,
                      score: 12,
                      cap: 12,
                      types: [{ path: 'probands', items: 13, score: 21 }]
                    }
                  ]
                }
              ]
            }
          }
        }
      },
      defaultOpen: true,
      commentable: true
    })

    // Point breakdown shows real Section, row count, and capped/raw points
    expect(wrapper.text()).toContain('Genetic')
    expect(wrapper.text()).toContain('13')
    expect(wrapper.text()).toContain('12')
    expect(wrapper.text()).toContain('raw 21, cap 12')

    // Warning strips internal review_flags. prefix
    expect(wrapper.text()).toContain('Hotspot: 8.8 of 15.8 proband points come from 2 variants')
    expect(wrapper.text()).not.toContain('review_flags.hotspot')

    // Probands render in compact 4-column layout, collapsed to 5 rows initially
    const table = wrapper.get('[data-testid="gda-probands-table"]')
    expect(table.findAll('tbody tr')).toHaveLength(5)
    const toggleBtn = wrapper.get('[data-testid="gda-toggle-rows"]')
    expect(toggleBtn.text()).toContain('Show all 8 rows')

    await toggleBtn.trigger('click')
    expect(table.findAll('tbody tr')).toHaveLength(8)
    expect(toggleBtn.text()).toContain('Show fewer')
    wrapper.unmount()
  })
})
