<script setup lang="ts">
import type { TableColumn } from '@nuxt/ui'
import { useQuery } from '@pinia/colada'
import type { ModelOut, ModelTestResult, ProviderIn, ProviderOut } from '~/client'
import { deleteModel, deleteProvider, listRemoteModels, putModel, putProvider, testModel } from '~/client'
import { getLlmQuery } from '~/client/@pinia/colada.gen'

const { data, error, isLoading, asyncStatus, refetch } = useQuery(getLlmQuery())
const { run, pending } = useAction()
const toast = useToast()

const search = ref('')
const filteredProviders = computed(() => {
  const q = search.value.trim().toLowerCase()
  const list = data.value?.providers ?? []
  if (!q) return list
  return list.filter(p => [p.name, p.base_url, p.api_type ?? ''].some(s => s.toLowerCase().includes(q)))
})
const filteredModels = computed(() => {
  const q = search.value.trim().toLowerCase()
  const list = data.value?.models ?? []
  if (!q) return list
  return list.filter(m =>
    [m.alias, m.provider, m.name, m.resolved_api_type ?? '', ...m.routes].some(s => s.toLowerCase().includes(q)),
  )
})

const AUTO = '__auto__'
const apiTypeItems = computed(() => [
  { label: '自动', value: AUTO },
  ...(data.value?.api_types ?? []).map(v => ({ label: v, value: v })),
])
const visionItems = [
  { label: '自动判断', value: AUTO },
  { label: '支持看图', value: 'true' },
  { label: '不支持', value: 'false' },
]
const fromVision = (v: boolean | null | undefined) => (v === null || v === undefined ? AUTO : String(v))
const toVision = (v: string) => (v === AUTO ? null : v === 'true')
type ApiType = NonNullable<ProviderIn['api_type']>
const toApiType = (v: string) => (v === AUTO ? null : (v as ApiType))

// ---------- 服务商 ----------
const providerOpen = ref(false)
const providerEditing = ref(false)
const providerMasked = ref<string | null>(null)
const providerForm = ref({ name: '', base_url: '', api_key: '', api_type: AUTO, vision: AUTO, proxy: '' })

function openProvider(provider?: ProviderOut) {
  providerEditing.value = Boolean(provider)
  providerMasked.value = provider?.api_key ?? null
  providerForm.value = {
    name: provider?.name ?? '',
    base_url: provider?.base_url ?? '',
    api_key: '',
    api_type: provider?.api_type ?? AUTO,
    vision: fromVision(provider?.vision),
    proxy: provider?.proxy ?? '',
  }
  providerOpen.value = true
}

async function saveProvider() {
  if (!providerForm.value.name.trim() || !providerForm.value.base_url.trim()) return
  const result = await run(() => putProvider({
    path: { name: providerForm.value.name.trim() },
    body: {
      base_url: providerForm.value.base_url.trim(),
      api_key: providerForm.value.api_key || providerMasked.value,
      api_type: toApiType(providerForm.value.api_type),
      vision: toVision(providerForm.value.vision),
      proxy: providerForm.value.proxy.trim() || null,
    },
    throwOnError: true,
  }), '服务商已保存')
  if (result) {
    providerOpen.value = false
    await refetch()
  }
}

async function removeProvider(name: string) {
  if (await run(() => deleteProvider({ path: { name }, throwOnError: true }), `已删除服务商 ${name}`)) await refetch()
}

// ---------- 模型 ----------
const modelOpen = ref(false)
const modelEditing = ref(false)
const modelForm = ref({ alias: '', provider: '', name: '', api_type: AUTO, vision: AUTO })
const remoteModels = ref<string[]>([])
const fetchingRemote = ref(false)

function openModel(model?: ModelOut) {
  modelEditing.value = Boolean(model)
  remoteModels.value = []
  modelForm.value = {
    alias: model?.alias ?? '',
    provider: model?.provider ?? data.value?.providers[0]?.name ?? '',
    name: model?.name ?? '',
    api_type: model?.api_type ?? AUTO,
    vision: fromVision(model?.vision),
  }
  modelOpen.value = true
}

