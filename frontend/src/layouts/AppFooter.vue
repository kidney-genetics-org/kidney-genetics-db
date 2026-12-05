<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { RouterLink } from 'vue-router'
import { getAllVersions, getFrontendVersion } from '@/utils/version'
import { config } from '@/config'
import { useLogStore } from '@/stores/logStore'
import { useVideos } from '@/composables/useVideos'
import { Button } from '@/components/ui/button'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import { Badge } from '@/components/ui/badge'
import { Separator } from '@/components/ui/separator'
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from '@/components/ui/tooltip'
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
  DialogFooter
} from '@/components/ui/dialog'
import {
  BookOpen,
  Braces,
  CircleAlert,
  CirclePlay,
  ExternalLink,
  Github,
  HelpCircle,
  Info,
  Plug,
  Scale,
  Server,
  ShieldAlert,
  ShieldCheck,
  Terminal,
  Wifi,
  WifiOff
} from 'lucide-vue-next'

const GITHUB_URL = 'https://github.com/kidney-genetics-org/kidney-genetics-db'

// OpenAPI / Swagger UI lives at the backend root `/docs`.
// Dev (vite): apiBaseUrl='http://localhost:8000' -> cross-origin to the backend.
// Docker/prod: apiBaseUrl='' -> same-origin '/docs', proxied to the backend by nginx.
const apiDocsUrl = `${config.apiBaseUrl}/docs`

const logStore = useLogStore()
const { manifest: videoManifest } = useVideos()

// Version state
const frontendVersion = ref(getFrontendVersion())
const backendVersion = ref('...')
const backendReachable = ref(false)

// Network status (SSR-safe default; actual value set in onMounted)
const isOnline = ref(true)

// Disclaimer
const disclaimerOpen = ref(false)
const disclaimerAcknowledged = ref(false)

// Computed
const errorCount = computed(() => logStore.errorCount)

// Network listeners
const handleOnline = () => {
  isOnline.value = true
}
const handleOffline = () => {
  isOnline.value = false
}

// Fetch backend version
async function checkBackend() {
  try {
    const versions = await getAllVersions()
    backendVersion.value = versions.backend?.version ?? 'unknown'
    backendReachable.value = true
  } catch {
    backendVersion.value = 'unreachable'
    backendReachable.value = false
  }
}

onMounted(() => {
  isOnline.value = navigator.onLine
  window.addEventListener('online', handleOnline)
  window.addEventListener('offline', handleOffline)
  // Check if disclaimer was previously acknowledged
  disclaimerAcknowledged.value = window.localStorage.getItem('kgdb-disclaimer') === 'true'
  checkBackend()
})

onUnmounted(() => {
  window.removeEventListener('online', handleOnline)
  window.removeEventListener('offline', handleOffline)
})

function acknowledgeDisclaimer() {
  disclaimerAcknowledged.value = true
  window.localStorage.setItem('kgdb-disclaimer', 'true')
  disclaimerOpen.value = false
}
</script>

