<script setup lang="ts">
import type { BadgeProps, TableColumn } from '@nuxt/ui'
import { useQuery } from '@pinia/colada'
import type { BisonCookie, BisonSubscription } from '~/client'
import { addBisonSubscription, deleteBisonCookie, deleteBisonSubscription, updateBisonSubscription } from '~/client'
import { getBisonQuery } from '~/client/@pinia/colada.gen'

const { data, error, isLoading, asyncStatus, refetch } = useQuery(getBisonQuery())
const { run, pending } = useAction()
const search = ref('')

const platformName = (name: string) => data.value?.platforms.find(p => p.name === name)?.display_name ?? name
const categoryNames = (platform: string, ids: number[]) => {
  const categories = data.value?.platforms.find(p => p.name === platform)?.categories ?? {}
  return ids.map(id => categories[id] ?? String(id))
}

// 全部按会话分组（供新增表单下拉用）
const allGroups = computed(() => {
  const map = new Map<string, BisonSubscription[]>()
  for (const sub of data.value?.subscriptions ?? []) {
    map.set(sub.user_label, [...(map.get(sub.user_label) ?? []), sub])
  }
  return [...map.entries()]
})

// 按关键词过滤后的分组
const groups = computed(() => {
  const q = search.value.trim().toLowerCase()
  if (!q) return allGroups.value
  return allGroups.value
    .map(([label, subs]) => {
      if (label.toLowerCase().includes(q)) return [label, subs] as const
      const matched = subs.filter(s =>
        [platformName(s.platform), s.platform, s.target_name, s.target, ...s.tags, ...categoryNames(s.platform, s.categories)]
          .some(v => v.toLowerCase().includes(q)),
      )
      return [label, matched] as const
    })
    .filter(([, subs]) => subs.length > 0)
})

// ---------- 添加 / 编辑 ----------
const open = ref(false)
const editing = ref<BisonSubscription | null>(null)
const form = ref({ user: '', platform: '', target: '', categories: [] as number[], tags: [] as string[] })

const userItems = computed(() => allGroups.value.map(([label]) => label))
const platformItems = computed(() => (data.value?.platforms ?? []).map(p => ({ label: `${p.display_name}（${p.name}）`, value: p.name })))
const currentPlatform = computed(() => data.value?.platforms.find(p => p.name === form.value.platform))
const categoryItems = computed(() => Object.entries(currentPlatform.value?.categories ?? {}).map(([id, name]) => ({ label: name, value: Number(id) })))

watch(() => form.value.platform, () => {
  if (!editing.value) {
    form.value.categories = []
  }
})

function openAdd(userLabel?: string) {
  editing.value = null
  form.value = { user: userLabel ?? userItems.value[0] ?? '', platform: data.value?.platforms[0]?.name ?? '', target: '', categories: [], tags: [] }
  open.value = true
}
function openEdit(sub: BisonSubscription) {
  editing.value = sub
  form.value = { user: sub.user_label, platform: sub.platform, target: sub.target, categories: [...sub.categories], tags: [...sub.tags] }
  open.value = true
}

async function save() {
  const sub = editing.value
  const result = sub
    ? await run(() => updateBisonSubscription({ path: { subscription_id: sub.id }, body: { categories: form.value.categories, tags: form.value.tags }, throwOnError: true }), '订阅已更新')
    : await run(() => addBisonSubscription({
        body: {
          user_target: allGroups.value.find(([label]) => label === form.value.user)?.[1][0]?.user_target ?? {},
          platform: form.value.platform,
          target: form.value.target.trim(),
          categories: form.value.categories,
          tags: form.value.tags,
        },
        throwOnError: true,
      }), '订阅已添加')
  if (result) {
    open.value = false
    await refetch()
  }
}

