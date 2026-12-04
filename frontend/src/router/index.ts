/**
 * Vue Router configuration
 *
 * Routes are exported for use by vite-ssg in main.ts.
 * Navigation guards are registered in main.ts where the router instance is available.
 */

import 'vue-router'
import type { RouteRecordRaw } from 'vue-router'

declare module 'vue-router' {
  // eslint-disable-next-line no-unused-vars
  interface RouteMeta {
    requiresAuth?: boolean
    requiresAdmin?: boolean
    requiresCurator?: boolean
    requiresReviewer?: boolean
    title?: string
    description?: string
    noindex?: boolean
  }
}

/**
 * Validate a post-login or recovery redirect target so only same-origin relative
 * paths (starting with a single `/`, never `//` or `/\`) are allowed.
 */
export function safeRedirectPath(raw: unknown): string {
  return typeof raw === 'string' && /^\/(?![/\\])/.test(raw) ? raw : '/'
}

export const routes: RouteRecordRaw[] = [
  {
    path: '/',
    name: 'home',
    component: () => import('../views/Home.vue'),
    meta: {
      title: 'Home',
      description:
        'Kidney Genetics Database (KGDB) — evidence-based nephrology gene panel and renal genetics resource. Curated kidney disease genes with multi-source evidence scores.'
    }
  },
  {
    path: '/genes',
    name: 'genes',
    component: () => import('../views/Genes.vue'),
    meta: {
      title: 'Gene Browser',
      description:
        'Search and explore curated kidney disease gene-disease associations with evidence scores from multiple genomic sources.'
    }
  },
  {
    path: '/genes/:symbol',
    name: 'gene-detail',
    component: () => import('../views/GeneDetail.vue'),
    props: true,
    meta: {
      title: 'Gene Detail',
      description: 'Detailed gene information with evidence scores and annotations.'
    }
  },
  {
    path: '/genes/:symbol/structure',
    name: 'gene-structure',
    component: () => import('../views/GeneStructure.vue'),
    props: true,
    meta: {
      title: 'Gene Structure',
      description: 'Gene structure visualization with exon maps and protein domains.'
    },
    beforeEnter: to => {
      // Validate gene symbol format
      const symbol = to.params['symbol']
      if (typeof symbol !== 'string' || !/^[A-Z0-9][A-Z0-9-]*$/i.test(symbol)) {
        return { name: 'genes' }
      }
    }
  },
  {
    path: '/dashboard',
    name: 'dashboard',
    component: () => import('../views/Dashboard.vue'),
    meta: {
      title: 'Dashboard',
      description:
        'Comprehensive analysis of kidney disease gene-disease associations across multiple genomic data sources.'
    }
  },
  {
    path: '/about',
    name: 'about',
    component: () => import('../views/About.vue'),
    meta: {
      title: 'About',
      description:
        'Learn about the Kidney Genetics Database, its core concepts, data pipeline, and evidence scoring.'
    }
  },
  {
    path: '/data-sources',
    name: 'data-sources',
    component: () => import('../views/DataSources.vue'),
    meta: {
      title: 'Data Sources',
      description:
        'Live status and statistics from integrated genomic data sources including PanelApp, ClinGen, GenCC, and more.'
    }
  },
  {
    path: '/network-analysis',
    name: 'network-analysis',
    component: () => import('../views/NetworkAnalysis.vue'),
    meta: {
      title: 'Network Analysis',
      description:
        'Explore protein-protein interaction networks and functional clusters across kidney disease genes.'
    }
  },
  {
    path: '/curation/guide',
    name: 'reviewer-guide',
    component: () => import('../views/ReviewerGuide.vue'),
    meta: {
      title: 'Reviewer guide',
      description:
        'Expert review handbook for Kidney-Genetics Database curations: quick start, decision matrix, ClinGen lumping & splitting, 0–10 agreement anchors, and privacy rules.'
    }
  },
  {
    path: '/curation/associations',
    name: 'curated-associations',
    component: () => import('../views/CuratedAssociations.vue'),
    meta: {
      title: 'Curated Associations',
      description:
        'Expert-reviewed kidney gene-disease associations with MONDO/OMIM identifiers and PubMed citations.'
    }
  },
  {
    path: '/curation/associations/:symbol',
    name: 'curated-gene',
    component: () => import('../views/CuratedGene.vue'),
    props: true,
    meta: {
      title: 'Curated Gene',
      description: 'Expert-reviewed kidney gene-disease associations for one gene.'
    }
  },
  {
    path: '/curation/reports',
    name: 'curation-reports',
    component: () => import('../views/CurationReports.vue'),
    meta: { requiresAuth: true, requiresCurator: true, title: 'Curation Reports', noindex: true }
  },
  {
    path: '/reviews',
    name: 'my-reviews',
    component: () => import('../views/MyReviews.vue'),
    meta: { requiresAuth: true, requiresReviewer: true, title: 'My reviews', noindex: true }
  },
  {
    path: '/login',
    name: 'login',
    component: () => import('../views/Login.vue'),
    meta: { title: 'Login', noindex: true }
  },
  {
    path: '/forgot-password',
    name: 'forgot-password',
    component: () => import('../views/ForgotPassword.vue'),
    meta: { title: 'Forgot Password', noindex: true }
  },
  {
    path: '/reset-password',
    name: 'reset-password',
    component: () => import('../views/ResetPassword.vue'),
    meta: { title: 'Reset Password', noindex: true }
  },
  {
    path: '/profile',
    name: 'profile',
    component: () => import('../views/Profile.vue'),
    meta: { requiresAuth: true, title: 'Profile', noindex: true }
  },
  // Admin routes (protected)
  {
    path: '/admin',
    name: 'admin',
    component: () => import('../views/admin/AdminDashboard.vue'),
    meta: { requiresAuth: true, requiresAdmin: true, title: 'Admin Dashboard', noindex: true }
  },
  {
    path: '/admin/users',
    name: 'admin-users',
    component: () => import('../views/admin/AdminUserManagement.vue'),
    meta: { requiresAuth: true, requiresAdmin: true, title: 'User Management', noindex: true }
  },
  {
    path: '/admin/cache',
    name: 'admin-cache',
    component: () => import('../views/admin/AdminCacheManagement.vue'),
    meta: { requiresAuth: true, requiresAdmin: true, title: 'Cache Management', noindex: true }
  },
  {
    path: '/admin/logs',
    name: 'admin-logs',
    component: () => import('../views/admin/AdminLogViewer.vue'),
    meta: { requiresAuth: true, requiresAdmin: true, title: 'Log Viewer', noindex: true }
  },
  {
    path: '/admin/pipeline',
    name: 'admin-pipeline',
    component: () => import('../views/admin/AdminPipeline.vue'),
    meta: { requiresAuth: true, requiresAdmin: true, title: 'Pipeline Management', noindex: true }
  },
  {
    path: '/admin/staging',
    name: 'admin-staging',
    component: () => import('../views/admin/AdminGeneStaging.vue'),
    // The staging API accepts curators, so the page does too (#375)
    meta: { requiresAuth: true, requiresCurator: true, title: 'Gene Staging', noindex: true }
  },
  {
    path: '/admin/annotations',
    name: 'admin-annotations',
    component: () => import('../views/admin/AdminAnnotations.vue'),
    meta: { requiresAuth: true, requiresAdmin: true, title: 'Annotations', noindex: true }
  },
  {
    path: '/admin/releases',
    name: 'admin-releases',
    component: () => import('../views/admin/AdminReleases.vue'),
    meta: { requiresAuth: true, requiresAdmin: true, title: 'Releases', noindex: true }
  },
  {
    path: '/admin/volunteer-applications',
    name: 'admin-volunteer-applications',
    component: () => import('../views/admin/AdminVolunteerApplications.vue'),
    meta: {
      requiresAuth: true,
      requiresAdmin: true,
      title: 'Volunteer Applications',
      noindex: true
    }
  },
  {
    path: '/admin/backups',
    name: 'admin-backups',
    component: () => import('../views/admin/AdminBackups.vue'),
    meta: { requiresAuth: true, requiresAdmin: true, title: 'Backups', noindex: true }
  },
  {
    path: '/admin/settings',
    name: 'admin-settings',
    component: () => import('../views/admin/AdminSettings.vue'),
    meta: { requiresAuth: true, requiresAdmin: true, title: 'Settings', noindex: true }
  },
  {
    path: '/admin/hybrid-sources',
    name: 'admin-hybrid-sources',
    component: () => import('../views/admin/AdminHybridSources.vue'),
    meta: { requiresAuth: true, requiresAdmin: true, title: 'Hybrid Sources', noindex: true }
  },
  {
    path: '/admin/gene-curator-import',
    name: 'admin-gene-curator-import',
    component: () => import('../views/admin/AdminGeneCuratorImport.vue'),
    meta: { requiresAuth: true, requiresAdmin: true, title: 'Gene Curator Import', noindex: true }
  },
  {
    path: '/admin/review',
    name: 'admin-review',
    component: () => import('../views/admin/AdminReview.vue'),
    meta: { requiresAuth: true, requiresAdmin: true, title: 'Expert review', noindex: true }
  },
  {
    // The FAQ is now the Questions section of About
    path: '/faq',
    redirect: { path: '/about', hash: '#faq' }
  },
  {
    path: '/mcp',
    name: 'mcp',
    component: () => import('../views/MCP.vue'),
    meta: {
      title: 'MCP Server',
      description:
        'Connect AI agents to the Kidney Genetics Database via the Model Context Protocol (MCP) — read-only access to curated kidney gene data.'
    }
  },
  {
    // Hidden (renders Not Found) when the deployment has no video bundle at /videos/
    path: '/tutorials',
    name: 'tutorials',
    component: () => import('../views/Tutorials.vue'),
    meta: {
      title: 'Video tutorials',
      description:
        'Short, captioned video tutorials on the kidney gene evidence score and each part of the Kidney Genetics Database.'
    }
  },
  {
    // SPA fallback document for non-prerendered routes (see AppShell.vue); no meta on purpose
    path: '/app-shell',
    name: 'app-shell',
    component: () => import('../views/AppShell.vue')
  },
  {
    path: '/:pathMatch(.*)*',
    name: 'NotFound',
    component: () => import('../views/NotFound.vue'),
    meta: {
      title: 'Page Not Found',
      description: 'The requested page was not found.',
      noindex: true
    }
  }
]
