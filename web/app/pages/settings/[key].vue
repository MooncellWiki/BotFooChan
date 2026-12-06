<script setup lang="ts">
import { useQuery } from '@pinia/colada'
import { putSettings } from '~/client'
import { getSettingsHistoryQuery, getSettingsQuery } from '~/client/@pinia/colada.gen'
import type { JsonSchema } from '~/utils/schema'

const route = useRoute()
const key = computed(() => String(route.params.key))
const toast = useToast()

const { data, error, isLoading, refetch } = useQuery(() => getSettingsQuery({ path: { key: key.value } }))
const historyQuery = useQuery(() => getSettingsHistoryQuery({ path: { key: key.value }, query: { limit: 30 } }))

const draft = ref<Record<string, unknown>>({})
const jsonText = ref('')
const errors = ref<Record<string, string>>({})
const saving = ref(false)
const activeTab = ref<string>('0')

function reset() {
  if (!data.value) return
  draft.value = structuredClone(toRaw(data.value.value))
  jsonText.value = JSON.stringify(data.value.value, null, 2)
  errors.value = {}
}
watch(data, reset, { immediate: true })

const dirty = computed(() => Boolean(data.value && JSON.stringify(draft.value) !== JSON.stringify(data.value.value)))
const jsonDirty = computed(() => Boolean(data.value && jsonText.value !== JSON.stringify(data.value.value, null, 2)))
const schema = computed(() => data.value?.json_schema as JsonSchema | undefined)

async function save(body: Record<string, unknown>) {
  if (!data.value?.editable || saving.value) return
  saving.value = true
  const before = data.value.value ?? {}
  const { error: saveError } = await putSettings({ path: { key: key.value }, body })
  saving.value = false
  if (saveError) {
    errors.value = fieldErrors(saveError)
    toast.add({ title: '保存失败', description: errorMessage(saveError), color: 'error', icon: 'i-lucide-circle-alert' })
    return
  }
  const restart = (data.value.restart_fields ?? []).filter(f => JSON.stringify(before[f]) !== JSON.stringify(body[f]))
  toast.add({
    title: '已保存，立即生效',
    description: restart.length ? `${restart.join('、')} 需要重启后才生效` : undefined,
    color: restart.length ? 'warning' : 'success',
    icon: 'i-lucide-circle-check',
  })
  await Promise.all([refetch(), historyQuery.refetch()])
}

function saveJson() {
  try {
    const body = JSON.parse(jsonText.value)
    if (!isPlainObject(body)) throw new Error('要是一个 JSON 对象')
    save(body)
  }
  catch (e) {
    toast.add({ title: 'JSON 有误', description: errorMessage(e), color: 'error' })
  }
}

function formatJson() {
  try {
    const body = JSON.parse(jsonText.value)
    jsonText.value = JSON.stringify(body, null, 2)
  }
  catch (e) {
    toast.add({ title: 'JSON 有误', description: errorMessage(e), color: 'error' })
  }
}

function brief(value: unknown): string {
  const text = typeof value === 'string' ? value : JSON.stringify(value)
  return text === undefined ? '—' : text.length > 120 ? `${text.slice(0, 120)}…` : text
}

const tabs = computed(() => [
  { label: '表单', slot: 'form' as const, icon: 'i-lucide-list' },
  { label: 'JSON', slot: 'json' as const, icon: 'i-lucide-braces' },
  { label: '修改历史', slot: 'history' as const, icon: 'i-lucide-history', badge: historyQuery.data.value?.length || undefined },
])
</script>

