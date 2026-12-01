function copyText(text, okMsg = '已复制到剪贴板') {
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(() => showToast('info', okMsg)).catch(() => fallbackCopy(text, okMsg));
  } else {
    fallbackCopy(text, okMsg);
  }
}

function fallbackCopy(text, okMsg) {
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.style.position = 'fixed';
  ta.style.opacity = '0';
  document.body.appendChild(ta);
  ta.select();
  try { document.execCommand('copy'); showToast('info', okMsg); } catch (e) {}
  ta.remove();
}

function copyMessage(btn) {
  const wrap = btn.closest('.row');
  if (wrap) copyText(wrap._rawContent || '', '已复制消息原文');
}

function copyCodeBlock(btn) {
  const code = btn.closest('.code-block')?.querySelector('pre code')?.textContent || '';
  copyText(code, '已复制代码');
  btn.textContent = '已复制';
  setTimeout(() => { btn.textContent = '复制'; }, 1400);
}

function escapeHtml(str) {
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function escapeAttr(str) {
  return String(str).replace(/[^A-Za-z0-9_-]/g, '');
}

function mentionStyle(name) {
  const p = (typeof getNodeProfile === 'function')
    ? getNodeProfile(name, 'agent')
    : { color: '#2dd4bf', bg: 'rgba(45, 212, 191, 0.14)' };
  return `--mention-color:${p.color};--mention-bg:${p.bg};`;
}

function formatContent(raw) {
  const cleanRaw = String(raw || '').replace(/\x00/g, '');
  let text = escapeHtml(cleanRaw);
  const codeSlots = [];
  const stashCode = (rendered, isBlock = false) => {
    const idx = codeSlots.length;
    codeSlots.push(rendered);
    return isBlock ? `\n\x00CB_${idx}\x00\n` : `\x00IC_${idx}\x00`;
  };

  text = text.replace(/```(?:([A-Za-z0-9_.+-]+)[ \t]*\r?\n|\r?\n)?([\s\S]*?)```/g, (_, lang, code) => {
    const label = lang ? escapeHtml(lang) : 'code';
    const trimmed = String(code || '').replace(/\r?\n$/, '');
    const blockHtml = `<div class="code-block"><div class="code-head"><span class="code-lang">${label}</span><button type="button" class="copy-code-btn" onclick="copyCodeBlock(this)">复制</button></div><pre><code>${trimmed}</code></pre></div>`;
    return stashCode(blockHtml, true);
  });

  text = text.replace(/`([^`\n]+)`/g, (_, code) => {
    return stashCode(`<code class="inline-code">${code}</code>`, false);
  });

  const renderInline = (line) => {
    const linkSlots = [];
    const stashLink = (aHtml) => {
      const idx = linkSlots.length;
      linkSlots.push(aHtml);
      return `\x00LK_${idx}\x00`;
    };
    let s = line;
    s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, (_, label, url) => {
      return stashLink(`<a href="${url}" target="_blank" rel="noopener noreferrer">${label}</a>`);
    });
    s = s.replace(/(https?:\/\/[^\s<]+)/g, (url) => {
      return stashLink(`<a href="${url}" target="_blank" rel="noopener noreferrer">${url}</a>`);
    });
    s = s.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
    s = s.replace(/__([^_\n]+)__/g, '<strong>$1</strong>');
    s = s.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, '$1<em>$2</em>');
    s = s.replace(/~~([^~\n]+)~~/g, '<del>$1</del>');
    s = s.replace(/(^|[^A-Za-z0-9_.-])@([A-Za-z0-9_][\w-]*)/g, (_, pre, name) => {
      return `${pre}<span class="mention" style="${mentionStyle(name)}">@${name}</span>`;
    });
    s = s.replace(/\x00LK_(\d+)\x00/g, (_, idx) => linkSlots[Number(idx)] || '');
    return s;
  };

  const lines = text.split(/\r?\n/);
  const out = [];
  let i = 0;

  const isTableSep = (ln) => /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(ln) && ln.includes('-');
  const parseTableRow = (ln) => {
    let row = ln.trim();
    if (row.startsWith('|')) row = row.slice(1);
    if (row.endsWith('|')) row = row.slice(0, -1);
    return row.split('|').map(c => c.trim());
  };

  while (i < lines.length) {
    const ln = lines[i];
    const trimmed = ln.trim();

    if (!trimmed) { i++; continue; }

    const cbMatch = trimmed.match(/^\x00CB_(\d+)\x00$/);
    if (cbMatch) {
      out.push(codeSlots[Number(cbMatch[1])] || '');
      i++;
      continue;
    }

    const hMatch = trimmed.match(/^(#{1,3})\s+(.+)$/);
    if (hMatch) {
      const level = Math.min(5, hMatch[1].length + 2);
      out.push(`<h${level} class="md-h">${renderInline(hMatch[2])}</h${level}>`);
      i++;
      continue;
    }

    if (ln.includes('|') && i + 1 < lines.length && isTableSep(lines[i + 1])) {
      const headers = parseTableRow(ln);
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].trim() && lines[i].includes('|')) {
        rows.push(parseTableRow(lines[i]));
        i++;
      }
      const th = headers.map(c => `<th>${renderInline(c)}</th>`).join('');
      const tb = rows.map(r => `<tr>${headers.map((_, idx) => `<td>${renderInline(r[idx] || '')}</td>`).join('')}</tr>`).join('');
      out.push(`<div class="md-table-wrap"><table class="md-table"><thead><tr>${th}</tr></thead><tbody>${tb}</tbody></table></div>`);
      continue;
    }

    if (trimmed.startsWith('&gt;')) {
      const qLines = [];
      while (i < lines.length && lines[i].trim().startsWith('&gt;')) {
        qLines.push(renderInline(lines[i].trim().replace(/^&gt;\s?/, '')));
        i++;
      }
      out.push(`<blockquote>${qLines.join('<br>')}</blockquote>`);
      continue;
    }

    if (/^\s*[-*•]\s+/.test(ln)) {
      const items = [];
      while (i < lines.length && /^\s*[-*•]\s+/.test(lines[i])) {
        items.push(`<li>${renderInline(lines[i].replace(/^\s*[-*•]\s+/, ''))}</li>`);
        i++;
      }
      out.push(`<ul class="md-list">${items.join('')}</ul>`);
      continue;
    }

    if (/^\s*\d+\.\s+/.test(ln)) {
      const items = [];
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
        items.push(`<li>${renderInline(lines[i].replace(/^\s*\d+\.\s+/, ''))}</li>`);
        i++;
      }
      out.push(`<ol class="md-list">${items.join('')}</ol>`);
      continue;
    }

    const pLines = [];
    while (i < lines.length) {
      const cur = lines[i];
      const ct = cur.trim();
      if (!ct || /^\x00CB_\d+\x00$/.test(ct) || /^(#{1,3})\s+/.test(ct) || ct.startsWith('&gt;') || /^\s*[-*•]\s+/.test(cur) || /^\s*\d+\.\s+/.test(cur) || (cur.includes('|') && i + 1 < lines.length && isTableSep(lines[i + 1]))) {
        break;
      }
      pLines.push(renderInline(cur));
      i++;
    }
    if (pLines.length) {
      out.push(`<p class="md-p">${pLines.join('<br>')}</p>`);
    }
  }

  let html = out.join('');
  html = html.replace(/\x00(?:CB|IC)_(\d+)\x00/g, (_, idx) => codeSlots[Number(idx)] || '');
  return html;
}
