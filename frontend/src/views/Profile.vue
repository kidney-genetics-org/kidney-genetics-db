<template>
  <div :class="PAGE_CONTAINER">
    <PageHeader
      title="Your profile"
      description="Your account details, reviewer profile, and password."
    >
      <template #breadcrumb>
        <Breadcrumb>
          <BreadcrumbList>
            <BreadcrumbItem>
              <BreadcrumbLink as-child><RouterLink to="/">Home</RouterLink></BreadcrumbLink>
            </BreadcrumbItem>
            <BreadcrumbSeparator />
            <BreadcrumbItem><BreadcrumbPage>Profile</BreadcrumbPage></BreadcrumbItem>
          </BreadcrumbList>
        </Breadcrumb>
      </template>
    </PageHeader>

    <div class="grid grid-cols-1 items-start gap-6 lg:grid-cols-12">
      <div class="space-y-6 lg:col-span-5">
        <Card>
          <CardHeader>
            <CardTitle tag="h2" class="text-base font-semibold">Account</CardTitle>
          </CardHeader>
          <CardContent>
            <!-- Core identity fields are read-only; admins edit name, email, and role (#374) -->
            <dl class="grid grid-cols-[auto_1fr] gap-x-4 gap-y-3 text-sm">
              <dt class="text-muted-foreground">Username</dt>
              <dd class="min-w-0 break-words font-medium">{{ authStore.user?.username }}</dd>
              <dt class="text-muted-foreground">Email</dt>
              <dd class="min-w-0 break-all">{{ authStore.user?.email }}</dd>
              <template v-if="fullName">
                <dt class="text-muted-foreground">Full name</dt>
                <dd class="min-w-0 break-words">{{ fullName }}</dd>
              </template>
              <template v-if="authStore.user?.orcid">
                <dt class="text-muted-foreground">ORCID</dt>
                <dd class="min-w-0 break-all">
                  <a
                    :href="`https://orcid.org/${authStore.user.orcid}`"
                    target="_blank"
                    rel="noopener noreferrer"
                    class="font-mono text-primary underline-offset-4 hover:underline"
                  >
                    {{ authStore.user.orcid }}
                  </a>
                </dd>
              </template>
              <template v-if="authStore.user?.affiliation">
                <dt class="text-muted-foreground">Affiliation</dt>
                <dd class="min-w-0 break-words">{{ authStore.user.affiliation }}</dd>
              </template>
              <dt class="text-muted-foreground">Role</dt>
              <dd><Chip kind="neutral" :label="roleLabel" /></dd>
              <dt class="text-muted-foreground">Status</dt>
              <dd>
                <StatusBadge :status="authStore.user?.is_active ? 'active' : 'inactive'" />
              </dd>
              <dt class="text-muted-foreground">Member since</dt>
              <dd class="tabular-nums">{{ formatDate(authStore.user?.created_at) }}</dd>
              <dt class="text-muted-foreground">Last sign-in</dt>
              <dd class="tabular-nums">{{ formatDate(lastLogin) }}</dd>
            </dl>
            <p class="mt-4 text-sm text-muted-foreground">
              To change your name or email, ask an administrator.
            </p>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle tag="h2" class="text-base font-semibold">Connected accounts</CardTitle>
            <CardDescription>Federated sign-in links for this account.</CardDescription>
          </CardHeader>
          <CardContent class="space-y-3">
            <FormAlert v-if="oauthNotice" tone="success">{{ oauthNotice }}</FormAlert>
            <FormAlert v-if="oauthError">{{ oauthError }}</FormAlert>

            <div
              v-if="geneCuratorIdentity"
              class="space-y-3 rounded-md border border-border bg-muted/40 p-3 text-sm"
            >
              <div class="flex items-center justify-between gap-2">
                <span class="font-medium text-foreground">Gene Curator</span>
                <StatusBadge status="active" label="Connected" />
              </div>
              <dl class="space-y-1 text-xs text-muted-foreground">
                <div
                  v-if="geneCuratorIdentity.email"
                  class="flex items-center justify-between gap-2"
                >
                  <dt class="shrink-0">Email</dt>
                  <dd class="min-w-0 truncate text-foreground" :title="geneCuratorIdentity.email">
                    {{ geneCuratorIdentity.email }}
                  </dd>
                </div>
                <div class="flex items-center justify-between gap-2">
                  <dt class="shrink-0">Subject ID</dt>
                  <dd
                    class="min-w-0 truncate font-mono text-foreground"
                    :title="geneCuratorIdentity.subject"
                  >
                    {{ geneCuratorIdentity.subject }}
                  </dd>
                </div>
                <div class="flex items-center justify-between gap-2">
                  <dt class="shrink-0">Linked</dt>
                  <dd class="tabular-nums text-foreground">
                    {{ formatDate(geneCuratorIdentity.linked_at) }}
                  </dd>
                </div>
              </dl>
              <Button
                type="button"
                variant="outline"
                size="sm"
                class="w-full"
                :disabled="unlinkingProvider === 'gene_curator'"
                @click="onUnlink('gene_curator')"
              >
                <Unlink class="size-4" aria-hidden="true" />
                {{ unlinkingProvider === 'gene_curator' ? 'Unlinking…' : 'Unlink' }}
              </Button>
            </div>

            <div v-else-if="geneCuratorProvider" class="space-y-3 text-sm">
              <p class="text-muted-foreground">
                Link your Gene Curator account to sign in with a single federated identity.
              </p>
              <Button
                v-if="authStore.isAuthenticated"
                type="button"
                variant="outline"
                size="sm"
                class="w-full"
                :disabled="linkingGeneCurator"
                @click="onLinkGeneCurator"
              >
                <Link2 class="size-4" aria-hidden="true" />
                {{ linkingGeneCurator ? 'Opening Gene Curator…' : 'Link Gene Curator account' }}
              </Button>
            </div>

            <p v-else-if="!loadingIdentities" class="text-sm text-muted-foreground">
              An administrator can connect your account to Gene Curator once federation is enabled
              on this server.
            </p>
          </CardContent>
        </Card>

        <Card v-if="authStore.isAdmin">
          <CardHeader>
            <CardTitle tag="h2" class="text-base font-semibold">Administration</CardTitle>
          </CardHeader>
          <CardContent class="space-y-1">
            <RouterLink
              to="/admin"
              class="flex items-center gap-2 rounded-md px-2 py-1.5 text-sm hover:bg-muted"
            >
              <ShieldCheck class="size-4 text-muted-foreground" aria-hidden="true" />
              Admin panel
            </RouterLink>
            <RouterLink
              to="/admin/users"
              class="flex items-center gap-2 rounded-md px-2 py-1.5 text-sm hover:bg-muted"
            >
              <Users class="size-4 text-muted-foreground" aria-hidden="true" />
              Manage users
            </RouterLink>
          </CardContent>
        </Card>
      </div>

      <div class="space-y-6 lg:col-span-7">
        <Card>
          <CardHeader>
            <CardTitle tag="h2" class="text-base font-semibold">Reviewer profile</CardTitle>
            <CardDescription>
              Your ORCID iD, institutional affiliation, and public attribution preference.
            </CardDescription>
          </CardHeader>
          <CardContent class="space-y-5">
            <form
              data-testid="reviewer-profile-form"
              class="space-y-4"
              novalidate
              @submit.prevent="onSaveProfile"
            >
              <div class="grid grid-cols-1 gap-4 sm:grid-cols-2">
                <div class="space-y-1.5">
                  <Label for="profile-orcid">ORCID iD</Label>
                  <Input
                    id="profile-orcid"
                    v-model="orcidInput"
                    type="text"
                    autocomplete="off"
                    placeholder="0000-0002-1825-0097"
                    maxlength="19"
                    class="font-mono"
                    :disabled="savingProfile"
                    :aria-invalid="profileError ? 'true' : undefined"
                    aria-describedby="profile-orcid-help"
                  />
                  <p id="profile-orcid-help" class="text-xs text-muted-foreground">
                    16-digit ORCID iD with hyphens, e.g. 0000-0002-1825-0097
                  </p>
                </div>

                <div class="space-y-1.5">
                  <Label for="profile-affiliation">Affiliation</Label>
                  <Input
                    id="profile-affiliation"
                    v-model="affiliationInput"
                    type="text"
                    autocomplete="organization"
                    placeholder="Charité – Universitätsmedizin Berlin"
                    maxlength="300"
                    :disabled="savingProfile"
                  />
                </div>
              </div>

              <FormAlert v-if="profileError">{{ profileError }}</FormAlert>

              <div class="flex justify-end">
                <Button type="submit" :disabled="savingProfile">
                  {{ savingProfile ? 'Saving…' : 'Save reviewer profile' }}
                </Button>
              </div>
            </form>

            <div class="space-y-2 border-t pt-4">
              <p class="text-sm font-medium text-foreground">Public reviewer credit</p>
              <div class="flex items-center justify-between gap-3">
                <Label for="display-consent" class="text-sm font-normal text-muted-foreground">
                  Show my name, ORCID and affiliation on released records
                </Label>
                <Switch
                  id="display-consent"
                  :model-value="Boolean(authStore.user?.display_consent)"
                  :disabled="savingConsent"
                  @update:model-value="onConsentChange"
                />
              </div>
              <p v-if="consentError" role="alert" class="text-sm text-destructive">
                {{ consentError }}
              </p>
            </div>
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle tag="h2" class="text-base font-semibold">Change password</CardTitle>
            <CardDescription>You will be signed out and asked to sign in again.</CardDescription>
          </CardHeader>
          <CardContent>
            <form
              ref="form"
              data-testid="change-password-form"
              class="space-y-4"
              novalidate
              @submit.prevent="onSubmit"
            >
              <FormField v-slot="{ componentField }" name="currentPassword">
                <FormItem class="sm:max-w-[calc(50%-0.5rem)]">
                  <FormLabel>Current password</FormLabel>
                  <FormControl>
                    <PasswordInput
                      v-bind="componentField"
                      autocomplete="current-password"
                      :disabled="authStore.isLoading"
                    />
                  </FormControl>
                  <FormMessage />
                </FormItem>
              </FormField>
              <div class="grid grid-cols-1 gap-4 sm:grid-cols-2">
                <FormField v-slot="{ componentField }" name="newPassword">
                  <FormItem>
                    <FormLabel>New password</FormLabel>
                    <FormControl>
                      <PasswordInput
                        v-bind="componentField"
                        autocomplete="new-password"
                        :disabled="authStore.isLoading"
                      />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                </FormField>
                <FormField v-slot="{ componentField }" name="confirmPassword">
                  <FormItem>
                    <FormLabel>Repeat new password</FormLabel>
                    <FormControl>
                      <PasswordInput
                        v-bind="componentField"
                        autocomplete="new-password"
                        :disabled="authStore.isLoading"
                      />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                </FormField>
              </div>

              <FormAlert v-if="authStore.error">{{ authStore.error }}</FormAlert>

              <div class="flex justify-end">
                <Button type="submit" :disabled="authStore.isLoading">
                  {{ authStore.isLoading ? 'Changing…' : 'Change password' }}
                </Button>
              </div>
            </form>
          </CardContent>
        </Card>

        <NotificationPrefsCard v-if="authStore.isAuthenticated" />
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, useTemplateRef, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import { toast } from 'vue-sonner'
import { z } from 'zod/v3'
import { toTypedSchema } from '@vee-validate/zod'
import { useForm } from 'vee-validate'
import { Link2, ShieldCheck, Unlink, Users } from 'lucide-vue-next'
import * as authApi from '@/api/auth'
import type { LinkedIdentity, OAuthProviderInfo } from '@/api/auth'
import { useAuthStore } from '@/stores/auth'
import { getApiErrorMessage } from '@/utils/apiError'
import { Chip, PageHeader, PAGE_CONTAINER, StatusBadge } from '@/components/shared'
import NotificationPrefsCard from '@/components/auth/NotificationPrefsCard.vue'
import FormAlert from '@/components/auth/FormAlert.vue'
import PasswordInput from '@/components/auth/PasswordInput.vue'
import { focusFirstInvalid } from '@/components/auth/focusFirstInvalid'
import {
  Breadcrumb,
  BreadcrumbItem,
  BreadcrumbLink,
  BreadcrumbList,
  BreadcrumbPage,
  BreadcrumbSeparator
} from '@/components/ui/breadcrumb'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Switch } from '@/components/ui/switch'
import { FormControl, FormField, FormItem, FormLabel, FormMessage } from '@/components/ui/form'

