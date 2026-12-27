// どのページでも使う部品。文字は必ず append で入れる (HTML として解釈させない)。

export const $ = (id) => document.getElementById(id);
export const put = (id, ...kids) => $(id).replaceChildren(...kids);

const SVG_TAGS = new Set(['svg', 'path', 'line', 'circle', 'rect', 'text', 'g']);

/** 要素を作る。style は {プロパティ: 値} で渡す (style 属性は CSP で止まる)。 */
export function h(tag, { style = {}, ...attrs } = {}, ...kids) {
  const el = SVG_TAGS.has(tag)
    ? document.createElementNS('http://www.w3.org/2000/svg', tag)
    : document.createElement(tag);
  for (const [name, value] of Object.entries(attrs)) el.setAttribute(name, value);
  for (const [name, value] of Object.entries(style)) el.style.setProperty(name, value);
  el.append(...kids);
  return el;
}

export const yen = (n) => Math.abs(n).toLocaleString('ja-JP');
export const signed = (n) => `${n > 0 ? '+' : n < 0 ? '−' : ''}${yen(n)}円`;
export const man = (n) => `${(Math.round(n / 1e3) / 10).toLocaleString('ja-JP')}万`;
export const md = (iso) => `${+iso.slice(5, 7)}/${+iso.slice(8, 10)}`;
export const ymd = (iso) => `${iso.slice(0, 4)}/${md(iso)}`;

/** lo〜hi を含む、きりのよい目盛り。 */
export function niceTicks(lo, hi, count) {
  const raw = (hi - lo || Math.abs(hi) || 1) / count;
  const power = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map((x) => x * power).find((x) => x >= raw) ?? raw;
  const first = Math.floor(lo / step);
  const last = Math.max(Math.ceil(hi / step), first + 1);
  return Array.from({ length: last - first + 1 }, (_, i) => (first + i) * step);
}

export const linePath = (points) =>
  points.map(([x, y], i) => `${i ? 'L' : 'M'}${x.toFixed(1)} ${y.toFixed(1)}`).join('');

/** グラフと吹き出しを box に入れる。 */
export function mount(box, svg) {
  box.replaceChildren(svg, h('div', { class: 'tip' }));
}

export function showTip(box, x, title, ...lines) {
  const tip = box.querySelector('.tip');
  tip.replaceChildren(title, ...lines);
  tip.style.opacity = 1;
  const width = tip.offsetWidth;
  tip.style.left = `${Math.max(0, Math.min(box.clientWidth - width, x - width / 2))}px`;
}

export function hideTip(box) {
  box.querySelector('.tip').style.opacity = 0;
}

export async function loadData() {
  const response = await fetch('data');
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response.json();
}
