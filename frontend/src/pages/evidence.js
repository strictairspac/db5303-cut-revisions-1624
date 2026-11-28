import {heading, panel} from '../components/common/heading.js';
import {entries, records} from '../components/common/records.js';
import {topic} from '../constants/project.js';
import {date, el, esc} from '../utils/dom.js';
import {submit} from '../hooks/submit.js';

function backfillBadge(backfill) {
  if (!backfill) return '';
  const labels = {idle:'待补建', queued:'排队中', running:'补建中', complete:'已完成', failed:'补建失败'};
  const state = esc(labels[backfill.status] || backfill.status);
  const ratio = `${esc(backfill.indexed_evidence)} / ${esc(backfill.total_evidence)}`;
  const detail = backfill.status === 'running'
    ? `已入索引 ${ratio} 份已签署证据，可中断后续跑。`
    : backfill.status === 'complete'
      ? `已入索引 ${ratio} 份已签署证据，镜头号查询直接走索引。`
      : `已签署证据入索引进度 ${ratio}。`;
  return `<p class="note" data-testid="backfill-state"><strong>${state}</strong> · ${esc(detail)}</p>`;
}

function shotResultRows(data) {
  if (!data || !data.results.length) {
    return '<p class="empty">没有已签署的会审提到该镜头号。</p>';
  }
  const body = data.results.map(row=>[
    `<a href="#evidence/${row.evidence_id}">证据 ${esc(row.evidence_id)}</a>`,
    esc(row.entry_type_label),
    esc(row.entry_version),
    esc(row.publish_status ?? '—'),
    esc(row.reviewer || '待复核'),
    esc(date(row.reviewed_at)),
    row.indexed ? '索引' : '报告兜底',
  ]);
  return records(['证据','条目','版次','发布状态','签署人','签署时间','来源'], body);
}

export function evidencePage(state, identity) {
  const current = state.evidence.find(row=>row.id===identity) || state.evidence[0];
  const search = state.shotSearch;
  const searchPanel = `
    <section class="panel" id="shot-search">
      <h2>按镜头号查已签署会审</h2>
      <p class="note">同一镜头若同时有发布版和被拦补单，会分别列出「发布版」与「补单引用版」。补建未覆盖的旧证据会直接读报告兜底，结果标注来源。</p>
      <form id="shot-search-form" class="shot-search-form">
        <label class="field"><span>镜头号</span>
          <input name="shot_id" maxlength="64" required placeholder="例如 R01-S010" value="${esc(search.shotId)}"></label>
        <button type="submit">查询</button>
      </form>
      <div id="shot-search-result" data-testid="shot-search-result">
        ${search.loading ? '<p class="note">查询中…</p>'
          : search.error ? `<p class="error">${esc(search.error)}</p>`
          : search.data ? `${backfillBadge(search.data.backfill)}${shotResultRows(search.data)}` : ''}
      </div>
    </section>`;
  if (!current) return heading(topic.modules[3]) + searchPanel +
    '<p class="empty">执行完成后，可查看、复核和导出证据。</p>';
  const {report} = current;
  const metrics = Object.entries(report.metrics).map(([label,value])=>`<div><dt>${esc(label)}</dt><dd>${esc(value)}</dd></div>`).join('');
  const sections = report.sections.map(x=>panel(x.title, entries(x.rows))).join('');
  const review = current.reviewer ? `<p data-testid="reviewed">${esc(current.reviewer)} · ${esc(date(current.reviewed_at))}</p><p>${esc(current.review_note)}</p>`
    : state.session.role==='reviewer'?'<form id="review-form"><label>复核意见<textarea name="note" maxlength="500" required></textarea></label><button>签署复核</button></form>'
    : '<p class="note">待复核员签署</p>';
  const history = state.evidence.map(row=>[`<a href="#evidence/${row.id}">执行 ${row.run_id}</a>`, esc(row.report.summary), esc(row.reviewer || '待复核')]);
  return `${heading(topic.modules[3], report.summary, `<button id="download" data-id="${current.id}">导出证据</button>`)}
    <div class="spread evidence-top"><dl class="metrics">${metrics}</dl><aside class="brief"><h2>复核签署</h2>${review}<details><summary>结果校验码</summary><code class="digest">${esc(current.digest)}</code></details></aside></div>
    ${searchPanel}
    ${sections}<details><summary>历史证据</summary>${records(['执行','结论','复核'], history)}</details>`;
}

export function bindEvidence(api, update, fail) {
  const button = document.getElementById('download');
  const identity = button ? button.dataset.id : null;
  if (button) {
    button.addEventListener('click', async()=>{
      try {
        const response = await api(`/evidence/${identity}/download`, {response:true});
        const url = URL.createObjectURL(await response.blob());
        const link = el('a');
        link.href = url;
        link.download = `evidence-${identity}.json`;
        link.click();
        setTimeout(()=>URL.revokeObjectURL(url), 1000);
      } catch (error) { fail(error); }
    });
  }
  submit('review-form', async data=>{
    await api(`/evidence/${identity}/review`, {method:'POST', data:{note:data.get('note')}});
    await update();
  }, fail);
  submit('shot-search-form', async data=>{
    const shotId = String(data.get('shot_id') || '').trim();
    state.shotSearch.shotId = shotId;
    state.shotSearch.loading = true;
    state.shotSearch.error = '';
    state.shotSearch.data = null;
    await update();
    try {
      const result = await api(`/evidence/search?shot_id=${encodeURIComponent(shotId)}`);
      state.shotSearch.data = result;
    } catch (error) {
      state.shotSearch.error = error.message;
    } finally {
      state.shotSearch.loading = false;
      await update();
    }
  }, fail);
}
