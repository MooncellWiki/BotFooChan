<script setup lang="ts">
import { useQuery } from '@pinia/colada'
import { listSettingsQuery } from '~/client/@pinia/colada.gen'

const { data, error, isLoading, asyncStatus, refetch } = useQuery(listSettingsQuery())
const search = ref('')
const sourceFilter = ref<'all' | 'database' | 'env'>('all')

const filtered = computed(() => {
  const q = search.value.trim().toLowerCase()
  return (data.value ?? []).filter((section) => {
    if (sourceFilter.value !== 'all' && section.source !== sourceFilter.value) return false
    if (!q) return true
    return [section.title, section.key, section.description].some(s => s.toLowerCase().includes(q))
  })
})

const SOURCE_OPTIONS = [
  { label: '全部', value: 'all' as const },
  { label: '数据库', value: 'database' as const },
  { label: '.env', value: 'env' as const },
]
</script>

<template>
  <AppPage title="插件设置">
    <template #actions>
      <UInput v-model="search" placeholder="搜索…" icon="i-lucide-search" class="w-full sm:w-52">
        <template v-if="search" #trailing>
          <UButton icon="i-lucide-x" color="neutral" variant="link" size="xs" aria-label="清空" @click="search = ''" />
        </template>
      </UInput>
      <UButton
        icon="i-lucide-refresh-cw"
        color="neutral"
        variant="ghost"
        size="sm"
        aria-label="刷新"
        :loading="asyncStatus === 'loading'"
        @click="refetch()"
      />
    </template>

    <UAlert v-if="error" color="error" variant="subtle" icon="i-lucide-circle-alert" title="加载失败" :description="errorMessage(error)" />

    <div v-if="isLoading && !data" class="grid gap-4 md:grid-cols-2 xl:grid-cols-3">
      <USkeleton v-for="i in 6" :key="i" class="h-32 rounded-lg" />
    </div>

    <template v-if="data">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="inline-flex items-center rounded-md border border-default bg-elevated/50 p-0.5">
          <UButton
            v-for="opt in SOURCE_OPTIONS"
            :key="opt.value"
            :label="opt.label"
            size="xs"
            :color="sourceFilter === opt.value ? 'primary' : 'neutral'"
            :variant="sourceFilter === opt.value ? 'soft' : 'ghost'"
            @click="sourceFilter = opt.value"
          />
        </div>
        <span class="font-mono text-xs tabular-nums text-muted">{{ filtered.length }} / {{ data.length }}</span>
      </div>

      <UEmpty v-if="!filtered.length" icon="i-lucide-settings-2" title="没有匹配的配置段" />

      <div v-else class="grid gap-4 md:grid-cols-2 xl:grid-cols-3">
        <ULink v-for="section in filtered" :key="section.key" :to="`/settings/${section.key}`" class="group block">
          <UCard class="h-full transition-all hover:border-primary/40 hover:bg-elevated/45" :ui="{ body: 'flex h-full flex-col justify-between p-4 sm:p-5' }">
            <div>
              <div class="flex items-start justify-between gap-2">
                <div class="min-w-0">
                  <p class="font-semibold text-highlighted transition-colors group-hover:text-primary">
                    {{ section.title }}
                  </p>
                  <p class="mt-0.5 font-mono text-xs text-muted">
                    {{ section.key }}
                  </p>
                </div>
                <UBadge
                  :label="section.source === 'database' ? '数据库' : '.env'"
                  :color="section.source === 'database' ? 'primary' : 'warning'"
                  variant="subtle"
                  size="sm"
                  class="shrink-0"
                />
              </div>
              <p v-if="section.description" class="mt-2.5 line-clamp-2 text-sm leading-relaxed text-muted">
                {{ section.description }}
              </p>
            </div>

            <div class="mt-4 flex items-center justify-between gap-2 border-t border-default/60 pt-2.5 text-xs text-dimmed">
              <div class="flex min-w-0 items-center gap-2 truncate">
                <template v-if="section.updated_at">
                  <span class="truncate font-mono">{{ section.updated_by }}</span>
                  <span class="shrink-0 tabular-nums">{{ formatRelativeTime(section.updated_at) }}</span>
                </template>
                <span v-else-if="section.restart_fields.length">{{ section.restart_fields.length }} 项需重启</span>
              </div>
              <UIcon name="i-lucide-arrow-right" class="size-3.5 shrink-0 transition-transform group-hover:translate-x-0.5 group-hover:text-primary" />
            </div>
          </UCard>
        </ULink>
      </div>
    </template>
  </AppPage>
</template>
