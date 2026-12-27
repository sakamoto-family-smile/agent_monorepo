import { $, h, loadData, md, put, signed, yen, ymd } from '/static/ui.js';
import { drawMonths, drawTrend, spark } from './charts.js';

const WIDE = 860;
const PARTIAL = '明細がそろっていない日があるため、実際より少ないことがあります。';
const buttons = [...document.querySelectorAll('.seg button')];
const span = ({ from, months }, period) => {
  // 残高が途中からしか無いときは、期間がその日まで縮んでいる
  if (months.length < +period || !from.endsWith('-01')) return `${ymd(from)} から`;
  return period === '12' ? '1年で' : `${period}か月で`;
};
const range = (view) => `${ymd(view.from)}〜${ymd(view.to)}`;

function drawAssets(view, period) {
  const { assets, months } = view;
  $('assets').hidden = !assets;
  $('noassets').hidden = Boolean(assets);
  if (!assets) return;
  put('hero', yen(assets.end), h('i', {}, '円'));
  put('delta', `${span(view, period)} `, h('b', {}, signed(assets.change)));
  drawTrend($('trend'), assets, months);
  put('types', ...assets.types.map((t) => h('tr', {},
    h('td', {}, t.name),
    h('td', { class: 'spark' }, spark(t.points)),
    h('td', { class: 'n' }, `${yen(t.end)}円`, h('span', { class: 'muted' }, signed(t.change))))));
}

function factorRow({ name, note, yen: amount }, scale, zero) {
  const width = (Math.abs(amount) / scale) * 100;
  const bar = h('span', {
    class: amount < 0 ? 'down' : 'up',
    style: { left: `${amount < 0 ? zero - width : zero}%`, width: `${width}%` },
  });
  return h('div', { class: 'factor' },
    h('p', {}, h('span', {}, name), h('b', {}, signed(amount))),
    h('div', { class: 'track', style: { '--zero': `${zero}%` } }, bar),
    h('span', { class: 'muted' }, note));
}

function drawReasons(view) {
  const { factors = [], change, unclear = [], unclear_more: more, line_url: lineUrl } = view.assets ?? {};
  $('whysub').textContent = factors.length
    ? `${range(view)}。3つを足すと、資産の増減になります`
    : `${range(view)}。明細か資産の残高がそろっていないため、要因は出せません。CSV を取り込むと出ます`;
  const down = Math.max(0, ...factors.map((f) => -f.yen));
  const scale = down + Math.max(0, ...factors.map((f) => f.yen)) || 1;
  const rows = factors.map((f) => factorRow(f, scale, (down / scale) * 100));
  if (rows.length) {
    rows.push(h('div', { class: 'factor sum' }, h('p', {}, h('span', {}, '資産の増減'), h('b', {}, signed(change)))));
  }
  put('factors', ...rows);
  if (!unclear.length) return put('ask');
  return put('ask', h('div', { class: 'ask' },
    h('strong', {}, '教えてください'),
    ...unclear.map((u) => h('p', {}, u.text)),
    ...(more ? [h('p', {}, `ほかに ${more} 件あります。`)] : []),
    ...(lineUrl ? [h('a', { href: lineUrl }, 'LINEで答える')] : [])));
}

function drawBalance({ months, complete }) {
  $('monthsub').textContent = `棒を押すと、その月の金額が出ます。${complete ? '' : PARTIAL}`;
  drawMonths($('months'), months);
  put('mtable',
    h('tr', {}, ...['月', '収入', '支出', '差し引き'].map((t, i) => h('th', { scope: 'col', class: i ? 'n' : '' }, t))),
    ...months.map(({ month, income, expense }) => h('tr', {},
      h('td', {}, `${+month.slice(5)}月`),
      h('td', { class: 'n' }, yen(income)),
      h('td', { class: 'n' }, yen(expense)),
      h('td', { class: 'n' }, signed(income - expense).slice(0, -1)))));
}

function drawSpending({ categories, large, complete }) {
  const total = categories.reduce((sum, c) => sum + c.yen, 0);
  $('catsub').textContent = total
    ? `支出 ${yen(total)}円。押すと内訳が開きます。${complete ? '' : PARTIAL}`
    : 'この期間の支出の明細はありません';
  put('cats', ...categories.map((c) => h('details', { class: 'cat' },
    h('summary', {},
      h('div', { class: 'row' },
        h('span', {}, c.name),
        h('b', {}, `${yen(c.yen)}円`, h('small', {}, `${Math.round((c.yen / total) * 100)}%`))),
      h('div', { class: 'bar', style: { width: `${(c.yen / categories[0].yen) * 100}%` } })),
    h('dl', {}, ...c.subs.map(([name, amount]) => h('div', {}, h('dt', {}, name), h('dd', {}, `${yen(amount)}円`)))))));
  $('largesub').textContent = large.length
    ? '住宅ローンや保険など、毎月くり返す支払いを除く、金額の大きい順'
    : 'この期間にはありません';
  put('large', ...large.map((x) => h('tr', {},
    h('td', { class: 'day' }, md(x.date)),
    h('td', {}, x.store, h('span', { class: 'muted' }, x.category)),
    h('td', { class: 'n' }, h('b', {}, `${yen(x.yen)}円`)))));
}

function start({ periods }) {
  if (!Object.keys(periods).length) {
    $('message').textContent = 'まだ明細がありません。マネーフォワードの CSV を取り込むと、ここに出ます。';
    return;
  }
  let period = new URLSearchParams(location.search).get('p');
  if (!Object.hasOwn(periods, period)) period = '12';

  const draw = () => {
    const view = periods[period];
    for (const b of buttons) b.setAttribute('aria-pressed', b.dataset.period === period);
    $('asof').textContent = `${ymd(view.to)} 時点`;
    drawAssets(view, period);
    drawReasons(view);
    drawBalance(view);
    drawSpending(view);
  };
  for (const b of buttons) {
    b.onclick = () => {
      period = b.dataset.period;
      history.replaceState(null, '', `?p=${period}`);
      draw();
    };
  }
  let width = innerWidth;
  addEventListener('resize', () => {
    if (innerWidth === width) return;
    width = innerWidth;
    draw();
  });

  $('message').hidden = true;
  for (const section of document.querySelectorAll('section')) section.hidden = false;
  $('mdetails').open = innerWidth >= WIDE;
  draw();
}

try {
  start(await loadData());
} catch (error) {
  console.error(error);
  $('message').hidden = false;
  $('message').textContent = '読み込めませんでした。少し待ってから開き直してください。';
}
