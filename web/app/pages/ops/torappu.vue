<script setup lang="ts">
import { useQuery } from '@pinia/colada'
import type { RelaunchResult } from '~/client'
import { relaunchTorappu } from '~/client'
import { listTorappuVersionsQuery } from '~/client/@pinia/colada.gen'

const { data, error, isLoading, asyncStatus, refetch } = useQuery(listTorappuVersionsQuery({ query: { limit: 50 } }))
const { run, pending } = useAction()
const { copy } = useCopy()

const target = ref<number>()
const prev = ref<number>()
const include = ref('')
const exclude = ref('')
const result = ref<RelaunchResult | null>(null)

const items = computed(() => (data.value ?? []).map(v => ({ label: `${v.res_version}（${v.client_version}）`, value: v.id })))
const targetLabel = computed(() => items.value.find(i => i.value === target.value)?.label ?? '未选择')
const prevLabel = computed(() => items.value.find(i => i.value === prev.value)?.label ?? '未选择')
const sameVersion = computed(() => target.value !== undefined && target.value === prev.value)
const canLaunch = computed(() => target.value !== undefined && prev.value !== undefined && !sameVersion.value)

watch(data, (versions) => {
  if (!versions?.length || target.value !== undefined) return
  target.value = versions[0]!.id
  prev.value = versions[1]?.id
}, { immediate: true })

watch(target, (id) => {
  // 换了目标版本就默认对比它的上一版
  const versions = data.value ?? []
  const index = versions.findIndex(v => v.id === id)
  if (index >= 0) prev.value = versions[index + 1]?.id
})

async function launch() {
  if (!canLaunch.value) return
  const response = await run(() => relaunchTorappu({
    body: { version_id: target.value!, prev_version_id: prev.value!, include: include.value.trim() || null, exclude: exclude.value.trim() || null },
    throwOnError: true,
  }), '已发起重跑')
  if (response) result.value = response.data
}
</script>

<template>
  <AppPage title="Torappu 重跑">
    <template #actions>
      <UButton
        icon="i-lucide-refresh-cw"
        color="neutral"
        variant="ghost"
        size="sm"
        aria-label="刷新版本列表"
        :loading="asyncStatus === 'loading'"
        @click="refetch()"
      />
    </template>

    <UAlert v-if="error" color="error" variant="subtle" icon="i-lucide-circle-alert" title="加载版本列表失败" :description="errorMessage(error)" />
    <USkeleton v-if="isLoading && !data" class="h-56 rounded-lg" />

    <UCard v-if="data">
      <div class="mb-5 flex flex-wrap items-center gap-2 rounded-lg border border-default bg-elevated/45 px-3.5 py-2.5 text-xs">
        <span class="text-muted">差异对比：</span>
        <code class="rounded bg-default px-2 py-0.5 font-mono text-highlighted">{{ prevLabel }}</code>
        <UIcon name="i-lucide-arrow-right" class="size-3.5 text-primary" />
        <code class="rounded bg-primary/10 px-2 py-0.5 font-mono font-medium text-primary">{{ targetLabel }}</code>
      </div>

      <UAlert
        v-if="sameVersion"
        class="mb-4"
        color="warning"
        variant="subtle"
        icon="i-lucide-triangle-alert"
        title="目标版本与上一版本不能相同"
      />

      <div class="grid gap-4 md:grid-cols-2">
        <UFormField label="目标版本" required>
          <USelectMenu v-model="target" :items="items" value-key="value" placeholder="选择版本" class="w-full" />
        </UFormField>
        <UFormField label="上一版本" required>
          <USelectMenu v-model="prev" :items="items" value-key="value" placeholder="选择版本" class="w-full" />
        </UFormField>
        <UFormField label="包含路径">
          <UInput v-model="include" placeholder="--include" class="w-full font-mono" />
        </UFormField>
        <UFormField label="排除路径">
          <UInput v-model="exclude" placeholder="--exclude" class="w-full font-mono" />
        </UFormField>
      </div>

      <template #footer>
        <div class="flex justify-end">
          <ConfirmButton
            label="发起重跑"
            icon="i-lucide-rocket"
            confirm-label="确认发起"
            color="primary"
            variant="solid"
            size="md"
            :loading="pending"
            :disabled="!canLaunch"
            :message="`对 ${prevLabel} → ${targetLabel} 发起重跑？`"
            @confirm="launch"
          />
        </div>
      </template>
    </UCard>

    <UCard v-if="result">
      <template #header>
        <div class="flex items-center justify-between gap-2">
          <div class="flex items-center gap-2">
            <UIcon name="i-lucide-container" class="size-4 text-success" />
            <h2 class="font-semibold text-highlighted">
              已启动重跑容器
            </h2>
          </div>
          <UBadge :label="result.status || 'started'" color="success" variant="subtle" />
        </div>
      </template>
      <div class="flex flex-wrap items-center justify-between gap-2 text-sm">
        <div class="flex items-center gap-2">
          <span class="text-muted">容器名：</span>
          <code class="rounded bg-elevated px-2 py-0.5 font-mono text-xs text-highlighted">{{ result.container_name }}</code>
        </div>
        <UButton
          v-if="result.container_name"
          label="复制容器名"
          icon="i-lucide-copy"
          size="xs"
          color="neutral"
          variant="ghost"
          @click="copy(result.container_name, '已复制容器名')"
        />
      </div>
      <UCollapsible v-if="Object.keys(result.raw ?? {}).length" class="mt-3 border-t border-default/60 pt-2">
        <UButton label="查看完整返回" size="xs" color="neutral" variant="ghost" trailing-icon="i-lucide-chevron-down" />
        <template #content>
          <pre class="mt-2 max-h-64 overflow-auto rounded-md border border-default bg-elevated/50 p-2.5 text-xs whitespace-pre-wrap">{{ JSON.stringify(result.raw, null, 2) }}</pre>
        </template>
      </UCollapsible>
    </UCard>
  </AppPage>
</template>
