() => {
  // P1.23 TV layout measurement (used by browser automation): grid, clipping, status word, names, font floor
  const grid = document.querySelector('[data-testid=tv-client-grid]');
  const cards = [...document.querySelectorAll('[data-testid=tv-client-card]')];
  const cols = grid ? getComputedStyle(grid).gridTemplateColumns.split(' ').length : 0;
  const STATUS = /^(GIÙ|SEDE OFFLINE|SONDA OFFLINE|SENZA DATI|WAN DEGRADATA|BACKUP)/;
  let maxRows = 0, rowsOverflow = [], rowOutside = [], noStatus = [], txtTrunc = 0, nameClamped = [], nameMidWord = [];
  const heights = new Set();
  const cvs = document.createElement('canvas').getContext('2d');
  cards.forEach(card => {
    const cb = card.getBoundingClientRect(); heights.add(Math.round(cb.height));
    const nm = card.querySelector('[data-testid=tv-client-name]');
    const rc = card.querySelector('.tvb-rows');
    const rows = [...card.querySelectorAll('.tvb-row')];
    maxRows = Math.max(maxRows, rows.length);
    if (rc && rc.scrollHeight > rc.clientHeight + 2) rowsOverflow.push(nm.textContent);
    const rcb = rc.getBoundingClientRect();
    rows.forEach(r => { const b = r.getBoundingClientRect();
      if (b.bottom > cb.bottom - 2 || b.bottom > rcb.bottom + 1) rowOutside.push(nm.textContent + ': ' + r.textContent); });
    const more = card.querySelector('[data-testid=tv-card-more]');
    if (more && more.getBoundingClientRect().bottom > cb.bottom) rowOutside.push(nm.textContent + ' +more');
    card.querySelectorAll('.tvb-row-txt').forEach(t => {
      if (!STATUS.test(t.textContent) && grid.classList.contains('compact')) noStatus.push(t.textContent);
      if (t.scrollWidth > t.clientWidth + 1) txtTrunc++;
      // status word visible? measure prefix width
      const cs = getComputedStyle(t); cvs.font = `${cs.fontWeight} ${cs.fontSize} ${cs.fontFamily}`;
      const m = t.textContent.match(STATUS);
      if (m && cvs.measureText(m[0]).width > t.clientWidth) noStatus.push('CUT:' + t.textContent);
    });
    if (nm.scrollHeight > nm.clientHeight + 2) nameClamped.push(nm.textContent);
    const ns = getComputedStyle(nm); cvs.font = `${ns.fontWeight} ${ns.fontSize} ${ns.fontFamily}`;
    nm.textContent.split(/\s+/).forEach(w => { if (cvs.measureText(w).width > nm.clientWidth + 1) nameMidWord.push(nm.textContent + ' [' + w + ']'); });
  });
  const small = [...document.querySelectorAll('.tvb-wrap *')].filter(e => {
    if (!e.childNodes.length || ![...e.childNodes].some(n => n.nodeType === 3 && n.textContent.trim())) return false;
    const b = e.getBoundingClientRect(); if (!b.width || !b.height) return false;
    return parseFloat(getComputedStyle(e).fontSize) < 18;
  }).map(e => e.textContent.slice(0, 30) + ':' + getComputedStyle(e).fontSize);
  const infoInCards = cards.filter(c => /IP cambiato/i.test(c.textContent)).length;
  const ticker = document.querySelector('[data-testid=tv-info-ticker]');
  return {
    cards: cards.length, cols, maxRows, heights: [...heights],
    rowsOverflow, rowOutside: rowOutside.slice(0, 8), noStatus: noStatus.slice(0, 8), txtTrunc,
    nameClamped, nameMidWord, small: small.slice(0, 10),
    infoInCards, tickerHasInfo: !!ticker && /IP cambiato/i.test(ticker.textContent),
    okCount: document.querySelector('[data-testid=tv-ok-count]')?.textContent,
    page: document.querySelector('[data-testid=tv-page-indicator]')?.textContent || null,
    lvls: cards.map(c => c.className.replace('tvb-card ', '')).join(','),
    names: cards.map(c => c.querySelector('[data-testid=tv-client-name]').textContent).join('|'),
  };
}
