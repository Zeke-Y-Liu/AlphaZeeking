<script setup lang="ts">
// 结构化研究笔记编辑器（P0）：结论 / 论点 / 证据 / 估值 / 催化 / 风险 / 跟踪项。
// 一个档案一份笔记：进入时加载（未写过 → 空白模板，exists=false），「保存」PUT upsert。
// 前端只做结构整理（空值→null、剔除未填完的条目），评级与区间校验以后端为准（422 提示）。
import { computed, onMounted, reactive, ref } from 'vue';

import { getAnalysisNote, putAnalysisNote } from '../api';
import type { NoteContent, NoteLevel, NoteRating, NoteThesis } from '../api/types';
import { ApBadge, ApButton, useToast } from './ui';

const props = defineProps<{ aid: string }>();
const emit = defineEmits<{ saved: [rating: NoteRating] }>();

const RATINGS: { value: NoteRating; label: string }[] = [
  { value: 'overweight', label: '看多' },
  { value: 'neutral', label: '中性' },
  { value: 'underweight', label: '看空' },
];
const LEVELS: NoteLevel[] = ['high', 'medium', 'low'];
const THESIS_STATUS = [
  { value: 'tracking', label: '跟踪中' },
  { value: 'confirmed', label: '已验证' },
  { value: 'broken', label: '已证伪' },
] as const;
const SOURCES = ['财报', '公告', '调研', '行情', '研报', '其他'];

const loading = ref(true);
const saving = ref(false);
const exists = ref(false);
const updatedAt = ref<string | null>(null);
const error = ref('');
const draft = reactive<NoteContent>(blank());
const toast = useToast();

const thesisOptions = computed(() => draft.thesis.filter((t) => t.id && t.text));

function blank(): NoteContent {
  return {
    conclusion: { rating: 'neutral', horizon: '', summary: '', as_of: null },
    thesis: [],
    evidence: [],
    valuation: { method: '', assumptions: '', fair_low: null, fair_high: null, upside_pct: null, note: '' },
    catalysts: [],
    risks: [],
    tracking: [],
  };
}

function nextId(): string {
  const nums = draft.thesis.map((t) => /^t(\d+)$/.exec(t.id)?.[1]).filter(Boolean).map(Number);
  return `t${(nums.length ? Math.max(...nums) : 0) + 1}`;
}

function addThesis(): void {
  draft.thesis.push({ id: nextId(), text: '', weight: 'medium', status: 'tracking' });
}

function removeThesis(i: number): void {
  const removed = draft.thesis[i]?.id;
  draft.thesis.splice(i, 1);
  draft.evidence.forEach((e) => {
    if (e.thesis_id === removed) e.thesis_id = null;
  });
}

function addEvidence(): void {
  draft.evidence.push({ text: '', thesis_id: null, source: '', ref: '', url: '' });
}

function addCatalyst(): void {
  draft.catalysts.push({ event: '', date: null, impact: 'medium' });
}

function addRisk(): void {
  draft.risks.push({ text: '', severity: 'medium', monitor: '' });
}

function addTracking(): void {
  draft.tracking.push({ metric: '', target: '', current: '', next_date: null });
}

function clean<T>(v: T): T {
  if (Array.isArray(v)) return v.map((x) => clean(x)) as T;
  if (v && typeof v === 'object') {
    return Object.fromEntries(
      Object.entries(v as Record<string, unknown>).map(([k, x]) => [k, clean(x)]),
    ) as T;
  }
  return v === '' ? (null as T) : v;
}

function payload(): NoteContent {
  const kept = {
    ...draft,
    thesis: draft.thesis.filter((t) => t.text.trim()),
    evidence: draft.evidence.filter((e) => e.text.trim()),
    catalysts: draft.catalysts.filter((c) => c.event.trim()),
    risks: draft.risks.filter((r) => r.text.trim()),
    tracking: draft.tracking.filter((t) => t.metric.trim()),
  } as NoteContent;
  const cleaned = clean(kept);
  cleaned.conclusion.summary = draft.conclusion.summary.trim();   // 结论为一等字符串字段，不归 null
  return cleaned;
}

async function load(): Promise<void> {
  loading.value = true;
  error.value = '';
  try {
    const note = await getAnalysisNote(props.aid);
    exists.value = note.exists;
    updatedAt.value = note.updated_at;
    Object.assign(draft, blank(), note.content);
  } catch (err) {
    error.value = err instanceof Error ? err.message : '笔记加载失败';
  } finally {
    loading.value = false;
  }
}

