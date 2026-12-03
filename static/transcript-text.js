import {compile, parse, postprocess, preprocess} from './micromark.js';

const displayedTokens = new Set([
  'data', 'characterEscape', 'characterReference', 'codeTextData', 'codeFlowValue',
  'htmlTextData', 'htmlFlowData', 'autolinkEmail', 'autolinkProtocol', 'image'
]);
const bufferedTokens = new Set(['definition', 'resource', 'reference', 'codeFencedFence',
  'characterEscape', 'characterReference', 'image']);

function markdownTemplate(source) {
  const events = postprocess(parse().document().write(preprocess()(source, undefined, true)));
  const marked = [];
  let buffered = null;
  for (const event of events) {
    const [phase, token, context] = event;
    if (!buffered && phase === 'enter' && displayedTokens.has(token.type)) {
      marked.push(['enter', {...token, type: 'transcriptSource'}, context]);
    }
    if (!buffered && phase === 'enter' && bufferedTokens.has(token.type)) buffered = token;
    if (phase === 'exit' && buffered === token) buffered = null;
    marked.push(event);
    if (!buffered && phase === 'exit' && displayedTokens.has(token.type)) {
      marked.push(['exit', {...token, type: 'transcriptSource'}, context]);
    }
  }

  // The parser escapes raw HTML and filters link protocols. Its marker spans
  // record where displayed text came from, even when escapes or entities decode.
  const bom = source.startsWith('\uFEFF') ? 1 : 0;
  const template = document.createElement('template');
  template.innerHTML = compile({htmlExtensions: [{
    enter: {
      transcriptSource(token) {
        this.raw(`<span data-source-start="${token.start.offset + bom}" data-source-end="${token.end.offset + bom}">`);
      }
    },
    exit: {
      transcriptSource() { this.raw('</span>'); }
    }
  }]})(marked);

  // Show image descriptions as selectable transcript text and avoid fetching
  // resources named in an uploaded document.
  for (const image of template.content.querySelectorAll('img')) {
    image.replaceWith(document.createTextNode(image.alt));
  }
  for (const link of template.content.querySelectorAll('a')) {
    if (!link.getAttribute('href')) link.removeAttribute('href');
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
  }
  return template;
}

function sourcePosition(run, index, edge) {
  if (run.end - run.start === run.node.length) return run.start + index;
  // A decoded entity is one source unit, even if it displays several characters.
  if (index === 0) return run.start;
  if (index === run.node.length) return run.end;
  return edge === 'start' ? run.start : run.end;
}

function textPosition(run, offset, edge) {
  if (run.end - run.start !== run.node.length) return edge === 'start' ? 0 : run.node.length;
  return Math.max(0, Math.min(offset - run.start, run.node.length));
}

export function createTranscriptText(container) {
  let runs = [];
  let byNode = new WeakMap();
  let cachedSource;
  let template;

  function render(source, groups, makeMark) {
    if (source !== cachedSource) {
      template = markdownTemplate(source);
      cachedSource = source;
    }
    const content = template.content.cloneNode(true);
    runs = [];
    byNode = new WeakMap();
    let groupIndex = 0;

    for (const marker of content.querySelectorAll('[data-source-start]')) {
      const {sourceStart, sourceEnd} = marker.dataset;
      const start = Number(sourceStart), end = Number(sourceEnd);
      // Autolinks have one element around their text. Keep it when applying marks.
      const inline = marker.firstElementChild;
      const value = marker.textContent;
      const parts = document.createDocumentFragment();

      function append(text, from, to, annotations = []) {
        if (!text) return;
        const node = document.createTextNode(text);
        const run = {node, start: from, end: to};
        runs.push(run);
        byNode.set(node, run);
        if (annotations.length) {
          const mark = makeMark(annotations);
          mark.append(node);
          parts.append(mark);
        } else {
          parts.append(node);
        }
      }

      while (groups[groupIndex]?.end <= start) groupIndex++;
      if (value.length === end - start) {
        let at = start;
        for (let i = groupIndex; i < groups.length && groups[i].start < end; i++) {
          const group = groups[i];
          const from = Math.max(start, group.start), to = Math.min(end, group.end);
          append(value.slice(at - start, from - start), at, from);
          append(value.slice(from - start, to - start), from, to, group.annotations);
          at = to;
        }
        append(value.slice(at - start), at, end);
      } else {
        const covering = new Set();
        for (let i = groupIndex; i < groups.length && groups[i].start < end; i++) {
          groups[i].annotations.forEach(annotation => covering.add(annotation));
        }
        append(value, start, end, [...covering]);
      }
      if (inline) {
        inline.replaceChildren(parts);
        marker.replaceWith(inline);
      } else {
        marker.replaceWith(parts);
      }
    }
    container.replaceChildren(content);
  }

  // All mapped text is in source order. Find the first run after a boundary.
  function firstRun(test) {
    let lo = 0, hi = runs.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (test(runs[mid])) hi = mid;
      else lo = mid + 1;
    }
    return lo;
  }

  function rangeFor(start, end) {
    if (start >= end) return null;
    const from = runs[firstRun(run => run.end > start)];
    const to = runs[firstRun(run => run.start >= end) - 1];
    if (!from || !to || from.start > to.start) return null;
    const range = document.createRange();
    range.setStart(from.node, textPosition(from, start, 'start'));
    range.setEnd(to.node, textPosition(to, end, 'end'));
    return range;
  }

  function offsetAt(node, index, edge) {
    if (!node || !container.contains(node)) return null;
    const run = byNode.get(node);
    if (run) return sourcePosition(run, index, edge);
    // Selections can end on an element boundary or in the whitespace the
    // renderer inserts between blocks. Use the text nearest the selected side.
    const point = document.createRange();
    point.setStart(node, index);
    point.collapse(true);
    const next = firstRun(item => point.comparePoint(item.node, 0) >= 0);
    if (edge === 'start') return runs[next]?.start ?? runs.at(-1)?.end ?? null;
    return runs[next - 1]?.end ?? runs[0]?.start ?? null;
  }

  function step(offset, direction) {
    if (direction > 0) {
      const run = runs[firstRun(item => item.end > offset)];
      if (!run) return offset;
      const at = textPosition(run, offset, 'start');
      const width = run.node.data.codePointAt(at) > 0xffff ? 2 : 1;
      return sourcePosition(run, at + width, 'end');
    }
    const run = runs[firstRun(item => item.start >= offset) - 1];
    if (!run) return offset;
    const at = textPosition(run, offset, 'end');
    const width = at >= 2 && /[\uDC00-\uDFFF]/.test(run.node.data[at - 1]) ? 2 : 1;
    return sourcePosition(run, at - width, 'start');
  }

  function characterAt(offset) {
    const run = runs[firstRun(item => item.end > offset)] || runs.at(-1);
    if (!run) return null;
    const at = Math.min(textPosition(run, offset, 'start'), run.node.length - 1);
    const range = document.createRange();
    range.setStart(run.node, at);
    range.setEnd(run.node, at + 1);
    return range;
  }

  return {render, rangeFor, offsetAt, step, characterAt, get runs() { return runs; }};
}