async function fetchRemote() {
  fetchingRemote.value = true
  const result = await run(() => listRemoteModels({ path: { name: modelForm.value.provider }, throwOnError: true }))
  fetchingRemote.value = false
  if (!result) return
  if (result.data.error) {
    toast.add({ title: '拉取失败', description: result.data.error, color: 'error' })
    return
  }
  remoteModels.value = result.data.models ?? []
  if (remoteModels.value.length) {
    toast.add({ title: `已拉取 ${remoteModels.value.length} 个模型`, color: 'success', icon: 'i-lucide-check', duration: 2000 })
  }
}

async function saveModel() {
  if (!modelForm.value.alias.trim() || !modelForm.value.provider || !modelForm.value.name.trim()) return
  const result = await run(() => putModel({
    path: { alias: modelForm.value.alias.trim() },
    body: {
      provider: modelForm.value.provider,
      name: modelForm.value.name.trim(),
      api_type: toApiType(modelForm.value.api_type),
      vision: toVision(modelForm.value.vision),
    },
    throwOnError: true,
  }), '模型已保存')
  if (result) {
    modelOpen.value = false
    await refetch()
  }
}

async function removeModel(alias: string) {
  if (await run(() => deleteModel({ path: { alias }, throwOnError: true }), `已删除模型 ${alias}`)) await refetch()
}

const testing = ref<string | null>(null)
const testResults = reactive<Record<string, ModelTestResult>>({})

async function test(alias: string) {
  testing.value = alias
  const result = await run(() => testModel({ path: { alias }, throwOnError: true }))
  testing.value = null
  if (!result) return
  const r = result.data
  testResults[alias] = r
  toast.add(r.ok
    ? { title: `${alias} 正常（${r.latency_ms} ms）`, description: r.output, color: 'success', icon: 'i-lucide-circle-check' }
    : { title: `${alias} 调用失败`, description: r.error, color: 'error', icon: 'i-lucide-circle-alert', duration: 10000 })
}

const providerColumns: TableColumn<ProviderOut>[] = [
  { accessorKey: 'name', header: '名称' },
  { accessorKey: 'base_url', header: '地址' },
  { accessorKey: 'api_key', header: 'API Key' },
  { accessorKey: 'api_type', header: '协议' },
  { accessorKey: 'models', header: '模型' },
  { id: 'actions', header: '' },
]
const modelColumns: TableColumn<ModelOut>[] = [
  { accessorKey: 'alias', header: '别名' },
  { accessorKey: 'provider', header: '服务商' },
  { accessorKey: 'name', header: '模型名' },
  { accessorKey: 'resolved_api_type', header: '协议' },
  { accessorKey: 'supports_vision', header: '看图' },
  { accessorKey: 'routes', header: '在用的功能' },
  { id: 'actions', header: '' },
]
</script>

