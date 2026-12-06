<script setup lang="ts">
import { useQuery } from '@pinia/colada'
import { listPluginsQuery } from '~/client/@pinia/colada.gen'

const { data, error, isLoading, asyncStatus, refetch } = useQuery(listPluginsQuery())
const search = ref('')
const filterMode = ref<'all' | 'root' | 'sub' | 'active'>('all')

const shown = computed(() => {
  const q = search.value.trim().toLowerCase()
  return (data.value ?? []).filter((p) => {
    if (filterMode.value === 'root' && p.parent) return false
    if (filterMode.value === 'sub' && !p.parent) return false
    if (filterMode.value === 'active' && !p.matchers.length) return false
    if (!q) return true
    return [p.id, p.name, p.description, p.module, p.type ?? ''].some(s => s.toLowerCase().includes(q))
  })
})

const FILTER_OPTIONS = [
  { label: '全部', value: 'all' as const },
  { label: '主插件', value: 'root' as const },
  { label: '子插件', value: 'sub' as const },
  { label: '有响应器', value: 'active' as const },
]
</script>

<template>
  <AppPage title="插件">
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
    <USkeleton v-if="isLoading && !data" class="h-64 rounded-lg" />

    <template v-if="data">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="inline-flex items-center rounded-md border border-default bg-elevated/50 p-0.5">
          <UButton
            v-for="opt in FILTER_OPTIONS"
            :key="opt.value"
            :label="opt.label"
            size="xs"
            :color="filterMode === opt.value ? 'primary' : 'neutral'"
            :variant="filterMode === opt.value ? 'soft' : 'ghost'"
            @click="filterMode = opt.value"
          />
        </div>
        <span class="font-mono text-xs tabular-nums text-muted">{{ shown.length }} / {{ data.length }}</span>
      </div>

      <UEmpty v-if="!shown.length" icon="i-lucide-puzzle" title="没有匹配的插件" />

      <div v-else class="grid gap-3 lg:grid-cols-2">
        <UCard v-for="plugin in shown" :key="plugin.id" :ui="{ body: 'p-4 sm:p-4' }">
          <div class="flex items-start justify-between gap-2">
            <div class="min-w-0">
              <div class="flex flex-wrap items-center gap-1.5">
                <p class="font-medium text-highlighted">
                  {{ plugin.name }}
                </p>
                <UBadge v-if="plugin.type" :label="plugin.type" color="neutral" variant="outline" size="xs" />
                <UBadge v-if="plugin.parent" label="子插件" color="info" variant="subtle" size="xs" />
                <a
                  v-if="plugin.homepage && safeUrl(plugin.homepage)"
                  :href="safeUrl(plugin.homepage)"
                  target="_blank"
                  rel="noopener noreferrer"
                  class="text-dimmed transition-colors hover:text-primary"
                  aria-label="主页"
                >
                  <UIcon name="i-lucide-external-link" class="size-3.5" />
                </a>
              </div>
              <p class="mt-0.5 truncate font-mono text-xs text-muted" :title="plugin.module">
                {{ plugin.id }}
              </p>
            </div>
            <UBadge
              :label="`${plugin.matchers.length}`"
              :color="plugin.matchers.length ? 'primary' : 'neutral'"
              variant="subtle"
              size="sm"
              class="shrink-0 font-mono tabular-nums"
            />
          </div>

          <p v-if="plugin.description" class="mt-2 text-sm leading-relaxed text-muted">
            {{ plugin.description }}
          </p>

          <UCollapsible v-if="plugin.usage || plugin.matchers.length" class="mt-3 border-t border-default/60 pt-2">
            <UButton
              label="详情"
              size="xs"
              color="neutral"
              variant="ghost"
              trailing-icon="i-lucide-chevron-down"
            />
            <template #content>
              <div class="mt-2 grid gap-2.5">
                <pre
                  v-if="plugin.usage"
                  class="max-h-56 overflow-auto rounded-md border border-default bg-elevated/50 p-2.5 text-xs whitespace-pre-wrap [overflow-wrap:anywhere]"
                >{{ plugin.usage }}</pre>
                <ul v-if="plugin.matchers.length" class="grid gap-1.5 text-xs">
                  <li
                    v-for="(m, i) in plugin.matchers"
                    :key="i"
                    class="flex flex-wrap items-center gap-1.5 rounded bg-elevated/40 px-2 py-1 font-mono [overflow-wrap:anywhere]"
                  >
                    <UBadge :label="m.type || 'any'" color="neutral" variant="outline" size="xs" />
                    <span class="tabular-nums text-muted">P{{ m.priority }}</span>
                    <UBadge v-if="m.block" label="阻断" color="warning" variant="subtle" size="xs" />
                    <span v-if="m.rules.length" class="text-dimmed">{{ m.rules.join(', ') }}</span>
                  </li>
                </ul>
              </div>
            </template>
          </UCollapsible>
        </UCard>
      </div>
    </template>
  </AppPage>
</template>
