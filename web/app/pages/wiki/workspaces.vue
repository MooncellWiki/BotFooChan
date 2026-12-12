<script setup lang="ts">
import { useQuery } from '@pinia/colada'
import type { WikiApproverOut, WikiWorkspaceOut } from '~/client'
import {
  deleteWikiApprover,
  deleteWikiWorkspace,
  putWikiWorkspace,
  upsertWikiApprover,
} from '~/client'
import { listBindingsQuery, listWikiApproversQuery, listWikiWorkspacesQuery } from '~/client/@pinia/colada.gen'

const { data: workspaces, refetch: refetchWorkspaces, asyncStatus: wsStatus } = useQuery(() => listWikiWorkspacesQuery())
const { data: approvers, refetch: refetchApprovers, asyncStatus: apStatus } = useQuery(() => listWikiApproversQuery())
const { data: bindings } = useQuery(() => listBindingsQuery())
const { run, pending } = useAction()

// 工作区表单
const wsOpen = ref(false)
const wsScope = ref('')
const wsLabel = ref('')
const wsPlatform = ref('qq')
const wsSite = ref<string>('both')
const wsEnabled = ref(true)
const wsSandbox = ref(true)
const wsDirectWrite = ref(true)
const wsProactive = ref(false)
const wsExtra = ref('')

function openNewWorkspace(presetScope = '', presetLabel = '') {
  wsScope.value = presetScope
  wsLabel.value = presetLabel
  wsPlatform.value = 'qq'
  wsSite.value = 'both'
  wsEnabled.value = true
  wsSandbox.value = true
  wsDirectWrite.value = true
  wsProactive.value = false
  wsExtra.value = ''
  wsOpen.value = true
}

function openEditWorkspace(ws: WikiWorkspaceOut) {
  wsScope.value = ws.scope_id
  wsLabel.value = ws.label
  wsPlatform.value = ws.platform
  wsSite.value = ws.default_site || 'both'
  wsEnabled.value = ws.wiki_enabled
  wsSandbox.value = ws.allow_sandbox
  wsDirectWrite.value = ws.allow_direct_write
  wsProactive.value = ws.allow_proactive_notify
  wsExtra.value = ws.extra_instructions
  wsOpen.value = true
}

async function saveWorkspace() {
  if (!wsScope.value.trim()) return
  const ok = await run(
    () => putWikiWorkspace({
      path: { scope_id: wsScope.value.trim() },
      body: {
        label: wsLabel.value.trim(),
        platform: wsPlatform.value,
        default_site: wsSite.value === 'none' ? null : wsSite.value,
        wiki_enabled: wsEnabled.value,
        allow_sandbox: wsSandbox.value,
        allow_direct_write: wsDirectWrite.value,
        allow_proactive_notify: wsProactive.value,
        extra_instructions: wsExtra.value,
      },
      throwOnError: true,
    }),
    '工作区已保存',
  )
  if (ok) {
    wsOpen.value = false
    await refetchWorkspaces()
  }
}

async function removeWorkspace(scopeId: string) {
  if (await run(() => deleteWikiWorkspace({ path: { scope_id: scopeId }, throwOnError: true }), '已删除工作区')) {
    await refetchWorkspaces()
  }
}

// 审批人表单
const apOpen = ref(false)
const apScope = ref('*')
const apUserId = ref('')
const apDisplayName = ref('')
const apWikiUser = ref('')
const apSites = ref('*')

function openNewApprover(scope = '*') {
  apScope.value = scope
  apUserId.value = ''
  apDisplayName.value = ''
  apWikiUser.value = ''
  apSites.value = '*'
  apOpen.value = true
}

async function saveApprover() {
  if (!apScope.value.trim() || !apUserId.value.trim()) return
  const sites = apSites.value.split(/[,，]/).map(s => s.trim()).filter(Boolean)
  const ok = await run(
    () => upsertWikiApprover({
      body: {
        scope_id: apScope.value.trim(),
        user_id: apUserId.value.trim(),
        display_name: apDisplayName.value.trim(),
        wiki_username: apWikiUser.value.trim(),
        sites: sites.length ? sites : ['*'],
        status: 'active',
      },
      throwOnError: true,
    }),
    '审批人已保存',
  )
  if (ok) {
    apOpen.value = false
    await refetchApprovers()
  }
}