async function save(): Promise<void> {
  if (saving.value) return;
  saving.value = true;
  try {
    const saved = await putAnalysisNote(props.aid, payload());
    exists.value = true;
    updatedAt.value = saved.updated_at;
    emit('saved', saved.rating ?? draft.conclusion.rating);
    toast.success('研究笔记已保存');
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '保存失败');
  } finally {
    saving.value = false;
  }
}

function ratingTone(r: NoteRating): 'success' | 'warn' | 'danger' {
  return r === 'overweight' ? 'success' : r === 'underweight' ? 'danger' : 'warn';
}

function thesisLabel(t: NoteThesis): string {
  return `${t.id} · ${t.text.slice(0, 18)}${t.text.length > 18 ? '…' : ''}`;
}

onMounted(load);
</script>

<template>
  <div class="rn" data-test="research-note">
    <p v-if="loading" class="ap-muted">加载笔记…</p>
    <div v-else-if="error" class="ap-muted" role="alert">
      {{ error }}
      <ApButton variant="ghost" size="sm" @click="load">重试</ApButton>
    </div>
    <template v-else>
      <div class="rn-head">
        <ApBadge :tone="ratingTone(draft.conclusion.rating)" data-test="rn-rating">
          {{ RATINGS.find((r) => r.value === draft.conclusion.rating)?.label }}
        </ApBadge>
        <span class="ap-muted">
          {{ exists ? `上次保存 ${updatedAt ? updatedAt.slice(0, 16).replace('T', ' ') : '—'}` : '尚未保存（空白模板）' }}
        </span>
        <ApButton variant="primary" size="sm" :loading="saving" @click="save" data-test="rn-save">保存</ApButton>
      </div>

      <section class="rn-sec">
        <h3>1. 结论</h3>
        <div class="rn-row">
          <label>评级
            <select v-model="draft.conclusion.rating" data-test="rn-rating-select">
              <option v-for="r in RATINGS" :key="r.value" :value="r.value">{{ r.label }}</option>
            </select>
          </label>
          <label>期限
            <input v-model="draft.conclusion.horizon" placeholder="如 6-12m" />
          </label>
          <label>结论日期
            <input v-model="draft.conclusion.as_of" type="date" />
          </label>
        </div>
        <textarea v-model="draft.conclusion.summary" rows="2" placeholder="一句话结论：看多/看空的核心理由" data-test="rn-summary" />
      </section>

      <section class="rn-sec">
        <div class="rn-sec__head">
          <h3>2. 投资论点</h3>
          <ApButton variant="ghost" size="sm" @click="addThesis" data-test="rn-add-thesis">+ 论点</ApButton>
        </div>
        <p v-if="!draft.thesis.length" class="ap-muted">写下可被证伪的论点；复盘时更新状态（跟踪中 → 已验证 / 已证伪）。</p>
        <div v-for="(t, i) in draft.thesis" :key="t.id" class="rn-item">
          <input v-model="t.text" placeholder="论点：一句话陈述" class="rn-grow" />
          <select v-model="t.weight"><option v-for="w in LEVELS" :key="w" :value="w">{{ w }}</option></select>
          <select v-model="t.status">
            <option v-for="s in THESIS_STATUS" :key="s.value" :value="s.value">{{ s.label }}</option>
          </select>
          <ApButton variant="ghost" size="sm" @click="removeThesis(i)">删除</ApButton>
        </div>
      </section>

      <section class="rn-sec">
        <div class="rn-sec__head">
          <h3>3. 证据</h3>
          <ApButton variant="ghost" size="sm" @click="addEvidence" data-test="rn-add-evidence">+ 证据</ApButton>
        </div>
        <p v-if="!draft.evidence.length" class="ap-muted">每条证据须能回溯出处（财报 / 公告 / 调研 / 行情 / 研报）。</p>
        <div v-for="(e, i) in draft.evidence" :key="i" class="rn-item rn-item--wrap">
          <input v-model="e.text" placeholder="证据：数据 / 事实" class="rn-grow" />
          <select v-model="e.thesis_id">
            <option :value="null">（不关联论点）</option>
            <option v-for="t in thesisOptions" :key="t.id" :value="t.id">{{ thesisLabel(t) }}</option>
          </select>
          <input v-model="e.source" list="rn-sources" placeholder="来源" class="rn-sm" />
          <datalist id="rn-sources"><option v-for="s in SOURCES" :key="s" :value="s" /></datalist>
          <input v-model="e.ref" placeholder="引用（如 2025Q3 季报 / 公告标题）" class="rn-sm" />
          <input v-model="e.url" placeholder="链接" class="rn-sm" />
          <ApButton variant="ghost" size="sm" @click="draft.evidence.splice(i, 1)">删除</ApButton>
        </div>
      </section>

      <section class="rn-sec">
        <h3>4. 估值</h3>
        <div class="rn-row">
          <label>方法<input v-model="draft.valuation.method" placeholder="DCF / PE / PB / DDM" /></label>
          <label>合理区间下限<input v-model.number="draft.valuation.fair_low" type="number" step="any" /></label>
          <label>合理区间上限<input v-model.number="draft.valuation.fair_high" type="number" step="any" /></label>
          <label>上行空间 %<input v-model.number="draft.valuation.upside_pct" type="number" step="any" /></label>
        </div>
        <textarea v-model="draft.valuation.assumptions" rows="2" placeholder="关键假设（增速 / 折现率 / 可比公司…）" />
      </section>

      <section class="rn-sec">
        <div class="rn-sec__head">
          <h3>5. 催化</h3>
          <ApButton variant="ghost" size="sm" @click="addCatalyst">+ 催化</ApButton>
        </div>
        <div v-for="(c, i) in draft.catalysts" :key="i" class="rn-item">
          <input v-model="c.event" placeholder="事件" class="rn-grow" />
          <input v-model="c.date" type="date" />
          <select v-model="c.impact"><option v-for="w in LEVELS" :key="w" :value="w">{{ w }}</option></select>
          <ApButton variant="ghost" size="sm" @click="draft.catalysts.splice(i, 1)">删除</ApButton>
        </div>
      </section>

      <section class="rn-sec">
        <div class="rn-sec__head">
          <h3>6. 风险</h3>
          <ApButton variant="ghost" size="sm" @click="addRisk" data-test="rn-add-risk">+ 风险</ApButton>
        </div>
        <div v-for="(r, i) in draft.risks" :key="i" class="rn-item">
          <input v-model="r.text" placeholder="风险" class="rn-grow" />
          <select v-model="r.severity"><option v-for="w in LEVELS" :key="w" :value="w">{{ w }}</option></select>
          <input v-model="r.monitor" placeholder="跟踪指标 / 事件" class="rn-sm" />
          <ApButton variant="ghost" size="sm" @click="draft.risks.splice(i, 1)">删除</ApButton>
        </div>
      </section>

      <section class="rn-sec">
        <div class="rn-sec__head">
          <h3>7. 跟踪项</h3>
          <ApButton variant="ghost" size="sm" @click="addTracking">+ 跟踪项</ApButton>
        </div>
        <div v-for="(t, i) in draft.tracking" :key="i" class="rn-item">
          <input v-model="t.metric" placeholder="指标" class="rn-grow" />
          <input v-model="t.target" placeholder="目标 / 阈值" class="rn-sm" />
          <input v-model="t.current" placeholder="当前值" class="rn-sm" />
          <input v-model="t.next_date" type="date" />
          <ApButton variant="ghost" size="sm" @click="draft.tracking.splice(i, 1)">删除</ApButton>
        </div>
      </section>
    </template>
  </div>
</template>

<style scoped>
.rn { display: grid; gap: var(--ap-sp-3); }
.rn-head { display: flex; align-items: center; gap: var(--ap-sp-3); }
.rn-head .ap-button { margin-left: auto; }
.rn-sec { display: grid; gap: var(--ap-sp-2); padding: var(--ap-sp-3); background: var(--ap-card2); border-radius: var(--ap-radius); }
.rn-sec__head { display: flex; justify-content: space-between; align-items: center; }
.rn-sec h3 { margin: 0; font-size: var(--ap-fs-md); }
.rn-row { display: flex; flex-wrap: wrap; gap: var(--ap-sp-3); }
.rn-row label { display: grid; gap: 4px; font-size: var(--ap-fs-sm); color: var(--ap-muted); }
.rn-item { display: flex; flex-wrap: wrap; gap: var(--ap-sp-2); align-items: center; }
.rn-grow { flex: 2 1 240px; }
.rn-sm { flex: 1 1 140px; }
input, select, textarea {
  padding: 6px 8px;
  border: 1px solid var(--ap-line);
  border-radius: var(--ap-radius);
  background: var(--ap-card);
  color: inherit;
  font: inherit;
  min-width: 0;
}
textarea { width: 100%; resize: vertical; }
</style>