<template>
  <!-- Fixed to the viewport: it never moves while content loads and adds no page scroll -->
  <footer
    class="fixed inset-x-0 bottom-0 z-40 border-t bg-background pb-[env(safe-area-inset-bottom)]"
  >
    <div
      class="mx-auto flex h-11 w-full max-w-7xl items-center justify-between px-4 sm:px-6 lg:px-8"
    >
      <!-- Left: Version + Online status -->
      <div class="flex items-center gap-1.5">
        <TooltipProvider :delay-duration="300">
          <!-- Version popover -->
          <Popover>
            <PopoverTrigger as-child>
              <Button
                variant="ghost"
                size="sm"
                class="h-8 px-2 text-xs text-muted-foreground tabular-nums"
                :aria-label="`Version v${frontendVersion} details`"
              >
                <Info class="size-3.5" aria-hidden="true" />
                v{{ frontendVersion }}
              </Button>
            </PopoverTrigger>
            <PopoverContent align="start" side="top" class="w-60 p-3">
              <div class="space-y-2">
                <div class="flex items-center justify-between">
                  <span class="text-xs font-medium">Frontend</span>
                  <Badge variant="secondary" class="text-xs">v{{ frontendVersion }}</Badge>
                </div>
                <div class="flex items-center justify-between">
                  <span class="text-xs font-medium">Backend</span>
                  <Badge
                    variant="secondary"
                    class="text-xs"
                    :class="!backendReachable && 'text-danger'"
                  >
                    <Server class="size-3 mr-1" aria-hidden="true" />
                    {{ backendReachable ? `v${backendVersion}` : 'unreachable' }}
                  </Badge>
                </div>
              </div>
            </PopoverContent>
          </Popover>

          <!-- Online + Backend indicators (hidden on mobile) -->
          <div class="hidden md:flex items-center gap-1.5">
            <!-- Online indicator -->
            <Tooltip>
              <TooltipTrigger as-child>
                <span
                  class="flex size-6 items-center justify-center rounded-sm focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
                  tabindex="0"
                  role="img"
                  :aria-label="isOnline ? 'Online' : 'Offline'"
                >
                  <Wifi v-if="isOnline" class="size-3.5 text-success" aria-hidden="true" />
                  <WifiOff v-else class="size-3.5 text-danger" aria-hidden="true" />
                </span>
              </TooltipTrigger>
              <TooltipContent side="top">
                <p>{{ isOnline ? 'Online' : 'Offline — some features unavailable' }}</p>
              </TooltipContent>
            </Tooltip>

            <!-- Backend status -->
            <Tooltip>
              <TooltipTrigger as-child>
                <span
                  class="flex size-6 items-center justify-center rounded-sm focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
                  tabindex="0"
                  role="img"
                  :aria-label="backendReachable ? 'Backend reachable' : 'Backend unreachable'"
                >
                  <Server
                    class="size-3.5"
                    :class="backendReachable ? 'text-success' : 'text-danger'"
                    aria-hidden="true"
                  />
                </span>
              </TooltipTrigger>
              <TooltipContent side="top">
                <p>Backend: {{ backendReachable ? `v${backendVersion}` : 'unreachable' }}</p>
              </TooltipContent>
            </Tooltip>
          </div>
        </TooltipProvider>
      </div>

      <!-- Right: Links + Log viewer -->
      <div class="flex items-center gap-0.5">
        <TooltipProvider :delay-duration="300">
          <!-- Reserved size-8 slot prevents footer icon shift when /videos/videos.json resolves -->
          <span class="inline-flex size-8 items-center justify-center">
            <Tooltip v-if="videoManifest">
              <TooltipTrigger as-child>
                <Button variant="ghost" size="icon" class="size-8" as-child>
                  <RouterLink to="/tutorials" aria-label="Video tutorials">
                    <CirclePlay class="size-4" aria-hidden="true" />
                  </RouterLink>
                </Button>
              </TooltipTrigger>
              <TooltipContent side="top"><p>Video tutorials</p></TooltipContent>
            </Tooltip>
          </span>

          <!-- GitHub -->
          <Tooltip>
            <TooltipTrigger as-child>
              <Button variant="ghost" size="icon" class="size-8" as-child>
                <a
                  :href="GITHUB_URL"
                  target="_blank"
                  rel="noopener noreferrer"
                  aria-label="GitHub Repository"
                >
                  <Github class="size-4" aria-hidden="true" />
                </a>
              </Button>
            </TooltipTrigger>
            <TooltipContent side="top"><p>GitHub Repository</p></TooltipContent>
          </Tooltip>

          <!-- API / OpenAPI docs -->
          <Tooltip>
            <TooltipTrigger as-child>
              <Button variant="ghost" size="icon" class="size-8" as-child>
                <a
                  :href="apiDocsUrl"
                  target="_blank"
                  rel="noopener noreferrer"
                  aria-label="API Documentation (OpenAPI)"
                >
                  <Braces class="size-4" aria-hidden="true" />
                </a>
              </Button>
            </TooltipTrigger>
            <TooltipContent side="top"><p>API Docs (OpenAPI)</p></TooltipContent>
          </Tooltip>

          <!-- MCP server (connect an AI agent) -->
          <Tooltip>
            <TooltipTrigger as-child>
              <Button variant="ghost" size="icon" class="size-8" as-child>
                <RouterLink to="/mcp" aria-label="MCP Server (connect an AI agent)">
                  <Plug class="size-4" aria-hidden="true" />
                </RouterLink>
              </Button>
            </TooltipTrigger>
            <TooltipContent side="top"><p>MCP — connect an AI agent</p></TooltipContent>
          </Tooltip>

          <!-- FAQ -->
          <Tooltip>
            <TooltipTrigger as-child>
              <Button variant="ghost" size="icon" class="size-8" as-child>
                <RouterLink to="/about#faq" aria-label="FAQ">
                  <HelpCircle class="size-4" aria-hidden="true" />
                </RouterLink>
              </Button>
            </TooltipTrigger>
            <TooltipContent side="top"><p>FAQ</p></TooltipContent>
          </Tooltip>

          <!-- Desktop-only: Docs, License, Issues, Disclaimer, Log Viewer -->
          <div class="hidden md:flex items-center gap-0.5">
            <!-- Docs -->
            <Tooltip>
              <TooltipTrigger as-child>
                <Button variant="ghost" size="icon" class="size-8" as-child>
                  <a
                    :href="`${GITHUB_URL}#readme`"
                    target="_blank"
                    rel="noopener noreferrer"
                    aria-label="Documentation"
                  >
                    <BookOpen class="size-4" aria-hidden="true" />
                  </a>
                </Button>
              </TooltipTrigger>
              <TooltipContent side="top"><p>Documentation</p></TooltipContent>
            </Tooltip>

            <!-- License -->
            <Tooltip>
              <TooltipTrigger as-child>
                <Button variant="ghost" size="icon" class="size-8" as-child>
                  <a
                    :href="`${GITHUB_URL}/blob/main/LICENSE`"
                    target="_blank"
                    rel="noopener noreferrer"
                    aria-label="License"
                  >
                    <Scale class="size-4" aria-hidden="true" />
                  </a>
                </Button>
              </TooltipTrigger>
              <TooltipContent side="top"><p>License</p></TooltipContent>
            </Tooltip>

            <!-- Issues -->
            <Tooltip>
              <TooltipTrigger as-child>
                <Button variant="ghost" size="icon" class="size-8" as-child>
                  <a
                    :href="`${GITHUB_URL}/issues`"
                    target="_blank"
                    rel="noopener noreferrer"
                    aria-label="Issues"
                  >
                    <CircleAlert class="size-4" aria-hidden="true" />
                  </a>
                </Button>
              </TooltipTrigger>
              <TooltipContent side="top"><p>Issues</p></TooltipContent>
            </Tooltip>

            <Separator orientation="vertical" class="h-4 mx-0.5" />

            <!-- Disclaimer -->
            <Tooltip>
              <TooltipTrigger as-child>
                <Button
                  variant="ghost"
                  size="icon"
                  class="size-8"
                  :class="disclaimerAcknowledged ? 'text-muted-foreground' : 'text-warning'"
                  :aria-label="
                    disclaimerAcknowledged ? 'Disclaimer acknowledged' : 'View disclaimer'
                  "
                  @click="disclaimerOpen = true"
                >
                  <ShieldCheck v-if="disclaimerAcknowledged" class="size-4" aria-hidden="true" />
                  <ShieldAlert v-else class="size-4" aria-hidden="true" />
                </Button>
              </TooltipTrigger>
              <TooltipContent side="top">
                <p>{{ disclaimerAcknowledged ? 'Disclaimer acknowledged' : 'View disclaimer' }}</p>
              </TooltipContent>
            </Tooltip>

            <!-- Log Viewer -->
            <Tooltip>
              <TooltipTrigger as-child>
                <Button
                  variant="ghost"
                  size="icon"
                  class="size-8 relative"
                  :aria-label="errorCount > 0 ? `Log Viewer (${errorCount} errors)` : 'Log Viewer'"
                  @click="logStore.showViewer"
                >
                  <Terminal class="size-4" aria-hidden="true" />
                  <span
                    v-if="errorCount > 0"
                    class="absolute top-0.5 right-0.5 size-2 rounded-full bg-danger"
                    aria-hidden="true"
                  />
                </Button>
              </TooltipTrigger>
              <TooltipContent side="top">
                <p>
                  Log Viewer
                  <kbd class="ml-1 font-mono text-xs opacity-70">Ctrl+Shift+L</kbd>
                </p>
              </TooltipContent>
            </Tooltip>
          </div>
        </TooltipProvider>
      </div>
    </div>

    <!-- Disclaimer Dialog -->
    <Dialog v-model:open="disclaimerOpen">
      <DialogContent class="max-w-lg">
        <DialogHeader>
          <DialogTitle class="flex items-center gap-2">
            <CircleAlert class="size-5 text-warning" aria-hidden="true" />
            Research Use Disclaimer
          </DialogTitle>
          <DialogDescription>
            Please read and acknowledge before using this application.
          </DialogDescription>
        </DialogHeader>
        <div class="space-y-3 text-sm">
          <p>
            The <strong>Kidney-Genetics Database (KGDB)</strong> aggregates gene-disease association
            data from multiple public sources including ClinGen, GenCC, PanelApp, HPO, ClinVar,
            gnomAD, and PubMed.
          </p>
          <div class="rounded-md border border-warning/30 bg-warning-subtle p-3">
            <p class="text-xs text-foreground">
              The information on this website is not intended for direct diagnostic use or medical
              decision-making without review by a genetics professional. Individuals should not
              change their health behavior solely on the basis of information contained on this
              website. KGDB does not independently verify the data obtained from these sources.
            </p>
          </div>
          <p class="text-xs text-muted-foreground">
            Data may be incomplete, outdated, or contain errors inherent to the original sources.
            Researchers should always verify findings against primary source databases. This tool is
            provided as-is under the
            <a
              :href="`${GITHUB_URL}/blob/main/LICENSE`"
              target="_blank"
              rel="noopener noreferrer"
              class="underline"
            >
              MIT License
              <ExternalLink class="size-3 inline" aria-hidden="true" />
            </a>
            .
          </p>
        </div>
        <DialogFooter>
          <Button v-if="!disclaimerAcknowledged" variant="default" @click="acknowledgeDisclaimer">
            <ShieldCheck class="size-4 mr-1" />
            I Understand
          </Button>
          <Button v-else variant="outline" @click="disclaimerOpen = false">Close</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  </footer>
</template>