const authStore = useAuthStore()
const route = useRoute()
const router = useRouter()
const formRef = useTemplateRef('form')

const identities = ref<LinkedIdentity[]>([])
const oauthProviders = ref<OAuthProviderInfo[]>([])
const loadingIdentities = ref(false)
const unlinkingProvider = ref<string | null>(null)
const linkingGeneCurator = ref(false)
const oauthNotice = ref<string | null>(null)
const oauthError = ref<string | null>(null)

const geneCuratorIdentity = computed(
  () => identities.value.find(item => item.provider === 'gene_curator') ?? null
)
const geneCuratorProvider = computed(
  () => oauthProviders.value.find(item => item.id === 'gene_curator') ?? null
)

async function safeCall<T>(fn: () => Promise<T>, fallback: T): Promise<T> {
  try {
    return await fn()
  } catch {
    return fallback
  }
}

async function loadConnectedAccounts() {
  loadingIdentities.value = true
  try {
    const [loadedIdentities, loadedProviders] = await Promise.all([
      safeCall(() => authApi.getLinkedIdentities(), []),
      safeCall(() => authApi.getOAuthProviders(), [])
    ])
    identities.value = Array.isArray(loadedIdentities) ? loadedIdentities : []
    oauthProviders.value = Array.isArray(loadedProviders) ? loadedProviders : []
  } finally {
    loadingIdentities.value = false
  }
}

