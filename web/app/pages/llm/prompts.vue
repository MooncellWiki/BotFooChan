<script setup lang="ts">
import { useQuery } from '@pinia/colada'
import type { HistoryEntry, Prompt } from '~/client'
import { getSettingsHistory, putPrompt } from '~/client'
import { listPromptsQuery } from '~/client/@pinia/colada.gen'

const { data, error, isLoading, asyncStatus, refetch } = useQuery(listPromptsQuery())
const { run } = useAction()
const toast = useToast()

const drafts = reactive<Record<string, string>>({})
watch(data, (prompts) => {
  for (const p of prompts ?? []) drafts[p.id] = p.value
}, { immediate: true })

const saving = ref<string | null>(null)
async function save(prompt: Prompt) {
  if (drafts[prompt.id] === prompt.value || saving.value === prompt.id) return
  saving.value = prompt.id
  const result = await run(() => putPrompt({
    path: { section: prompt.section, field: prompt.field },
    body: { value: drafts[prompt.id] ?? '' },
    throwOnError: true,
  }), '已保存')
  saving.value = null
  if (result) {
    await refetch()
    if (history[prompt.id]) await loadHistory(prompt)
  }
}

const history = reactive<Record<string, HistoryEntry[]>>({})
const loadingHistory = reactive<Record<string, boolean>>({})
async function loadHistory(prompt: Prompt) {
  loadingHistory[prompt.id] = true
  const result = await run(() => getSettingsHistory({
    path: { key: prompt.section },
    query: { path: prompt.field },
    throwOnError: true,
  }))
  loadingHistory[prompt.id] = false
  if (result) history[prompt.id] = result.data
}

function versionOf(entry: HistoryEntry, field: string): string | undefined {
  const change = entry.changes[field]
  return change ? String(change[1] ?? '') : undefined
}

function applyVersion(prompt: Prompt, entry: HistoryEntry) {
  const v = versionOf(entry, prompt.field)
  if (v === undefined) return
  drafts[prompt.id] = v
  toast.add({
    title: '已载入该版本',
    color: 'info',
    icon: 'i-lucide-rotate-ccw',
  })
}
</script>

<template>
  <AppPage title="提示词">
    <template #actions>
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
    <USkeleton v-if="isLoading && !data" class="h-56 rounded-lg" />
    <UEmpty v-if="data && !data.length" title="暂无可编辑的提示词" icon="i-lucide-message-square-text" />

    <UCard v-for="prompt in data" :key="prompt.id">
      <template #header>
        <div class="flex flex-wrap items-start justify-between gap-2">
          <div class="min-w-0">
            <div class="flex flex-wrap items-center gap-2">
              <h2 class="font-semibold text-highlighted">
                {{ prompt.section_title }}
              </h2>
              <code class="font-mono text-xs text-muted">{{ prompt.id }}</code>
              <UBadge
                v-if="drafts[prompt.id] !== prompt.value"
                label="未保存"
                color="warning"
                variant="subtle"
                size="xs"
              />
            </div>
            <p v-if="prompt.description" class="mt-0.5 text-xs text-muted">
              {{ prompt.description }}
            </p>
          </div>
          <span v-if="prompt.updated_at" class="shrink-0 font-mono text-xs tabular-nums text-dimmed">
            {{ formatDateTime(prompt.updated_at) }}
          </span>
        </div>
      </template>

      <UTextarea
        v-model="drafts[prompt.id]"
        autoresize
        :rows="6"
        :maxrows="24"
        class="w-full"
        placeholder="（空）"
        @keydown.meta.s.prevent="save(prompt)"
        @keydown.ctrl.s.prevent="save(prompt)"
      />

      <div class="mt-3 flex flex-wrap items-center justify-between gap-2">
        <span class="font-mono text-xs tabular-nums text-dimmed">
          {{ (drafts[prompt.id] ?? '').length }} 字
        </span>
        <div class="flex gap-2">
          <UButton
            label="还原"
            color="neutral"
            variant="ghost"
            size="sm"
            :disabled="drafts[prompt.id] === prompt.value"
            @click="drafts[prompt.id] = prompt.value"
          />
          <UButton
            label="保存"
            icon="i-lucide-save"
            size="sm"
            :loading="saving === prompt.id"
            :disabled="drafts[prompt.id] === prompt.value"
            @click="save(prompt)"
          />
        </div>
      </div>

      <UCollapsible
        class="mt-4 border-t border-default/60 pt-3"
        @update:open="(open: boolean) => open && !history[prompt.id] && loadHistory(prompt)"
      >
        <UButton
          label="修改历史"
          icon="i-lucide-history"
          color="neutral"
          variant="ghost"
          size="xs"
          trailing-icon="i-lucide-chevron-down"
        />
        <template #content>
          <div class="mt-2.5 grid gap-2">
            <USkeleton v-if="loadingHistory[prompt.id] && !history[prompt.id]" class="h-20 rounded-md" />
            <p v-else-if="history[prompt.id] && !history[prompt.id]!.length" class="py-2 text-xs text-muted">
              暂无历史
            </p>
            <div v-for="entry in history[prompt.id]" :key="entry.id" class="rounded-md border border-default bg-elevated/30 p-3">
              <div class="flex flex-wrap items-center justify-between gap-2 text-xs text-muted">
                <div class="flex flex-wrap items-center gap-x-3 gap-y-0.5">
                  <span class="font-mono tabular-nums">{{ formatDateTime(entry.at) }}</span>
                  <span class="font-mono">{{ entry.actor }}</span>
                  <span class="font-mono tabular-nums text-dimmed">{{ (versionOf(entry, prompt.field) ?? '').length }} 字</span>
                </div>
                <UButton
                  label="载入"
                  icon="i-lucide-rotate-ccw"
                  size="xs"
                  color="neutral"
                  variant="outline"
                  @click="applyVersion(prompt, entry)"
                />
              </div>
              <pre class="mt-2 max-h-48 overflow-auto rounded bg-default/70 p-2.5 text-xs whitespace-pre-wrap">{{ versionOf(entry, prompt.field) || '（空）' }}</pre>
            </div>
          </div>
        </template>
      </UCollapsible>
    </UCard>
  </AppPage>
</template>
