<script setup lang="ts">
import type { BadgeProps } from '@nuxt/ui'

const props = withDefaults(defineProps<{
  title: string
  description?: string
  backTo?: string
  badge?: string
  badgeColor?: BadgeProps['color']
  fluid?: boolean
}>(), {
  description: undefined,
  backTo: undefined,
  badge: undefined,
  badgeColor: 'neutral',
  fluid: false,
})

const route = useRoute()
const panelId = computed(() => route.path.replace(/^\/+|\/+$/g, '').replace(/\W+/g, '-') || 'home')

useHead({
  title: () => `${props.title} - BotFooChan`,
})
</script>

<template>
  <!-- Keep content at its natural height; the panel body owns vertical scrolling. -->
  <UDashboardPanel
    :id="panelId"
    :ui="{
      body: 'min-h-0 p-4 sm:p-6',
    }"
  >
    <template #header>
      <UDashboardNavbar
        :ui="{
          root: 'h-auto min-h-(--ui-header-height) flex-wrap gap-y-2 border-b border-default/60 bg-default/80 py-2 backdrop-blur',
          right: 'max-w-full flex-wrap gap-2',
        }"
      >
        <template #leading>
          <UDashboardSidebarCollapse />
          <UButton
            v-if="backTo"
            :to="backTo"
            icon="i-lucide-arrow-left"
            color="neutral"
            variant="ghost"
            size="sm"
            aria-label="返回"
          />
        </template>

        <template #title>
          <div class="flex min-w-0 items-center gap-2">
            <span class="truncate font-semibold tracking-tight text-highlighted">{{ title }}</span>
            <UBadge v-if="badge" :label="badge" :color="badgeColor" variant="subtle" size="sm" />
          </div>
        </template>

        <template #right>
          <slot name="actions" />
        </template>
      </UDashboardNavbar>
    </template>

    <template #body>
      <div
        class="flex w-full min-w-0 flex-col gap-5 [&>*]:min-w-0 [&>*]:max-w-full [&>*]:shrink-0"
        :class="fluid ? '' : 'mx-auto max-w-7xl'"
      >
        <p v-if="description" class="-mt-1 text-sm leading-relaxed text-muted">
          {{ description }}
        </p>
        <slot />
      </div>
    </template>
  </UDashboardPanel>
</template>