async function onLinkGeneCurator() {
  oauthError.value = null
  oauthNotice.value = null
  linkingGeneCurator.value = true
  try {
    window.location.assign(await authApi.startGeneCuratorLink('/profile'))
  } catch (err: unknown) {
    oauthError.value = getApiErrorMessage(err, 'Could not start linking. Please try again.')
  } finally {
    // Also after success: the browser may restore this page when the user goes back
    linkingGeneCurator.value = false
  }
}

async function onUnlink(provider: string) {
  oauthError.value = null
  oauthNotice.value = null
  unlinkingProvider.value = provider
  try {
    await authApi.unlinkIdentity(provider)
    await loadConnectedAccounts()
    toast.success('Gene Curator account unlinked.')
  } catch (err: unknown) {
    oauthError.value = getApiErrorMessage(
      err,
      'Could not unlink the connected account. Please try again.'
    )
  } finally {
    unlinkingProvider.value = null
  }
}

onMounted(() => {
  authStore.clearError()

  const nextQuery = { ...route.query }
  let queryChanged = false
  if (route.query.oauth_linked === 'gene_curator') {
    oauthNotice.value = 'Gene Curator account linked successfully.'
    delete nextQuery.oauth_linked
    queryChanged = true
  }
  if (typeof route.query.oauth_error === 'string' && route.query.oauth_error) {
    oauthError.value = route.query.oauth_error
    delete nextQuery.oauth_error
    queryChanged = true
  }
  if (queryChanged) {
    void router.replace({ path: route.path, query: nextQuery })
  }

  void loadConnectedAccounts()
})