async function activateApprover(row: WikiApproverOut) {
  const ok = await run(
    () => upsertWikiApprover({
      body: {
        scope_id: row.scope_id,
        user_id: row.user_id,
        display_name: row.display_name,
        wiki_username: row.wiki_username,
        sites: row.sites,
        status: 'active',
      },
      throwOnError: true,
    }),
    '已激活该审批人',
  )
  if (ok) await refetchApprovers()
}

async function removeApprover(id: number) {
  if (await run(() => deleteWikiApprover({ path: { approver_id: id }, throwOnError: true }), '已撤销审批权限')) {
    await refetchApprovers()
  }
}

const siteChoices = [
  { label: 'Mooncell (fgo.wiki)', value: 'mooncell' },
  { label: 'PRTS (prts.wiki)', value: 'prts' },
  { label: '两站皆可 (both)', value: 'both' },
  { label: '不限定', value: 'none' },
]
</script>

<template>
  <AppPage title="Wiki 工作区与审批人" description="按群配置默认 Wiki 站点与直接写入审批人（适配 QQ 官方机器人 member_openid 鉴权）">
    <template #actions>
      <UButton label="新增工作区" icon="i-lucide-plus" size="sm" @click="openNewWorkspace()" />
      <UButton label="新增审批人" icon="i-lucide-user-plus" size="sm" color="neutral" variant="soft" @click="openNewApprover()" />
    </template>

    <!-- 已登记工作区 -->
    <UCard>
      <template #header>
        <div class="flex items-center justify-between">
          <h2 class="text-sm font-semibold text-highlighted">
            群工作区配置
          </h2>
          <UButton icon="i-lucide-refresh-cw" size="xs" color="neutral" variant="ghost" :loading="wsStatus === 'loading'" @click="refetchWorkspaces()" />
        </div>
      </template>

      <div v-if="!workspaces?.length" class="space-y-3 text-sm text-muted">
        <p>尚未登记编辑群工作区。可在群里发送 <code class="font-mono">/wiki 绑定 mooncell</code> 或从下方已绑定群快速添加。</p>
        <div v-if="bindings?.length" class="flex flex-wrap gap-2">
          <UButton
            v-for="b in bindings"
            :key="b.group_id"
            size="xs"
            color="neutral"
            variant="soft"
            :label="`登记群 ${b.group_id}`"
            @click="openNewWorkspace(b.group_openid, `QQ群 ${b.group_id}`)"
          />
        </div>
      </div>

      <div v-else class="divide-y divide-default">
        <div v-for="ws in workspaces" :key="ws.scope_id" class="flex flex-wrap items-center justify-between gap-3 py-3 first:pt-0 last:pb-0">
          <div class="min-w-0 space-y-1">
            <div class="flex flex-wrap items-center gap-2">
              <span class="font-semibold text-highlighted">{{ ws.label || ws.scope_id }}</span>
              <UBadge color="primary" variant="subtle" size="xs">
                {{ ws.default_site || '未限定' }}
              </UBadge>
              <UBadge :color="ws.wiki_enabled ? 'success' : 'neutral'" variant="outline" size="xs">
                {{ ws.wiki_enabled ? '已启用派单' : '已停用' }}
              </UBadge>
              <UBadge v-if="ws.allow_direct_write" color="warning" variant="subtle" size="xs">
                允许审批直写
              </UBadge>
            </div>
            <p class="font-mono text-xs text-muted">
              scope: {{ ws.scope_id }} · 沙盒: {{ ws.allow_sandbox ? '开' : '关' }} · 超窗主动推: {{ ws.allow_proactive_notify ? '开' : '关' }}
            </p>
          </div>
          <div class="flex items-center gap-2">
            <UButton label="加审批人" size="xs" color="neutral" variant="ghost" @click="openNewApprover(ws.scope_id)" />
            <UButton label="编辑" size="xs" color="neutral" variant="soft" @click="openEditWorkspace(ws)" />
            <ConfirmButton label="删除" size="xs" :message="`删除工作区 ${ws.label || ws.scope_id}？`" @confirm="removeWorkspace(ws.scope_id)" />
          </div>
        </div>
      </div>
    </UCard>

    <!-- 审批人名单 -->
    <UCard>
      <template #header>
        <div class="flex items-center justify-between">
          <h2 class="text-sm font-semibold text-highlighted">
            群内 Wiki 写入审批人（SUPERUSERS 默认全局有权限）
          </h2>
          <UButton icon="i-lucide-refresh-cw" size="xs" color="neutral" variant="ghost" :loading="apStatus === 'loading'" @click="refetchApprovers()" />
        </div>
      </template>

      <p v-if="!approvers?.length" class="text-sm text-muted">
        暂无登记的群审批人。管理员在群里发 <code class="font-mono">/whoami</code> 或对机器人说「申请审批权限」即可在此一键激活。
      </p>

      <div v-else class="divide-y divide-default">
        <div v-for="a in approvers" :key="a.id" class="flex flex-wrap items-center justify-between gap-3 py-3 first:pt-0 last:pb-0">
          <div class="space-y-1">
            <div class="flex flex-wrap items-center gap-2">
              <span class="font-medium text-highlighted">{{ a.display_name || a.user_id }}</span>
              <UBadge :color="a.status === 'active' ? 'success' : 'warning'" variant="subtle" size="xs">
                {{ a.status === 'active' ? '已授权' : '待确认' }}
              </UBadge>
              <UBadge color="neutral" variant="outline" size="xs">
                站点: {{ a.sites.join(', ') }}
              </UBadge>
              <span v-if="a.wiki_username" class="font-mono text-xs text-primary">Wiki: {{ a.wiki_username }}</span>
            </div>
            <p class="font-mono text-xs text-muted">
              user_id: {{ a.user_id }} · scope: {{ a.scope_id }}
            </p>
          </div>
          <div class="flex items-center gap-2">
            <UButton
              v-if="a.status === 'pending'"
              label="批准激活"
              icon="i-lucide-check"
              size="xs"
              color="primary"
              :loading="pending"
              @click="activateApprover(a)"
            />
            <ConfirmButton label="撤销" size="xs" :message="`撤销 ${a.display_name || a.user_id} 的审批权限？`" @confirm="removeApprover(a.id)" />
          </div>
        </div>
      </div>
    </UCard>

    <UModal v-model:open="wsOpen" title="编辑 Wiki 工作区">
      <template #body>
        <div class="space-y-3">
          <UFormField label="会话 scope_id（QQ 官方群为 group_openid）">
            <UInput v-model="wsScope" class="w-full font-mono" placeholder="group_openid 或频道 ID" />
          </UFormField>
          <UFormField label="备注名称">
            <UInput v-model="wsLabel" class="w-full" placeholder="例如：Mooncell 编辑组" />
          </UFormField>
          <UFormField label="默认站点">
            <USelect v-model="wsSite" :items="siteChoices" class="w-full" />
          </UFormField>
          <div class="grid grid-cols-2 gap-3 pt-1">
            <USwitch v-model="wsEnabled" label="允许派发 Worker" />
            <USwitch v-model="wsDirectWrite" label="允许审批直写主空间" />
            <USwitch v-model="wsSandbox" label="允许自动写沙盒页" />
            <USwitch v-model="wsProactive" label="QQ 超窗走主动推送" />
          </div>
          <UFormField label="本群工作区补充指令（可选）">
            <UTextarea v-model="wsExtra" :rows="3" class="w-full" placeholder="例如：本群默认优先核对日服最新强化数据…" />
          </UFormField>
        </div>
      </template>
      <template #footer>
        <div class="flex w-full justify-end gap-2">
          <UButton label="取消" color="neutral" variant="ghost" @click="wsOpen = false" />
          <UButton label="保存" :loading="pending" @click="saveWorkspace" />
        </div>
      </template>
    </UModal>

    <UModal v-model:open="apOpen" title="登记 Wiki 写入审批人">
      <template #body>
        <div class="space-y-3">
          <UFormField label="生效作用域（* 表示全局生效，或填群 group_openid）">
            <UInput v-model="apScope" class="w-full font-mono" />
          </UFormField>
          <UFormField label="用户 ID（QQ 官方群请用 /whoami 获取 member_openid）">
            <UInput v-model="apUserId" class="w-full font-mono" />
          </UFormField>
          <UFormField label="展示昵称">
            <UInput v-model="apDisplayName" class="w-full" />
          </UFormField>
          <UFormField label="Wiki 用户名（可选，用于写入编辑摘要归责）">
            <UInput v-model="apWikiUser" class="w-full" />
          </UFormField>
          <UFormField label="授权站点（* 或逗号分隔如 mooncell,prts）">
            <UInput v-model="apSites" class="w-full font-mono" />
          </UFormField>
        </div>
      </template>
      <template #footer>
        <div class="flex w-full justify-end gap-2">
          <UButton label="取消" color="neutral" variant="ghost" @click="apOpen = false" />
          <UButton label="保存并激活" :loading="pending" @click="saveApprover" />
        </div>
      </template>
    </UModal>
  </AppPage>
</template>
