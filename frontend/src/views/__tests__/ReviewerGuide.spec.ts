import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { h } from 'vue'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { createHead } from '@unhead/vue/client'
import { createRouter, createMemoryHistory } from 'vue-router'
import { SCORE_ANCHORS } from '@/api/reviews'
import { TooltipProvider } from '@/components/ui/tooltip'
import { resetVideos, useVideos } from '@/composables/useVideos'
import { useAuthStore } from '@/stores/auth'
import type { User, UserRole } from '@/types/auth'
import ReviewerGuide from '@/views/ReviewerGuide.vue'

vi.mock('@/composables/useVideos', async importOriginal => {
  const actual = await importOriginal<typeof import('@/composables/useVideos')>()
  return {
    ...actual,
    loadVideos: vi.fn().mockResolvedValue(undefined)
  }
})

let wrapper: VueWrapper | undefined

function makeUser(role: UserRole): User {
  return {
    id: 1,
    email: 'expert@example.org',
    username: 'expert',
    full_name: 'E. Cornec-Le Gall',
    role,
    is_active: true,
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z'
  }
}

async function mountGuide(role?: UserRole) {
  const pinia = createPinia()
  setActivePinia(pinia)
  if (role) {
    const auth = useAuthStore(pinia)
    auth.accessToken = 'test-token'
    auth.user = makeUser(role)
  }
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/', component: { render: () => null } },
      { path: '/curation/associations', component: { render: () => null } },
      { path: '/curation/guide', component: { render: () => null } },
      { path: '/reviews', component: { render: () => null } },
      { path: '/profile', component: { render: () => null } },
      { path: '/login', component: { render: () => null } },
      { path: '/tutorials', component: { render: () => null } }
    ]
  })
  await router.push('/curation/guide')
  await router.isReady()

  wrapper = mount(
    { render: () => h(TooltipProvider, () => h(ReviewerGuide)) },
    {
      global: { plugins: [router, pinia, createHead()] },
      attachTo: document.body
    }
  )
  await flushPromises()
  return wrapper
}

describe('ReviewerGuide view', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    resetVideos()
  })

  afterEach(() => {
    wrapper?.unmount()
    wrapper = undefined
    document.body.innerHTML = ''
    resetVideos()
  })

  it('renders all core handbook sections, decision matrix, score anchors, and privacy guarantee', async () => {
    const w = await mountGuide()

    expect(w.find('h1').text()).toBe('Reviewer guide')
    expect(w.find('a[href="/curation/associations"]').text()).toBe('Curated Associations')
    expect(w.find('a[href="/login"]').text()).toContain('Sign in')
    // Video tutorials header button hidden when no video manifest is loaded
    expect(w.find('a[href="/tutorials"]').exists()).toBe(false)

    // Section 1: 5-minute quick start
    const quickStartSteps = w.findAll('section#quick-start ol li')
    expect(quickStartSteps).toHaveLength(5)
    expect(w.find('section#quick-start').text()).toContain('Sign in with Gene Curator')
    expect(w.find('section#quick-start').text()).toContain('ORCID')
    expect(w.find('section#quick-start').text()).toContain('10-gene batch')

    // Section 2: Decision matrix with all 4 decisions (desktop table + mobile cards)
    const decisionRows = w.findAll('[data-testid="decision-row"]')
    expect(decisionRows).toHaveLength(4)
    expect(w.findAll('[data-testid="decision-card"]')).toHaveLength(4)
    const matrixText = w.find('section#decision-matrix').text()
    expect(matrixText).toContain('Release')
    expect(matrixText).toContain('Release after minor edits')
    expect(matrixText).toContain('Do not release: discuss')
    expect(matrixText).toContain('Outside my expertise')
    expect(matrixText).toContain('≥ 7')
    expect(matrixText).toContain('Human-reviewed')
    expect(matrixText).toContain('Changes requested')
    expect(matrixText).toContain('Under expert discussion')

    // Section 3: Lumping & splitting criteria and nephrology examples
    const lsText = w.find('section#lumping-splitting').text()
    expect(lsText).toContain('Assertion')
    expect(lsText).toContain('Disease entity')
    expect(lsText).toContain('Molecular mechanism')
    expect(lsText).toContain('Mode of inheritance')
    expect(lsText).toContain('ABCC6')
    expect(lsText).toContain('HNF1B')
    expect(lsText).toContain('TMEM67')
    expect(lsText).toContain('APOL1')
    expect(lsText).toContain('Phenotypic spectrum lumping (HNF1B and TMEM67): HNF1B-related')
    expect(lsText).toContain('Lumping & splitting (precuration)')
    expect(lsText).toContain('Open precuration')
    expect(lsText).not.toContain('↗')

    // Section 4: 0–10 agreement score anchors synced directly from SCORE_ANCHORS
    const anchorRows = w.findAll('[data-testid="score-anchor-row"]')
    expect(anchorRows).toHaveLength(SCORE_ANCHORS.length)
    SCORE_ANCHORS.forEach((anchor, idx) => {
      expect(anchorRows[idx]!.text()).toContain(String(idx))
      expect(anchorRows[idx]!.text()).toContain(anchor)
      expect(anchorRows[idx]!.text()).toContain(idx >= 7 ? 'Yes (≥ 7)' : 'No')
      expect(anchorRows[idx]!.text()).not.toContain('No (edits or discuss)')
    })

    // Section 5: Privacy, credit & Gene Curator handoff
    const privacyText = w.get('[data-testid="privacy-summary"]').text()
    expect(privacyText).toContain('Internal review discussion')
    expect(privacyText).toContain('never')
    expect(privacyText).toContain('ORCID')
    expect(privacyText).toContain('Gene Curator')

    // Section 6 omitted gracefully when no video manifest is loaded
    expect(w.find('[data-testid="guide-videos"]').exists()).toBe(false)
  })

  it('shows My reviews action button for reviewers, curators, and admins', async () => {
    const w = await mountGuide('reviewer')
    const header = w.get('[data-slot="page-header"]')
    expect(header.find('a[href="/reviews"]').text()).toContain('My reviews')
    expect(header.find('a[href="/login"]').exists()).toBe(false)
  })

  it('lists matching walkthrough videos when loaded from useVideos()', async () => {
    const { manifest, status } = useVideos()
    status.value = 'ready'
    manifest.value = {
      version: '1.0.0',
      license: 'CC BY 4.0',
      videos: [
        {
          id: '07-expert-review',
          title: 'Expert review workflow',
          summary: 'Walk through a batch from My reviews to release.',
          pages: ['/curation/guide', '/reviews'],
          duration: 185,
          video: '07.mp4',
          captions: '07.vtt',
          poster: '07.jpg',
          width: 1920,
          height: 1080,
          language: 'en'
        },
        {
          id: '01-home',
          title: 'Home overview',
          summary: 'Intro to the home page.',
          pages: ['/'],
          duration: 90,
          video: '01.mp4',
          captions: '01.vtt',
          poster: '01.jpg',
          width: 1920,
          height: 1080,
          language: 'en'
        }
      ]
    }

    const w = await mountGuide()
    expect(w.find('a[href="/tutorials"]').text()).toContain('Video tutorials')
    const videoSection = w.get('[data-testid="guide-videos"]')
    expect(videoSection.text()).toContain('Expert review workflow')
    expect(videoSection.text()).toContain('3:05')
    expect(videoSection.find('a[href="/tutorials#07-expert-review"]').exists()).toBe(true)
    expect(videoSection.text()).not.toContain('Home overview')
  })
})
