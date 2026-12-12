<script setup lang="ts">
import { useQuery } from '@pinia/colada'
import type { WikiRuleOut } from '~/client'
import { saveWikiRule, setWikiRuleStatus } from '~/client'
import { listWikiRulesQuery } from '~/client/@pinia/colada.gen'

const ALL = '__all__'
const siteFilter = ref(ALL)
const statusFilter = ref(ALL)

const { data: rules, error, asyncStatus, refetch } = useQuery(() => listWikiRulesQuery({
  query: {
    site: siteFilter.value === ALL ? undefined : siteFilter.value,
    status: statusFilter.value === ALL ? undefined : statusFilter.value,
  },
}))
const { run, pending } = useAction()

const open = ref(false)
const formSite = ref('mooncell')
const formSlug = ref('')
const formTitle = ref('')
const formContent = ref('')
const formStatus = ref<'active' | 'candidate' | 'superseded'>('active')

function openNew() {
  formSite.value = siteFilter.value === ALL ? 'mooncell' : siteFilter.value
  formSlug.value = ''
  formTitle.value = ''
  formContent.value = ''
  formStatus.value = 'active'
  open.value = true
}

function openEdit(rule: WikiRuleOut) {
  formSite.value = rule.site
  formSlug.value = rule.slug
  formTitle.value = rule.title
  formContent.value = rule.content
  formStatus.value = rule.status as 'active' | 'candidate' | 'superseded'
  open.value = true
}

async function save() {
  if (!formSlug.value.trim() || !formTitle.value.trim() || !formContent.value.trim()) return
  const ok = await run(
    () => saveWikiRule({
      body: {
        site: formSite.value,
        slug: formSlug.value.trim(),
        title: formTitle.value.trim(),
        content: formContent.value.trim(),
        status: formStatus.value,
      },
      throwOnError: true,
    }),
    '规范已保存',
  )
  if (ok) {
    open.value = false
    await refetch()
  }
}

async function changeStatus(rule: WikiRuleOut, status: 'active' | 'candidate' | 'superseded') {
  const label = status === 'active' ? '已激活规范' : status === 'superseded' ? '已作废规范' : '已移回候选'
  if (await run(() => setWikiRuleStatus({ path: { rule_id: rule.id }, body: { status }, throwOnError: true }), label)) {
    await refetch()
  }
}

const siteItems = [
  { label: '全部站点', value: ALL },
  { label: 'Mooncell', value: 'mooncell' },
  { label: 'PRTS', value: 'prts' },
  { label: '两站通用', value: 'all' },
]

const statusItems = [
  { label: '全部状态', value: ALL },
  { label: '待审核候选', value: 'candidate' },
  { label: '正式生效', value: 'active' },
  { label: '已作废', value: 'superseded' },
]

const editSiteItems = siteItems.filter(i => i.value !== ALL)
</script>

<template>
  <AppPage title="Wiki 编辑规范库" description="L1 索引注入 Worker，L2 正文按需读取；群内纠偏写入候选池，经此审核激活后才生效">
    <template #actions>
      <USelect v-model="siteFilter" :items="siteItems" class="w-32" />
      <USelect v-model="statusFilter" :items="statusItems" class="w-32" />
      <UButton label="新增规范" icon="i-lucide-plus" size="sm" @click="openNew" />
      <UButton icon="i-lucide-refresh-cw" size="sm" color="neutral" variant="ghost" :loading="asyncStatus === 'loading'" @click="refetch()" />
    </template>

    <UAlert v-if="error" color="error" variant="subtle" title="加载失败" :description="errorMessage(error)" />

    <div v-if="rules && !rules.length" class="rounded-lg border border-dashed border-default p-8 text-center text-sm text-muted">
      还没有编辑规范条目。推荐写成「当 &lt;可观察条件&gt; 时，&lt;明确动作&gt;」格式，点击右上角即可新增。
    </div>

    <div v-else-if="rules" class="space-y-3">
      <UCard v-for="r in rules" :key="r.id">
        <div class="flex flex-wrap items-start justify-between gap-3">
          <div class="min-w-0 flex-1 space-y-1.5">
            <div class="flex flex-wrap items-center gap-2">
              <UBadge color="primary" variant="subtle" size="xs">
                {{ r.site }}
              </UBadge>
              <span class="font-mono text-xs text-muted">{{ r.slug }}</span>
              <UBadge
                :color="r.status === 'active' ? 'success' : r.status === 'candidate' ? 'warning' : 'neutral'"
                variant="outline"
                size="xs"
              >
                {{ r.status === 'active' ? '已生效' : r.status === 'candidate' ? '待审核' : '已作废' }}
              </UBadge>
            </div>
            <p class="font-medium text-highlighted">
              {{ r.title }}
            </p>
            <p class="whitespace-pre-wrap text-xs text-muted">
              {{ r.content }}
            </p>
          </div>

          <div class="flex items-center gap-1.5">
            <UButton
              v-if="r.status !== 'active'"
              label="激活"
              icon="i-lucide-check"
              size="xs"
              color="primary"
              :loading="pending"
              @click="changeStatus(r, 'active')"
            />
            <UButton
              v-if="r.status === 'active'"
              label="作废"
              size="xs"
              color="neutral"
              variant="ghost"
              :loading="pending"
              @click="changeStatus(r, 'superseded')"
            />
            <UButton label="编辑" size="xs" color="neutral" variant="soft" @click="openEdit(r)" />
          </div>
        </div>
      </UCard>
    </div>

    <UModal v-model:open="open" title="编辑 Wiki 规范" :ui="{ content: 'sm:max-w-2xl' }">
      <template #body>
        <div class="space-y-3">
          <div class="grid gap-3 sm:grid-cols-2">
            <UFormField label="适用站点">
              <USelect v-model="formSite" :items="editSiteItems" class="w-full" />
            </UFormField>
            <UFormField label="标识 slug">
              <UInput v-model="formSlug" class="w-full font-mono" placeholder="例如：prts-operator-skill" />
            </UFormField>
          </div>
          <UFormField label="L1 索引标题（建议：当 <条件> 时，<动作>）">
            <UInput v-model="formTitle" class="w-full" placeholder="当修改 PRTS 干员技能倍率时，必须以 torappu 最新解包数据为准并保留原有参数缩进" />
          </UFormField>
          <UFormField label="L2 规范正文（模板样例、字段约定、常见坑）">
            <UTextarea v-model="formContent" :rows="10" class="w-full font-mono text-xs" />
          </UFormField>
        </div>
      </template>
      <template #footer>
        <div class="flex w-full justify-end gap-2">
          <UButton label="取消" color="neutral" variant="ghost" @click="open = false" />
          <UButton label="保存" :loading="pending" @click="save" />
        </div>
      </template>
    </UModal>
  </AppPage>
</template>
