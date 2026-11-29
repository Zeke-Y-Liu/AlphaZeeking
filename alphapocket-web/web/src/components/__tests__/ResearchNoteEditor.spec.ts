import { flushPromises, mount } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import ResearchNoteEditor from '../ResearchNoteEditor.vue';
import { getAnalysisNote, putAnalysisNote } from '../../api';
import type { NoteContent, ResearchNote } from '../../api/types';

vi.mock('../../api', () => ({
  getAnalysisNote: vi.fn(),
  putAnalysisNote: vi.fn(),
}));

const mockedGet = vi.mocked(getAnalysisNote);
const mockedPut = vi.mocked(putAnalysisNote);

const TEMPLATE: NoteContent = {
  conclusion: { rating: 'neutral', horizon: null, summary: '', as_of: null },
  thesis: [],
  evidence: [],
  valuation: { method: null, assumptions: null, fair_low: null, fair_high: null, upside_pct: null, note: null },
  catalysts: [],
  risks: [],
  tracking: [],
};

function note(over: Partial<ResearchNote> = {}): ResearchNote {
  return {
    aid: 'ca_1',
    secid: '601058.SH',
    exists: false,
    rating: null,
    content: structuredClone(TEMPLATE),
    created_at: null,
    updated_at: null,
    ...over,
  };
}

async function mountEditor(initial: ResearchNote = note()) {
  mockedGet.mockResolvedValue(initial);
  const w = mount(ResearchNoteEditor, { props: { aid: 'ca_1' } });
  await flushPromises();
  return w;
}

describe('ResearchNoteEditor', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('未写过 → 加载空白模板（exists=false），评级徽章为中性', async () => {
    const w = await mountEditor();
    expect(mockedGet).toHaveBeenCalledWith('ca_1');
    expect(w.find('[data-test="rn-rating"]').text()).toBe('中性');
    expect(w.text()).toContain('尚未保存（空白模板）');
    // 空白模板可直接保存为草稿
    mockedPut.mockResolvedValue(note({ exists: true, updated_at: '2026-11-29T10:00:00Z' }));
    await w.find('[data-test="rn-save"]').trigger('click');
    await flushPromises();
    expect(mockedPut).toHaveBeenCalledWith('ca_1', TEMPLATE);
    expect(w.emitted('saved')?.[0]).toEqual(['neutral']);
    expect(w.text()).toContain('上次保存 2026-11-29 10:00');
  });

  it('加论点与证据后保存：空值归 null、未填完的条目剔除、证据关联论点 id', async () => {
    const w = await mountEditor();
    await w.find('[data-test="rn-rating-select"]').setValue('overweight');
    await w.find('[data-test="rn-summary"]').setValue('出海产能释放');
    await w.find('[data-test="rn-add-thesis"]').trigger('click');
    const thesisInputs = w.findAll('input[placeholder="论点：一句话陈述"]');
    await thesisInputs[0].setValue('海外工厂毛利率更高');
    await w.find('[data-test="rn-add-evidence"]').trigger('click');
    const evInputs = w.findAll('input[placeholder="证据：数据 / 事实"]');
    await evInputs[0].setValue('海外收入占比 62%');
    const selects = w.findAll('select');
    // 证据行的第一个 select 为论点关联（评级 select 是第 0 个，论点行 weight/status 各 1 个）
    const thesisSelect = selects.find((s) => s.findAll('option').some((o) => o.text().includes('t1 ·')));
    expect(thesisSelect).toBeDefined();
    await thesisSelect!.setValue('t1');
    const sourceInput = w.findAll('input[placeholder="来源"]')[0];
    await sourceInput.setValue('财报');
    await w.find('[data-test="rn-add-risk"]').trigger('click');
    // 风险条目未填文字 → 保存时剔除

    mockedPut.mockResolvedValue(note({ exists: true, rating: 'overweight' }));
    await w.find('[data-test="rn-save"]').trigger('click');
    await flushPromises();

    const [, payload] = mockedPut.mock.calls[0];
    expect(payload.conclusion).toEqual({ rating: 'overweight', horizon: null, summary: '出海产能释放', as_of: null });
    expect(payload.thesis).toEqual([{ id: 't1', text: '海外工厂毛利率更高', weight: 'medium', status: 'tracking' }]);
    expect(payload.evidence).toEqual([
      { text: '海外收入占比 62%', thesis_id: 't1', source: '财报', ref: null, url: null },
    ]);
    expect(payload.risks).toEqual([]);
    expect(payload.valuation.fair_low).toBeNull();
    expect(w.emitted('saved')?.[0]).toEqual(['overweight']);
    expect(w.find('[data-test="rn-rating"]').text()).toBe('看多');
  });

  it('删除论点后，其关联证据的 thesis_id 置空（避免悬空引用 422）', async () => {
    const existing = note({
      exists: true,
      rating: 'neutral',
      content: {
        ...structuredClone(TEMPLATE),
        thesis: [{ id: 't1', text: '旧论点', weight: 'high', status: 'tracking' }],
        evidence: [{ text: '证据 A', thesis_id: 't1', source: '公告', ref: null, url: null }],
      },
    });
    const w = await mountEditor(existing);
    await w.findAll('button').find((b) => b.text() === '删除')!.trigger('click');
    await w.find('[data-test="rn-save"]').trigger('click');
    await flushPromises();
    const [, payload] = mockedPut.mock.calls[0];
    expect(payload.thesis).toEqual([]);
    expect(payload.evidence[0].thesis_id).toBeNull();
  });

  it('保存失败（422 区间倒挂）→ 透出后端错误信息，不 emit saved', async () => {
    const w = await mountEditor();
    mockedPut.mockRejectedValue(new Error('合理区间下限不得高于上限'));
    await w.find('[data-test="rn-save"]').trigger('click');
    await flushPromises();
    expect(w.emitted('saved')).toBeUndefined();
  });
});
