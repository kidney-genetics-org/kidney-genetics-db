<script setup lang="ts">
import { computed } from 'vue'
import { useRouter } from 'vue-router'
import { useAuthStore } from '@/stores/auth'
import { useReviewsStore } from '@/stores/reviews'
import {
  DropdownMenu,
  DropdownMenuTrigger,
  DropdownMenuContent,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuItem
} from '@/components/ui/dropdown-menu'
import { Avatar, AvatarFallback } from '@/components/ui/avatar'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import {
  CircleUser,
  ClipboardCheck,
  ShieldEllipsis,
  LogOut,
  ChevronDown,
  ListChecks,
  MessageSquareWarning
} from 'lucide-vue-next'

const authStore = useAuthStore()
const reviewsStore = useReviewsStore()
const router = useRouter()

const userInitials = computed(() => authStore.user?.username?.charAt(0).toUpperCase() ?? 'U')

const goToProfile = () => {
  router.push('/profile')
}

const goToAdminPanel = () => {
  router.push('/admin')
}

const goToStaging = () => {
  router.push('/admin/staging')
}

const handleLogout = async () => {
  await authStore.logout()
}
</script>

<template>
  <DropdownMenu>
    <DropdownMenuTrigger as-child>
      <Button variant="ghost" class="flex items-center gap-2">
        <Avatar class="size-8">
          <AvatarFallback>{{ userInitials }}</AvatarFallback>
        </Avatar>
        <span
          class="hidden max-w-32 truncate text-sm font-medium sm:inline"
          :title="authStore.user?.username"
        >
          {{ authStore.user?.username }}
        </span>
        <ChevronDown class="size-4 text-muted-foreground" />
      </Button>
    </DropdownMenuTrigger>
    <DropdownMenuContent align="end" class="w-56">
      <DropdownMenuLabel class="font-normal">
        <div class="flex flex-col space-y-1">
          <p class="text-sm font-medium leading-none">{{ authStore.user?.username }}</p>
          <p class="text-xs leading-none text-muted-foreground">{{ authStore.user?.email }}</p>
        </div>
      </DropdownMenuLabel>
      <div class="px-2 py-1">
        <!-- Roles carry no status meaning: neutral chip (DESIGN.md One Meaning Rule) -->
        <Badge variant="secondary" class="text-xs">{{ authStore.userRole }}</Badge>
      </div>
      <DropdownMenuSeparator />
      <DropdownMenuItem @click="goToProfile">
        <CircleUser class="mr-2 size-4" />
        My Profile
      </DropdownMenuItem>
      <DropdownMenuItem v-if="authStore.canReview" @click="router.push('/reviews')">
        <ClipboardCheck class="mr-2 size-4" />
        <span>My Reviews</span>
        <span
          v-if="reviewsStore.openCount > 0"
          class="ml-auto rounded-md border border-info/30 bg-info-subtle px-1.5 text-xs font-medium text-info tabular-nums"
        >
          {{ reviewsStore.openCount }}
        </span>
      </DropdownMenuItem>
      <DropdownMenuItem v-if="authStore.isCurator" @click="router.push('/curation/reports')">
        <MessageSquareWarning class="mr-2 size-4" />
        Curation Reports
      </DropdownMenuItem>
      <DropdownMenuItem v-if="authStore.isCurator && !authStore.isAdmin" @click="goToStaging">
        <ListChecks class="mr-2 size-4" />
        Gene Staging
      </DropdownMenuItem>
      <DropdownMenuItem v-if="authStore.isAdmin" @click="goToAdminPanel">
        <ShieldEllipsis class="mr-2 size-4" />
        Admin Panel
      </DropdownMenuItem>
      <DropdownMenuSeparator />
      <DropdownMenuItem @click="handleLogout">
        <LogOut class="mr-2 size-4" />
        Logout
      </DropdownMenuItem>
    </DropdownMenuContent>
  </DropdownMenu>
</template>