<template>
  <AppPage title="模型">
    <template #actions>
      <UInput
        v-model="search"
        placeholder="搜索…"
        icon="i-lucide-search"
        class="w-full sm:w-60"
      >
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
      <UCard :ui="{ body: 'p-0 sm:p-0' }">
        <template #header>
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex items-center gap-2">
              <UIcon name="i-lucide-server" class="size-4 text-primary" />
              <h2 class="font-semibold text-highlighted">
                服务商
              </h2>
              <UBadge :label="`${data.providers.length}`" color="neutral" variant="subtle" size="sm" />
            </div>
            <UButton label="添加服务商" icon="i-lucide-plus" size="sm" @click="openProvider()" />
          </div>
        </template>
        <UTable :data="filteredProviders" :columns="providerColumns" :empty="search ? '没有匹配的服务商' : '还没有服务商'">
          <template #name-cell="{ row }">
            <span class="font-medium text-highlighted">{{ row.original.name }}</span>
          </template>
          <template #base_url-cell="{ row }">
            <div class="flex flex-wrap items-center gap-1.5">
              <code class="text-xs text-muted">{{ row.original.base_url }}</code>
              <UTooltip v-if="row.original.proxy" :text="`代理：${row.original.proxy}`">
                <UBadge label="代理" icon="i-lucide-globe" color="info" variant="subtle" size="sm" />
              </UTooltip>
            </div>
          </template>
          <template #api_key-cell="{ row }">
            <UBadge v-if="row.original.api_key" label="已设置" icon="i-lucide-key-round" color="success" variant="subtle" size="sm" />
            <UBadge v-else label="未设置" icon="i-lucide-triangle-alert" color="error" variant="subtle" size="sm" />
          </template>
          <template #api_type-cell="{ row }">
            <UBadge :label="row.original.api_type ?? '自动'" color="neutral" variant="outline" size="sm" />
          </template>
          <template #models-cell="{ row }">
            <span class="font-mono text-xs tabular-nums text-muted">{{ row.original.models.length }} 个</span>
          </template>
          <template #actions-cell="{ row }">
            <div class="flex justify-end gap-1">
              <UTooltip text="编辑服务商">
                <UButton icon="i-lucide-pencil" color="neutral" variant="ghost" size="sm" aria-label="编辑" @click="openProvider(row.original)" />
              </UTooltip>
              <ConfirmButton
                :message="row.original.models.length ? `服务商 ${row.original.name} 正被 ${row.original.models.join('、')} 使用，需先解除引用` : `删除服务商 ${row.original.name}？`"
                :disabled="Boolean(row.original.models.length)"
                :tooltip="row.original.models.length ? '还有模型正在使用该服务商' : '删除服务商'"
                @confirm="removeProvider(row.original.name)"
              />
            </div>
          </template>
        </UTable>
      </UCard>

      <UCard :ui="{ body: 'p-0 sm:p-0' }">
        <template #header>
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex items-center gap-2">
              <UIcon name="i-lucide-brain-circuit" class="size-4 text-primary" />
              <h2 class="font-semibold text-highlighted">
                模型
              </h2>
              <UBadge :label="`${data.models.length}`" color="neutral" variant="subtle" size="sm" />
            </div>
            <UButton label="添加模型" icon="i-lucide-plus" size="sm" :disabled="!data.providers.length" @click="openModel()" />
          </div>
        </template>
        <UTable :data="filteredModels" :columns="modelColumns" :empty="search ? '没有匹配的模型' : '还没有模型'">
          <template #alias-cell="{ row }">
            <div class="flex flex-wrap items-center gap-1.5">
              <span class="font-medium text-highlighted">{{ row.original.alias }}</span>
              <UTooltip
                v-if="testResults[row.original.alias]"
                :text="testResults[row.original.alias]!.ok ? testResults[row.original.alias]!.output : testResults[row.original.alias]!.error"
              >
                <UBadge
                  :label="testResults[row.original.alias]!.ok ? `${testResults[row.original.alias]!.latency_ms}ms` : '不通'"
                  :icon="testResults[row.original.alias]!.ok ? 'i-lucide-check' : 'i-lucide-x'"
                  :color="testResults[row.original.alias]!.ok ? 'success' : 'error'"
                  variant="subtle"
                  size="xs"
                />
              </UTooltip>
            </div>
          </template>
          <template #provider-cell="{ row }">
            <UBadge :label="row.original.provider" color="neutral" variant="subtle" size="sm" />
          </template>
          <template #name-cell="{ row }">
            <code class="text-xs text-highlighted">{{ row.original.name }}</code>
          </template>
          <template #resolved_api_type-cell="{ row }">
            <span class="text-xs">{{ row.original.resolved_api_type ?? '—' }}</span>
            <span v-if="!row.original.api_type" class="text-[11px] text-dimmed">（自动）</span>
          </template>
          <template #supports_vision-cell="{ row }">
            <UTooltip v-if="row.original.supports_vision" text="支持视觉输入">
              <UBadge label="支持" icon="i-lucide-eye" color="success" variant="subtle" size="xs" />
            </UTooltip>
            <span v-else class="text-dimmed">—</span>
          </template>
          <template #routes-cell="{ row }">
            <div v-if="row.original.routes.length" class="flex flex-wrap gap-1">
              <ULink v-for="r in row.original.routes" :key="r" to="/llm/routes">
                <UBadge :label="r" color="primary" variant="subtle" size="xs" class="transition-opacity hover:opacity-80" />
              </ULink>
            </div>
            <span v-else class="text-xs text-dimmed">未使用</span>
          </template>
          <template #actions-cell="{ row }">
            <div class="flex justify-end gap-1">
              <UTooltip text="测试连通性">
                <UButton
                  icon="i-lucide-play"
                  color="primary"
                  variant="ghost"
                  size="sm"
                  aria-label="测试"
                  :loading="testing === row.original.alias"
                  @click="test(row.original.alias)"
                />
              </UTooltip>
              <UTooltip text="编辑模型">
                <UButton icon="i-lucide-pencil" color="neutral" variant="ghost" size="sm" aria-label="编辑" @click="openModel(row.original)" />
              </UTooltip>
              <ConfirmButton
                :message="`删除模型 ${row.original.alias}？`"
                :disabled="Boolean(row.original.routes.length)"
                :tooltip="row.original.routes.length ? '仍有功能路由引用此模型' : '删除模型'"
                @confirm="removeModel(row.original.alias)"
              />
            </div>
          </template>
        </UTable>
      </UCard>
    </template>

    <UModal v-model:open="providerOpen" :title="providerEditing ? `编辑服务商 ${providerForm.name}` : '添加服务商'">
      <template #body>
        <form id="provider-form" class="grid gap-4" @submit.prevent="saveProvider">
          <UFormField v-if="!providerEditing" label="名称" required>
            <UInput v-model="providerForm.name" placeholder="deepseek" class="w-full" />
          </UFormField>
          <UFormField label="地址" required>
            <UInput v-model="providerForm.base_url" placeholder="https://api.deepseek.com" class="w-full" />
          </UFormField>
          <UFormField label="API Key">
            <UInput
              v-model="providerForm.api_key"
              type="password"
              autocomplete="new-password"
              :placeholder="providerMasked ? '已设置，留空表示不改' : 'sk-…'"
              class="w-full"
            />
          </UFormField>
          <div class="grid gap-4 sm:grid-cols-2">
            <UFormField label="协议">
              <USelect v-model="providerForm.api_type" :items="apiTypeItems" class="w-full" />
            </UFormField>
            <UFormField label="看图">
              <USelect v-model="providerForm.vision" :items="visionItems" class="w-full" />
            </UFormField>
          </div>
          <UFormField label="代理">
            <UInput v-model="providerForm.proxy" placeholder="http://127.0.0.1:7890" class="w-full" />
          </UFormField>
        </form>
      </template>
      <template #footer>
        <div class="flex w-full justify-end gap-2">
          <UButton label="取消" color="neutral" variant="ghost" @click="providerOpen = false" />
          <UButton type="submit" form="provider-form" label="保存" icon="i-lucide-save" :loading="pending" :disabled="!providerForm.name.trim() || !providerForm.base_url.trim()" />
        </div>
      </template>
    </UModal>

    <UModal v-model:open="modelOpen" :title="modelEditing ? `编辑模型 ${modelForm.alias}` : '添加模型'">
      <template #body>
        <form id="model-form" class="grid gap-4" @submit.prevent="saveModel">
          <UFormField v-if="!modelEditing" label="别名" required>
            <UInput v-model="modelForm.alias" placeholder="deepseek-flash" class="w-full" />
          </UFormField>
          <UFormField label="服务商" required>
            <USelect v-model="modelForm.provider" :items="(data?.providers ?? []).map(p => p.name)" class="w-full" />
          </UFormField>
          <UFormField label="模型名" required>
            <div class="flex gap-2">
              <USelectMenu
                v-if="remoteModels.length"
                v-model="modelForm.name"
                :items="remoteModels"
                create-item
                class="min-w-0 flex-1"
                @create="(item: string) => (modelForm.name = item)"
              />
              <UInput v-else v-model="modelForm.name" placeholder="模型名" class="min-w-0 flex-1" />
              <UButton label="拉取列表" icon="i-lucide-download" color="neutral" variant="outline" :loading="fetchingRemote" :disabled="!modelForm.provider" @click="fetchRemote" />
            </div>
          </UFormField>
          <div class="grid gap-4 sm:grid-cols-2">
            <UFormField label="协议">
              <USelect v-model="modelForm.api_type" :items="apiTypeItems" class="w-full" />
            </UFormField>
            <UFormField label="看图">
              <USelect v-model="modelForm.vision" :items="visionItems" class="w-full" />
            </UFormField>
          </div>
        </form>
      </template>
      <template #footer>
        <div class="flex w-full justify-end gap-2">
          <UButton label="取消" color="neutral" variant="ghost" @click="modelOpen = false" />
          <UButton type="submit" form="model-form" label="保存" icon="i-lucide-save" :loading="pending" :disabled="!modelForm.alias.trim() || !modelForm.provider || !modelForm.name.trim()" />
        </div>
      </template>
    </UModal>
  </AppPage>
</template>
