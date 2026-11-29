import { flushPromises, mount } from '@vue/test-utils';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent, h } from 'vue';

import CompanyDetailView from '../CompanyDetailView.vue';
import {
  fetchRunArtifact,
  getAnalysis,
  getAnalysisNews,
  listRuns,
} from '../../api';
import type { AnalysisProfile, DataCoverage } from '../../api/types';

vi.mock('vue-router', () => ({
  useRoute: () => ({ params: { aid: 'ca_1' } }),
}));

vi.mock('../../api', () => ({
  fetchRunArtifact: vi.fn(),
  getAnalysis: vi.fn(),
  getAnalysisNews: vi.fn(),
  getJob: vi.fn(),
  listRuns: vi.fn(),
  refreshAnalysisNews: vi.fn(),
  runAnalysis: vi.fn(),
  syncSecid: vi.fn(),
  updateAnalysis: vi.fn(),
  getAnalysisNote: vi.fn(),
  putAnalysisNote: vi.fn(),
}));

const mockedGet = vi.mocked(getAnalysis);
const mockedRuns = vi.mocked(listRuns);
const mockedArtifact = vi.mocked(fetchRunArtifact);
const mockedNews = vi.mocked(getAnalysisNews);

const RouterLinkStub = defineComponent({
  setup: (_, { slots }) => () => h('a', slots.default?.()),
});

function profile(over: Partial<AnalysisProfile> = {}): AnalysisProfile {
  return {
    id: 1,
    aid: 'ca_1',
    secid: '601058.SH',
    name: '赛轮集团 · 单公司分析',
    modules: { fundamental: true, statements: true, valuation: true, announcements: true },
    status: 'active',
    shadow_pid: 'shadow_ca_1',
    note_rating: null,
    created_at: '2026-11-29T00:00:00Z',
    updated_at: '2026-11-29T00:00:00Z',
    latest_run: null,
    ...over,
  };
}

const COVERAGE: DataCoverage = {
  status: 'gap',
  checks: {
    daily_bars: { status: 'ok', as_of: '2026-11-28', n: 600 },
    financial_statements: { status: 'ok', as_of: '2026-10-31', n: 31 },
    valuation: { status: 'ok', as_of: '2026-11-28', indicators: ['pb', 'pe_ttm'] },
    announcements: { status: 'missing', note: '未同步到公告数据（窗口近 180 日）' },
    industry_index: { status: 'unsupported', note: '行业指数仅覆盖 A 股申万板块' },
  },
  gaps: [
    { dataset: 'announcements', status: 'missing', note: '未同步到公告数据（窗口近 180 日）' },
    { dataset: 'industry_index', status: 'unsupported', note: '行业指数仅覆盖 A 股申万板块' },
  ],
};

const REPORT = {
  aid: 'ca_1',
  as_of: '2026-11-28',
  data_coverage: COVERAGE,
  modules: {
    fundamental: { available: false, note: '无可用财报' },
    industry: { available: false, note: '模块已关闭' },
    technical: { available: false, note: '无行情数据' },
    news: { available: false, note: '暂无新闻' },
    statements: {
      available: true,
      ccy: 'CNY',
      source: 'sina',
      note: '金额为上游原币口径（未折算）',
      periods_n: 31,
      periods: [
        { period: '2025-09-30', announce_date: '2025-10-31',
          income: { revenue: 180e8, np_parent: 18e8 }, balance: {}, cashflow: {},
          ratios: { rev_yoy: 0.1, np_yoy: 0.08, gross_margin: 0.24, net_margin: 0.1, debt_ratio: 0.4,
                    ar_to_rev: 0.2, ocf_to_np: 0.9, fcf: 10e8 } },
        { period: '2026-09-30', announce_date: '2026-10-31',
          income: { revenue: 200e8, np_parent: 22e8 }, balance: {}, cashflow: {},
          ratios: { rev_yoy: 0.1111, np_yoy: 0.2222, gross_margin: 0.25, net_margin: 0.11, debt_ratio: 0.38,
                    ar_to_rev: 0.19, ocf_to_np: 1.0909, fcf: 12e8 } },
      ],
      ttm: { revenue: 270e8, np_parent: 29e8, ocf: 34e8, as_of_period: '2026-09-30' },
    },
    valuation: {
      available: true,
      source: 'baidu',
      as_of: '2026-11-27',
      pe_ttm: { value: 12.01, date: '2026-11-27', pct: 0.42, pct_5y: 0.55, hist_n: 626, hist_from: '2011-01-04' },
      pb: { value: 1.78, date: '2026-11-27', pct: 0.31, pct_5y: 0.2, hist_n: 626, hist_from: '2011-01-04' },
      total_mv: { value: 403.78, date: '2026-11-27', pct: null, pct_5y: null, unit: '亿元' },
      note: '百度股市通口径',
    },
    announcements: {
      available: true,
      count: 36,
      latest: '2026-11-21',
      items: [{ dt: '2026-11-21', title: '关于境外子公司增资的公告', type: '担保', url: 'https://x/a' }],
    },
  },
};

