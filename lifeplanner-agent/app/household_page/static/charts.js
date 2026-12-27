import { h, hideTip, linePath, man, mount, niceTicks, showTip, signed, yen, ymd } from '/static/ui.js';

const monthNumber = (month) => +month.slice(5);

/** 資産の合計の折れ線。理由がわからない動きに「?」を付ける。 */
export function drawTrend(box, { trend, unclear }, months) {
  const W = box.clientWidth, H = 230, L = 52, R = 12, T = 46, B = 24;
  const totals = trend.map(([, total]) => total);
  const ticks = niceTicks(Math.min(...totals), Math.max(...totals), 3);
  const lo = ticks[0], hi = ticks.at(-1);
  const t0 = +new Date(trend[0][0]), t1 = +new Date(trend.at(-1)[0]);
  const X = (day) => L + ((new Date(day) - t0) / (t1 - t0)) * (W - L - R);
  const Y = (n) => T + ((hi - n) / (hi - lo)) * (H - T - B);
  const drops = new Map(unclear.filter((u) => u.drop).map((u) => [u.date, u]));

  const svg = h('svg', { height: H, role: 'img', 'aria-label': '資産の合計の推移' });
  for (const k of ticks) {
    svg.append(
      h('line', { x1: L, x2: W - R, y1: Y(k), y2: Y(k), stroke: 'var(--rule)' }),
      h('text', { x: L - 8, y: Y(k) + 4, 'text-anchor': 'end' }, man(k)),
    );
  }
  const every = months.length > 6 ? 3 : months.length > 3 ? 2 : 1;
  months.forEach(({ month }, i) => {
    const first = `${month}-01`;
    if (i % every || +new Date(first) < t0) return;
    svg.append(h('text', { x: X(first), y: H - 4 }, `${monthNumber(month)}月`));
  });
  svg.append(h('path', {
    d: linePath(trend.map(([day, total]) => [X(day), Y(total)])),
    fill: 'none', stroke: 'var(--ink)', 'stroke-width': 2, 'stroke-linejoin': 'round', 'stroke-linecap': 'round',
  }));
  const dot = (attrs) => h('circle', { r: 5, fill: 'var(--ink)', stroke: 'var(--paper)', 'stroke-width': 2, ...attrs });
  const [lastDay, lastTotal] = trend.at(-1);
  svg.append(dot({ cx: X(lastDay), cy: Y(lastTotal) }));
  for (const [day, total] of trend.filter(([d]) => drops.has(d))) {
    svg.append(
      h('circle', { class: 'unknown', cx: X(day), cy: Y(total), r: 9 }),
      h('text', { class: 'unknown-mark', x: X(day), y: Y(total) + 4.5, 'text-anchor': 'middle' }, '?'),
    );
  }

  const line = h('line', { y1: T - 4, y2: H - B, stroke: 'var(--ink3)' });
  const point = dot({});
  const cursor = h('g', { visibility: 'hidden' }, line, point);
  svg.append(cursor);
  mount(box, svg);

  const move = (event) => {
    const x = event.clientX - box.getBoundingClientRect().left;
    const [day, total] = trend.reduce((a, b) => (Math.abs(X(b[0]) - x) < Math.abs(X(a[0]) - x) ? b : a));
    const px = X(day), drop = drops.get(day);
    cursor.setAttribute('visibility', 'visible');
    line.setAttribute('x1', px);
    line.setAttribute('x2', px);
    point.setAttribute('cx', px);
    point.setAttribute('cy', Y(total));
    showTip(box, px, ymd(day), h('b', {}, `${yen(total)}円`),
      ...(drop ? [`${drop.what}が${yen(drop.yen)}円減った理由が不明`] : []));
  };
  box.onpointermove = move;
  box.onpointerdown = move;
  box.onpointerleave = () => {
    cursor.setAttribute('visibility', 'hidden');
    hideTip(box);
  };
}

/** 表の中の小さい折れ線。 */
export function spark(values) {
  const lo = Math.min(...values), hi = Math.max(...values);
  const points = values.map((n, i) => [
    2 + (i / (values.length - 1 || 1)) * 70,
    hi === lo ? 13 : 3 + ((hi - n) / (hi - lo)) * 20,
  ]);
  const [x, y] = points.at(-1);
  return h('svg', { viewBox: '0 0 74 26', 'aria-hidden': 'true' },
    h('path', { d: linePath(points), fill: 'none', stroke: 'var(--ink2)', 'stroke-width': 1.5, 'stroke-linejoin': 'round' }),
    h('circle', { cx: x, cy: y, r: 2.5, fill: 'var(--ink)' }));
}

/** 0 の線から伸びる棒。先だけを丸くする。 */
function barPath(x, width, from, to) {
  const r = Math.min(4, Math.abs(to - from));
  const d = to < from ? -1 : 1;
  return `M${x} ${from}V${to - d * r}Q${x} ${to} ${x + r} ${to}H${x + width - r}`
    + `Q${x + width} ${to} ${x + width} ${to - d * r}V${from}Z`;
}

/** 月ごとの収入 (上) と支出 (下) の棒と、差し引きの点。 */
export function drawMonths(box, months) {
  const W = box.clientWidth, H = 240, L = 46, T = 48, B = 22;
  const up = niceTicks(0, Math.max(...months.map((m) => m.income)), 2);
  const down = niceTicks(0, Math.max(...months.map((m) => m.expense)), 2);
  const hi = up.at(-1), lo = down.at(-1);
  const Y = (n) => T + ((hi - n) / (hi + lo)) * (H - T - B);
  const band = (W - L) / months.length, width = Math.min(24, band * 0.62);

  const svg = h('svg', { height: H, role: 'group', 'aria-label': '月ごとの収入と支出' });
  for (const k of [...up, ...down.slice(1).map((n) => -n)]) {
    svg.append(
      h('line', { x1: L, x2: W, y1: Y(k), y2: Y(k), stroke: k ? 'var(--rule)' : 'var(--ink3)' }),
      h('text', { x: L - 8, y: Y(k) + 4, 'text-anchor': 'end' }, man(Math.abs(k))),
    );
  }
  months.forEach(({ month, income, expense }, i) => {
    const center = L + band * (i + 0.5), left = center - width / 2;
    const name = `${monthNumber(month)}月`;
    const column = h('g', {
      tabindex: 0, role: 'img', 'aria-label': `${name} 収入${yen(income)}円 支出${yen(expense)}円`,
      style: { 'outline-offset': '0' },
    }, h('rect', { x: center - band / 2, y: T, width: band, height: H - T, fill: 'transparent' }));
    if (income) column.append(h('path', { d: barPath(left, width, Y(0) - 1, Y(income)), fill: 'var(--plus)' }));
    if (expense) column.append(h('path', { d: barPath(left, width, Y(0) + 1, Y(-expense)), fill: 'var(--minus)' }));
    column.append(
      h('circle', { cx: center, cy: Y(income - expense), r: 4.5, fill: 'var(--ink)', stroke: 'var(--paper)', 'stroke-width': 2 }),
      h('text', { x: center, y: H - 4, 'text-anchor': 'middle' }, months.length > 6 ? monthNumber(month) : name),
    );
    const show = () => showTip(box, center, `${month.slice(0, 4)}年${name}`,
      h('b', {}, `差し引き ${signed(income - expense)}`), `収入 ${yen(income)}円`, h('br'), `支出 ${yen(expense)}円`);
    column.onpointerenter = show;
    column.onfocus = show;
    column.onclick = show;
    svg.append(column);
  });
  mount(box, svg);
  box.onpointerleave = () => hideTip(box);
}