// Optional fields the API may send beyond the User type
const extra = computed(
  () => (authStore.user ?? {}) as { full_name?: string | null; last_login?: string | null }
)
const fullName = computed(() => extra.value.full_name || '')
const lastLogin = computed(() => extra.value.last_login)

const ROLE_LABELS: Record<string, string> = {
  admin: 'Administrator',
  curator: 'Curator',
  reviewer: 'Reviewer',
  viewer: 'Viewer',
  public: 'Public'
}
const roleLabel = computed(() => ROLE_LABELS[authStore.userRole ?? ''] ?? authStore.userRole ?? '')

const orcidInput = ref(authStore.user?.orcid ?? '')
const affiliationInput = ref(authStore.user?.affiliation ?? '')
const savingProfile = ref(false)
const profileError = ref('')

// The store replaces the user on every profile change (the credit switch, the refresh after
// page load): follow the saved values, but keep what the user has typed and not saved yet.
watch(
  () => authStore.user,
  (next, previous) => {
    const sameUser = next?.id === previous?.id
    if (!sameUser || orcidInput.value === (previous?.orcid ?? '')) {
      orcidInput.value = next?.orcid ?? ''
    }
    if (!sameUser || affiliationInput.value === (previous?.affiliation ?? '')) {
      affiliationInput.value = next?.affiliation ?? ''
    }
  }
)