async function remove(sub: BisonSubscription) {
  if (await run(() => deleteBisonSubscription({ path: { subscription_id: sub.id }, throwOnError: true }), `已取消订阅 ${sub.target_name}`)) await refetch()
}
async function removeCookie(cookie: BisonCookie) {
  if (await run(() => deleteBisonCookie({ path: { cookie_id: cookie.id }, throwOnError: true }), `已删除 Cookie ${cookie.cookie_name}`)) await refetch()
}

function cookieStatusColor(status: string): BadgeProps['color'] {
  const s = status.toLowerCase()
  if (s.includes('ok') || s.includes('valid') || s.includes('normal') || s.includes('正常')) return 'success'
  if (s.includes('err') || s.includes('invalid') || s.includes('expire') || s.includes('失效')) return 'error'
  return 'neutral'
}

const subColumns: TableColumn<BisonSubscription>[] = [
  { accessorKey: 'platform', header: '平台' },
  { accessorKey: 'target_name', header: '订阅对象' },
  { accessorKey: 'categories', header: '分类 / 标签' },
  { id: 'actions', header: '' },
]
const cookieColumns: TableColumn<BisonCookie>[] = [
  { accessorKey: 'cookie_name', header: '名称' },
  { accessorKey: 'site_name', header: '站点' },
  { accessorKey: 'status', header: '状态' },
  { accessorKey: 'targets', header: '关联' },
  { accessorKey: 'last_usage', header: '最后使用' },
  { id: 'actions', header: '' },
]
</script>

