<script setup lang="ts">
import { computed, onMounted, ref, useTemplateRef, watch } from 'vue'
import { z } from 'zod/v3'
import { toTypedSchema } from '@vee-validate/zod'
import { useForm } from 'vee-validate'
import { useAuthStore } from '@/stores/auth'
import { useRouter, useRoute, RouterLink } from 'vue-router'
import { safeRedirectPath } from '@/router'
import * as authApi from '@/api/auth'
import type { OAuthProviderInfo } from '@/api/auth'
import KidneyGeneticsLogo from '@/components/KidneyGeneticsLogo.vue'
import FormAlert from '@/components/auth/FormAlert.vue'
import PasswordInput from '@/components/auth/PasswordInput.vue'
import { focusFirstInvalid } from '@/components/auth/focusFirstInvalid'
import { Card, CardContent, CardFooter } from '@/components/ui/card'
import { Input } from '@/components/ui/input'
import { Button } from '@/components/ui/button'
import { FormControl, FormField, FormItem, FormLabel, FormMessage } from '@/components/ui/form'
import { ArrowLeft, Link2 } from 'lucide-vue-next'
import { toast } from 'vue-sonner'

const authStore = useAuthStore()
const router = useRouter()
const route = useRoute()
const formRef = useTemplateRef('form')

const oauthProviders = ref<OAuthProviderInfo[]>([])
const oauthError = ref<string | null>(null)
const displayError = computed(() => authStore.error || oauthError.value)

function resolvePostLoginTarget(raw: unknown): string {
  const safe = safeRedirectPath(raw)
  if (safe !== '/') return safe
  return authStore.isReviewer ? '/reviews' : '/'
}

const redirectTarget = computed(() => safeRedirectPath(route.query.redirect ?? route.query.next))

function providerAuthorizeUrl(provider: OAuthProviderInfo): string {
  return `${provider.authorize_url}?next=${encodeURIComponent(redirectTarget.value)}`
}

function cleanQueryParams(keys: string[]) {
  const nextQuery = { ...route.query }
  let changed = false
  for (const key of keys) {
    if (key in nextQuery) {
      delete nextQuery[key]
      changed = true
    }
  }
  if (changed) {
    void router.replace({ path: route.path, query: nextQuery })
  }
}

async function loadOAuthProviders() {
  try {
    if (typeof authApi.getOAuthProviders === 'function') {
      const providers = await authApi.getOAuthProviders()
      oauthProviders.value = Array.isArray(providers) ? providers : []
    }
  } catch {
    oauthProviders.value = []
  }
}

// Same Zod schema as LoginModal
const loginSchema = toTypedSchema(
  z.object({
    username: z.string().min(1, 'Username or email is required'),
    password: z.string().min(1, 'Password is required')
  })
)

// Empty initial values so an empty submit shows the schema messages, not "Required"
const { handleSubmit } = useForm({
  validationSchema: loginSchema,
  initialValues: { username: '', password: '' }
})

const onSubmit = handleSubmit(
  async values => {
    oauthError.value = null
    const success = await authStore.login(values.username, values.password)

    if (success) {
      router.push(resolvePostLoginTarget(route.query.redirect))
    }
  },
  () => focusFirstInvalid(formRef.value)
)

// A page-load refresh that was retried in the background can restore the session while this
// page is open. The sign-in flows on this page navigate on their own (isLoading).
watch(
  () => authStore.isAuthenticated,
  signedIn => {
    if (signedIn && !authStore.isLoading) {
      router.replace(resolvePostLoginTarget(route.query.redirect))
    }
  }
)

// Handle OAuth callbacks/errors, fetch enabled providers, or redirect if already signed in
onMounted(async () => {
  if (route.query.reason === 'password_changed') {
    toast.success('Password changed. Please sign in again.', { duration: 5000 })
  }

  if (typeof route.query.oauth_error === 'string' && route.query.oauth_error) {
    oauthError.value = route.query.oauth_error
    cleanQueryParams(['oauth_error'])
  }

  const oauthCode = typeof route.query.oauth_code === 'string' ? route.query.oauth_code : ''
  const oauthNext = route.query.next

  void loadOAuthProviders()

  if (oauthCode) {
    cleanQueryParams(['oauth_code', 'next'])
    const success = await authStore.completeOAuthLogin(oauthCode)
    if (success) {
      router.replace(resolvePostLoginTarget(oauthNext))
      return
    }
  }

  await authStore.initReady
  if (authStore.isAuthenticated) {
    router.replace(resolvePostLoginTarget(route.query.redirect))
  }
})
</script>

<template>
  <div class="flex min-h-[calc(100vh-8rem)] items-center justify-center px-4 py-8">
    <div class="w-full max-w-sm">
      <Card>
        <CardContent class="pt-2 text-center">
          <div class="mb-4 flex items-center justify-center">
            <KidneyGeneticsLogo :size="64" variant="kidneys" :animated="false" />
          </div>
          <h1 class="mb-2 text-2xl font-semibold tracking-tight">Sign in</h1>
          <p class="text-sm text-muted-foreground">
            Sign in to curate genes or manage the database
          </p>
        </CardContent>

        <CardContent>
          <form ref="form" class="space-y-4" novalidate @submit.prevent="onSubmit">
            <FormField v-slot="{ componentField }" name="username">
              <FormItem>
                <FormLabel>Username or email</FormLabel>
                <FormControl>
                  <Input
                    v-bind="componentField"
                    type="text"
                    autocomplete="username"
                    :disabled="authStore.isLoading"
                    autofocus
                  />
                </FormControl>
                <FormMessage />
              </FormItem>
            </FormField>

            <FormField v-slot="{ componentField }" name="password">
              <FormItem>
                <div class="flex items-center justify-between">
                  <FormLabel>Password</FormLabel>
                  <RouterLink
                    to="/forgot-password"
                    class="text-sm text-primary underline-offset-4 hover:underline"
                  >
                    Forgot password?
                  </RouterLink>
                </div>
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

            <FormAlert v-if="displayError">{{ displayError }}</FormAlert>

            <Button type="submit" class="w-full" size="lg" :disabled="authStore.isLoading">
              {{ authStore.isLoading ? 'Signing in…' : 'Sign in' }}
            </Button>
          </form>

          <div v-if="oauthProviders.length > 0" class="mt-5 space-y-3">
            <div class="relative flex items-center" role="separator" aria-label="Or continue with">
              <div class="flex-1 border-t border-border" />
              <span class="px-3 text-xs uppercase tracking-wide text-muted-foreground">
                Or continue with
              </span>
              <div class="flex-1 border-t border-border" />
            </div>

            <div class="space-y-2">
              <Button
                v-for="provider in oauthProviders"
                :key="provider.id"
                as="a"
                :href="providerAuthorizeUrl(provider)"
                variant="outline"
                size="lg"
                class="w-full"
              >
                <Link2 class="size-4" aria-hidden="true" />
                Sign in with {{ provider.name }}
              </Button>
            </div>
          </div>
        </CardContent>

        <CardFooter class="justify-center">
          <RouterLink
            to="/"
            class="inline-flex items-center gap-1 text-sm text-muted-foreground hover:text-foreground"
          >
            <ArrowLeft class="size-4" aria-hidden="true" />
            Back to home
          </RouterLink>
        </CardFooter>
      </Card>

      <p class="mt-6 text-center text-sm text-muted-foreground">
        The database is public. You only need an account to curate data or administer the site.
      </p>
    </div>
  </div>
</template>