async function onSaveProfile() {
  profileError.value = ''
  savingProfile.value = true
  const cleanedOrcid = orcidInput.value.trim()
  const cleanedAffiliation = affiliationInput.value.trim()
  try {
    const updated = await authStore.updateProfile({
      orcid: cleanedOrcid || null,
      affiliation: cleanedAffiliation || null
    })
    orcidInput.value = updated.orcid ?? ''
    affiliationInput.value = updated.affiliation ?? ''
    toast.success('Reviewer profile saved.')
  } catch (err: unknown) {
    profileError.value = getApiErrorMessage(err, 'Could not save your reviewer profile.').replace(
      /^(Validation failed for '[^']*':\s*)?Value error,\s*/i,
      ''
    )
  } finally {
    savingProfile.value = false
  }
}

const savingConsent = ref(false)
const consentError = ref('')

async function onConsentChange(next: boolean) {
  consentError.value = ''
  savingConsent.value = true
  try {
    await authStore.updateProfile({ display_consent: next })
    toast.success(
      next
        ? 'Your name, ORCID and affiliation will be shown on released records.'
        : 'Public reviewer credit turned off.'
    )
  } catch (err: unknown) {
    consentError.value = getApiErrorMessage(err, 'Could not update your public credit preference.')
  } finally {
    savingConsent.value = false
  }
}

const formatDate = (dateString: string | undefined | null) => {
  if (!dateString) return 'Never'
  const date = new Date(dateString)
  return date.toLocaleDateString('en-US', { year: 'numeric', month: 'short', day: 'numeric' })
}

const passwordSchema = toTypedSchema(
  z
    .object({
      currentPassword: z.string().min(1, 'Enter your current password'),
      newPassword: z.string().min(8, 'Password must be at least 8 characters'),
      confirmPassword: z.string().min(1, 'Repeat the new password')
    })
    .refine(v => v.newPassword === v.confirmPassword, {
      message: 'Passwords do not match',
      path: ['confirmPassword']
    })
)

const { handleSubmit } = useForm({
  validationSchema: passwordSchema,
  initialValues: { currentPassword: '', newPassword: '', confirmPassword: '' }
})

// On success the store signs out and redirects to /login (#290)
const onSubmit = handleSubmit(
  values => authStore.changePassword(values.currentPassword, values.newPassword),
  () => focusFirstInvalid(formRef.value)
)
</script>