<template>
  <AppPage title="订阅推送">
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
      <UButton label="添加订阅" icon="i-lucide-plus" size="sm" :disabled="!userItems.length" @click="openAdd()" />
    </template>

    <UAlert v-if="error" color="error" variant="subtle" icon="i-lucide-circle-alert" title="加载失败" :description="errorMessage(error)" />
    <USkeleton v-if="isLoading && !data" class="h-64 rounded-lg" />

    <template v-if="data">
      <UEmpty v-if="!data.subscriptions.length" icon="i-lucide-rss" title="还没有订阅" description="先在群里发送 /添加订阅" />
      <UEmpty v-else-if="!groups.length" icon="i-lucide-search-x" title="没有匹配的订阅" />

      <UCard v-for="[label, subs] in groups" :key="label" :ui="{ body: 'p-0 sm:p-0' }">
        <template #header>
          <div class="flex items-center justify-between gap-2">
            <div class="flex min-w-0 items-center gap-2">
              <h2 class="min-w-0 font-mono text-sm font-semibold text-highlighted [overflow-wrap:anywhere]">
                {{ label }}
              </h2>
              <UBadge :label="`${subs.length}`" color="neutral" variant="subtle" size="xs" class="shrink-0" />
            </div>
            <UButton label="添加" icon="i-lucide-plus" size="xs" color="neutral" variant="ghost" class="shrink-0" @click="openAdd(label)" />
          </div>
        </template>
        <UTable :data="subs" :columns="subColumns" :ui="{ base: 'min-w-[40rem]' }">
          <template #platform-cell="{ row }">
            <UBadge :label="platformName(row.original.platform)" color="neutral" variant="subtle" size="sm" />
          </template>
          <template #target_name-cell="{ row }">
            <p class="font-medium text-highlighted">
              {{ row.original.target_name }}
            </p>
            <p v-if="row.original.target" class="font-mono text-xs text-dimmed">
              {{ row.original.target }}
            </p>
          </template>
          <template #categories-cell="{ row }">
            <div class="flex max-w-md flex-wrap gap-1">
              <UBadge v-for="c in categoryNames(row.original.platform, row.original.categories)" :key="c" :label="c" color="neutral" variant="subtle" size="xs" />
              <UBadge v-for="t in row.original.tags" :key="t" :label="`#${t}`" color="primary" variant="subtle" size="xs" />
              <span v-if="!row.original.categories.length && !row.original.tags.length" class="text-xs text-dimmed">全部</span>
            </div>
          </template>
          <template #actions-cell="{ row }">
            <div class="flex justify-end gap-1">
              <UTooltip text="编辑分类和标签">
                <UButton icon="i-lucide-pencil" color="neutral" variant="ghost" size="sm" aria-label="编辑" @click="openEdit(row.original)" />
              </UTooltip>
              <ConfirmButton
                :message="`取消 ${label} 对 ${row.original.target_name} 的订阅？`"
                tooltip="取消订阅"
                @confirm="remove(row.original)"
              />
            </div>
          </template>
        </UTable>
      </UCard>

      <UCard v-if="data.cookies.length" :ui="{ body: 'p-0 sm:p-0' }">
        <template #header>
          <div class="flex items-center gap-2">
            <UIcon name="i-lucide-cookie" class="size-4 text-primary" />
            <h2 class="font-semibold text-highlighted">
              Cookie
            </h2>
            <UBadge :label="`${data.cookies.length}`" color="neutral" variant="subtle" size="xs" />
          </div>
        </template>
        <UTable :data="data.cookies" :columns="cookieColumns">
          <template #cookie_name-cell="{ row }">
            <span class="font-medium text-highlighted">{{ row.original.cookie_name }}</span>
            <UBadge v-if="row.original.is_universal" label="通用" color="neutral" variant="subtle" size="xs" class="ms-1.5" />
            <UBadge v-if="row.original.is_anonymous" label="匿名" color="neutral" variant="subtle" size="xs" class="ms-1.5" />
          </template>
          <template #status-cell="{ row }">
            <UBadge :label="row.original.status" :color="cookieStatusColor(row.original.status)" variant="subtle" size="sm" />
          </template>
          <template #targets-cell="{ row }">
            <span class="text-xs text-muted">{{ row.original.targets.join('、') || '—' }}</span>
          </template>
          <template #last_usage-cell="{ row }">
            <span class="font-mono text-xs tabular-nums text-muted">{{ row.original.last_usage ? formatDateTime(row.original.last_usage) : '—' }}</span>
          </template>
          <template #actions-cell="{ row }">
            <div class="flex justify-end">
              <ConfirmButton
                :message="`删除 Cookie ${row.original.cookie_name}？`"
                tooltip="删除 Cookie"
                @confirm="removeCookie(row.original)"
              />
            </div>
          </template>
        </UTable>
      </UCard>
    </template>

    <UModal v-model:open="open" :title="editing ? `编辑订阅 ${editing.target_name}` : '添加订阅'">
      <template #body>
        <form id="bison-form" class="grid gap-4" @submit.prevent="save">
          <UFormField label="推送到" required>
            <USelect v-model="form.user" :items="userItems" :disabled="Boolean(editing)" class="w-full" />
          </UFormField>
          <UFormField label="平台" required>
            <USelect v-model="form.platform" :items="platformItems" :disabled="Boolean(editing)" class="w-full" />
          </UFormField>
          <UFormField v-if="currentPlatform?.has_target" label="订阅对象 id" required>
            <UInput v-model="form.target" :disabled="Boolean(editing)" placeholder="UID / 用户 id" class="w-full" />
          </UFormField>
          <UFormField v-if="categoryItems.length" label="分类">
            <USelectMenu v-model="form.categories" :items="categoryItems" value-key="value" multiple placeholder="全部" class="w-full" />
          </UFormField>
          <UFormField v-if="currentPlatform?.enable_tag" label="标签">
            <UInputTags v-model="form.tags" placeholder="全部（回车添加）" class="w-full" />
          </UFormField>
        </form>
      </template>
      <template #footer>
        <div class="flex w-full justify-end gap-2">
          <UButton label="取消" color="neutral" variant="ghost" @click="open = false" />
          <UButton
            type="submit"
            form="bison-form"
            label="保存"
            icon="i-lucide-save"
            :loading="pending"
            :disabled="!form.user || !form.platform || (!editing && currentPlatform?.has_target && !form.target.trim())"
          />
        </div>
      </template>
    </UModal>
  </AppPage>
</template>