<template>
  <AppPage
    :title="data ? data.title : '设置'"
    :description="data?.description"
    back-to="/settings"
    :badge="dirty || jsonDirty ? '未保存' : undefined"
    badge-color="warning"
  >
    <UAlert v-if="error" color="error" variant="subtle" icon="i-lucide-circle-alert" title="加载失败" :description="errorMessage(error)" />
    <USkeleton v-if="isLoading && !data" class="h-96 rounded-lg" />

    <template v-if="data && schema">
      <UAlert
        v-if="!data.editable"
        color="warning"
        variant="subtle"
        icon="i-lucide-triangle-alert"
        title="只读"
        description="当前从 .env 加载，未连接数据库配置，暂不可修改。"
      />

      <div class="flex flex-wrap items-center gap-2.5 text-xs text-muted">
        <code class="rounded bg-elevated px-1.5 py-0.5 font-mono text-highlighted">{{ data.key }}</code>
        <UBadge
          :label="data.source === 'database' ? '数据库' : '.env'"
          :color="data.source === 'database' ? 'primary' : 'warning'"
          variant="subtle"
          size="xs"
        />
        <span v-if="data.updated_at" class="font-mono tabular-nums">
          {{ data.updated_by }} {{ formatDateTime(data.updated_at) }}
        </span>
      </div>

      <UTabs v-model="activeTab" :items="tabs" variant="link" class="w-full">
        <template #form>
          <UCard class="mt-2">
            <div @keydown.meta.s.prevent="dirty && save(draft)" @keydown.ctrl.s.prevent="dirty && save(draft)">
              <SchemaForm v-model="draft" :schema="schema" :errors="errors" :disabled="!data.editable" />
            </div>
            <template #footer>
              <div class="flex justify-end gap-2">
                <UButton label="还原" color="neutral" variant="ghost" :disabled="!dirty" @click="reset" />
                <UButton label="保存" icon="i-lucide-save" :loading="saving" :disabled="!dirty || !data.editable" @click="save(draft)" />
              </div>
            </template>
          </UCard>
        </template>

        <template #json>
          <UCard class="mt-2">
            <div class="mb-2 flex justify-end">
              <UButton label="格式化" icon="i-lucide-wand-sparkles" size="xs" color="neutral" variant="ghost" @click="formatJson" />
            </div>
            <UTextarea
              v-model="jsonText"
              :disabled="!data.editable"
              autoresize
              :rows="16"
              class="w-full font-mono text-xs"
              @keydown.meta.s.prevent="saveJson"
              @keydown.ctrl.s.prevent="saveJson"
            />
            <template #footer>
              <div class="flex justify-end gap-2">
                <UButton label="还原" color="neutral" variant="ghost" :disabled="!jsonDirty" @click="reset" />
                <UButton label="保存 JSON" icon="i-lucide-save" :loading="saving" :disabled="!data.editable || !jsonDirty" @click="saveJson" />
              </div>
            </template>
          </UCard>
        </template>

        <template #history>
          <UCard class="mt-2">
            <USkeleton v-if="historyQuery.isLoading.value && !historyQuery.data.value" class="h-32 rounded-md" />
            <UEmpty
              v-else-if="!historyQuery.data.value?.length"
              icon="i-lucide-history"
              title="暂无修改历史"
            />
            <ul v-else class="divide-y divide-default">
              <li v-for="entry in historyQuery.data.value" :key="entry.id" class="py-3 first:pt-0 last:pb-0">
                <div class="flex flex-wrap items-center justify-between gap-2 text-xs text-muted">
                  <div class="flex items-center gap-2">
                    <span class="font-mono font-medium text-highlighted">{{ entry.actor }}</span>
                    <UBadge :label="entry.action" color="neutral" variant="subtle" size="xs" />
                  </div>
                  <span class="font-mono tabular-nums">{{ formatDateTime(entry.at) }}</span>
                </div>
                <ul class="mt-2 grid gap-1 text-xs">
                  <li v-for="(pair, path) in entry.changes" :key="path" class="rounded bg-elevated/45 px-2.5 py-1.5 break-all">
                    <span class="font-mono font-medium text-highlighted">{{ path }}</span>：
                    <span class="font-mono text-error line-through">{{ brief(pair[0]) }}</span>
                    <span class="mx-1 text-dimmed">→</span>
                    <span class="font-mono text-success">{{ brief(pair[1]) }}</span>
                  </li>
                </ul>
              </li>
            </ul>
          </UCard>
        </template>
      </UTabs>
    </template>
  </AppPage>
</template>