async function mountWith(report: object | null) {
  mockedGet.mockResolvedValue(profile());
  if (report) {
    mockedRuns.mockResolvedValue([{ run_uid: 'run_1', summary: { aid: 'ca_1' } }] as never);
    mockedArtifact.mockResolvedValue(report as never);
  } else {
    mockedRuns.mockResolvedValue([] as never);
  }
  mockedNews.mockResolvedValue({ secid: '601058.SH', available: false, items: [] });
  const w = mount(CompanyDetailView, { global: { stubs: { RouterLink: RouterLinkStub } } });
  await flushPromises();
  return w;
}

async function clickTab(w: Awaited<ReturnType<typeof mountWith>>, label: string) {
  const btn = w.findAll('[role="tab"]').find((b) => b.text() === label);
  expect(btn, `tab ${label} 应存在`).toBeDefined();
  await btn!.trigger('click');
  await flushPromises();
}

describe('CompanyDetailView · P0 数据完整度', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('渲染数据完整度条：正常 / 缺失 / 不适用 三种语义', async () => {
    const w = await mountWith(REPORT);
    const cov = w.find('[data-test="cd-coverage"]');
    expect(cov.exists()).toBe(true);
    const text = cov.text();
    expect(text).toContain('行情');
    expect(text).toContain('正常 · 截至 2026-11-28');
    expect(text).toContain('缺失 · 未同步到公告数据');
    expect(text).toContain('不适用 · 行业指数仅覆盖 A 股申万板块');
    // ok 的数据面不展示 note
    expect(text).not.toContain('正常 · 截至 2026-11-28 · ');
    expect(w.find('[data-test="cd-no-report"]').exists()).toBe(false);
  });

  it('无分析结果时展示提示，且各模块 tab 降级为说明', async () => {
    const w = await mountWith(null);
    expect(w.find('[data-test="cd-no-report"]').text()).toContain('点击「运行分析」生成');
    await clickTab(w, '估值');
    expect(w.find('[data-test="tab-valuation"]').text()).toContain('运行分析后生成');
  });

  it('财务三表 tab：KPI + 期间表 + TTM（亿，带币种）', async () => {
    const w = await mountWith(REPORT);
    await clickTab(w, '财务三表');
    const panel = w.find('[data-test="tab-statements"]');
    const text = panel.text();
    expect(text).toContain('11.1%');                        // 营收同比（最新期）
    expect(text).toContain('22.2%');                        // 归母净利同比
    expect(text).toContain('200.00 亿 CNY');                // 营收（原币 → 亿）
    expect(text).toContain('1.09');                         // OCF / 净利
    expect(text).toContain('12.00 亿 CNY');                 // FCF
    expect(text).toContain('TTM（截至 2026-09-30）：营收 270.00 亿 CNY · 归母净利 29.00 亿 CNY · 经营现金流 34.00 亿 CNY');
    expect(panel.findAll('tbody tr')).toHaveLength(2);
  });

  it('估值 tab：PE / PB 及历史分位与来源说明', async () => {
    const w = await mountWith(REPORT);
    await clickTab(w, '估值');
    const pe = w.find('[data-test="cd-pe"]');
    expect(pe.text()).toContain('12.01');
    expect(pe.text()).toContain('历史分位 42% · 近五年 55%');
    expect(w.find('[data-test="cd-pb"]').text()).toContain('1.78');
    const text = w.find('[data-test="tab-valuation"]').text();
    expect(text).toContain('403.8');                         // 总市值（亿元）
    expect(text).toContain('百度股市通口径');
    expect(text).toContain('历史 2011-01-04 起 626 点');
  });

  it('公告 tab：条目列表与外链', async () => {
    const w = await mountWith(REPORT);
    await clickTab(w, '公告');
    const panel = w.find('[data-test="tab-announcements"]');
    expect(panel.text()).toContain('共 36 条 · 最新 2026-11-21');
    expect(panel.find('a').attributes('href')).toBe('https://x/a');
    expect(panel.text()).toContain('关于境外子公司增资的公告');
    expect(panel.text()).toContain('担保');
  });

  it('模块开关含三表 / 估值 / 公告', async () => {
    const w = await mountWith(REPORT);
    const labels = w.findAll('.cd-mod').map((l) => l.text());
    expect(labels).toEqual(expect.arrayContaining(['三表', '估值', '公告']));
  });
});
