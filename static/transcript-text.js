import {apiUrl} from './api.js';
import {mathSyntax, renderMath} from './math.js';
import {compile, parse, postprocess, preprocess} from './micromark.js';

const displayedTokens = new Set([
  'data', 'characterEscape', 'characterReference', 'codeTextData', 'codeFlowValue',
  'htmlTextData', 'htmlFlowData', 'autolinkEmail', 'autolinkProtocol', 'image'
]);
const bufferedTokens = new Set(['definition', 'resource', 'reference', 'codeFencedFence',
  'characterEscape', 'characterReference', 'image']);

const inlineTags = ['i', 'b', 'em', 'strong', 'u', 's', 'sup', 'sub'];
const inlinePattern = new RegExp(`^<(/?)((?:${inlineTags.join('|')}|br))\\s*/?>$`, 'i');

// Pair inline tags only within the same Markdown container, so an unmatched
// tag cannot change the formatting of subsequent paragraphs or code samples.
function inlineMarkup(events, source, bom) {
  const markup = new Map();
  const parents = [];
  const open = [];
  for (const [phase, token] of events) {
    if (phase === 'exit') {
      parents.pop();
      while (open.at(-1)?.parent === token) open.pop();
      continue;
    }
    if (token.type === 'htmlText') {
      const match = inlinePattern.exec(source.slice(token.start.offset + bom, token.end.offset + bom));
      if (match) {
        const tag = match[2].toLowerCase();
        const parent = parents.at(-1);
        if (tag === 'br') {
          if (!match[1]) markup.set(token, '<br>');
        } else if (!match[1]) {
          open.push({token, tag, parent});
        } else if (open.at(-1)?.tag === tag && open.at(-1).parent === parent) {
          markup.set(open.pop().token, `<${tag}>`);
          markup.set(token, `</${tag}>`);
        }
      }
    }
    parents.push(token);
  }
  return markup;
}

// olmOCR embeds HTML tables in Markdown. Rebuild only table structure, never
// passing through arbitrary attributes. Each cell's text keeps its original
// offsets, including separate markers for decoded character references.
function tableMarkup(source, start, end) {
  const block = source.slice(start, end);
  if (!/^\s*<table[\s>]/i.test(block)) return null;
  const textParents = ['td', 'th', 'caption', 'li', ...inlineTags];
  const parents = {
    table: [''], thead: ['table'], tbody: ['table'], tfoot: ['table'],
    tr: ['table', 'thead', 'tbody', 'tfoot'], td: ['tr'], th: ['tr'],
    caption: ['table'], ul: ['td', 'th', 'li'], ol: ['td', 'th', 'li'], li: ['ul', 'ol'],
    br: textParents
  };
  for (const tag of inlineTags) parents[tag] = textParents;
  const tags = new RegExp(`<(/?)(${Object.keys(parents).join('|')})\\b([^<>]*)>`, 'gi');
  const stack = [''];
  const output = [];
  let cursor = 0;
  for (const match of block.matchAll(tags)) {
    const parent = stack.at(-1);
    const text = block.slice(cursor, match.index);
    if (textParents.includes(parent)) {
      for (const part of text.matchAll(/&(?:#\d+|#x[\da-f]+|[a-z]\w*);|[^&<]+|[&<]/gi)) {
        const from = start + cursor + part.index;
        const value = part[0] === '<' ? '&lt;' : part[0] === '&' ? '&amp;' : part[0];
        output.push(`<span data-source-start="${from}" data-source-end="${from + part[0].length}">${value}</span>`);
      }
    } else if (text.trim()) return null;

    const tag = match[2].toLowerCase();
    if (match[1]) {
      if (stack.pop() !== tag) return null;
      output.push(`</${tag}>`);
    } else {
      if (!parents[tag].includes(parent)) return null;
      if (tag !== 'br') stack.push(tag);
      let attrs = '';
      if (tag === 'th' || tag === 'td') {
        for (const attr of ['colspan', 'rowspan']) {
          const span = match[3].match(new RegExp(`\\s${attr}\\s*=\\s*["']?([1-9]\\d?)["']?(?=\\s|$)`, 'i'));
          if (span) attrs += ` ${attr}="${span[1]}"`;
        }
      }
      output.push(`<${tag}${attrs}>`);
    }
    cursor = match.index + match[0].length;
  }
  if (stack.length !== 1 || block.slice(cursor).trim()) return null;
  return `<div class="reading-table">${output.join('')}</div>`;
}

// OCR sometimes puts the filename on the next line, which CommonMark
// treats as two lines of literal text. Keep the original Markdown offsets.
function prepareFigures(content, source) {
  const splitFigure = /!\[([^\]]*)\]\s+\(([^()\n]+\.(?:png|jpe?g|webp|gif))\)(?=\s|$)/iy;
  for (const paragraph of content.querySelectorAll('p')) {
    const first = paragraph.firstElementChild;
    const start = Number(first?.dataset.sourceStart);
    if (!Number.isInteger(start) || !source.startsWith('![', start)) continue;
    splitFigure.lastIndex = start;
    const split = splitFigure.exec(source);
    if (!split) continue;
    const end = splitFigure.lastIndex;
    const last = paragraph.querySelector(':scope > [data-source-end="' + end + '"]');
    if (!last) continue;
    // Leave a following caption, including its source markers, intact.
    const after = last.nextSibling;
    while (first.nextSibling !== after) first.nextSibling.remove();
    first.dataset.sourceEnd = end;
    first.dataset.figure = split[2];
    first.textContent = split[1];
  }
  // Drop the original URL while the template is still inert. Only the
  // project's figure endpoint may supply an image to the live document.
  for (const image of content.querySelectorAll('img')) {
    image.parentElement.dataset.figure = image.getAttribute('src') || '';
    image.replaceWith(document.createTextNode(image.alt));
  }
}

const pageHeading = /^Page\s+(\d+)$/i;
// Require a separator for mixed case to exclude prose like "Figure 1.5 shows ...".
const captionLabel = /^(?:[■▪●]\s*)?(?:FIGURE|FIG\.)\s+\d+(?:\.\d+)*[a-z]?(?=[\s.:–—-]|$)/;
const mixedCaseLabel = /^(?:[■▪●]\s*)?(?:Figure|Fig\.)\s+\d+(?:\.\d+)*[a-z]?[ \t]*(?:\.(?!\d)|[:–—-]|\r?\n|$)/;

// Some OCR pages contain only captions. Avoid guessing which image is
// missing on pages that already have explicit image references.
function prepareCaptions(content, name) {
  let page = 1;
  let captions = [];
  const references = new Map();
  let hasImage = false;
  function finishPage() {
    if (hasImage || page < 1 || page > 300 || captions.length > 99) return;
    captions.forEach((paragraph, index) => {
      paragraph.dataset.caption = new URLSearchParams({name, page, caption: index + 1, count: captions.length});
    });
    // When OCR omitted even the captions, let the server verify the printed
    // number on this page before showing a crop at the first mention.
    if (captions.length || references.size > 12) return;
    for (const [reference, paragraph] of references) {
      const slot = document.createElement('span');
      slot.dataset.caption = new URLSearchParams({name, page, reference});
      slot.dataset.reference = reference;
      paragraph.before(slot);
    }
  }
  for (const block of [...content.children]) {
    const heading = block.tagName === 'H2' && pageHeading.exec(block.textContent.trim());
    if (heading) {
      finishPage();
      page = Number(heading[1]);
      captions = [];
      references.clear();
      hasImage = false;
    } else if (block.querySelector('[data-figure]')) {
      hasImage = true;
    } else if (block.tagName === 'P' && !block.querySelector('code')) {
      const text = block.textContent.trim();
      if (captionLabel.test(text) || mixedCaseLabel.test(text)) captions.push(block);
      const mention = /\b(?:figure|fig\.)\s+(\d{1,4}(?:\.\d{1,4}){0,3})\b(?!\.\d)/gi;
      for (const match of text.matchAll(mention)) {
        if (!references.has(match[1])) references.set(match[1], block);
      }
    }
  }
  finishPage();
}

function figureImage(name, path, page, alt) {
  let src;
  try { src = decodeURIComponent(path).replace(/^\.\//, ''); }
  catch { return null; }
  if (!name || !/\.(?:png|jpe?g|webp|gif)$/i.test(src) || /[:\\?#]/.test(src)
      || src.split('/').some(part => !part || part.startsWith('.'))) return null;
  const image = document.createElement('img');
  image.alt = alt;
  image.loading = 'lazy';
  image.decoding = 'async';
  // Reserve the crop's space while loading so the reading position is stable.
  const box = /^page_(?:\d{1,3}_)?\d{1,4}_\d{1,4}_(\d{1,4})_(\d{1,4})\.png$/.exec(src);
  if (box && +box[1] && +box[2] && +box[1] <= 2048 && +box[2] <= 2048) {
    image.width = Number(box[1]);
    image.height = Number(box[2]);
    // A layout-corrected figure may be much wider than the original OCR box.
    image.addEventListener('load', () => {
      image.width = image.naturalWidth;
      image.height = image.naturalHeight;
    }, {once: true});
  }
  image.src = apiUrl('/api/figure?' + new URLSearchParams({name, src, page}));
  return image;
}

function markdownTemplate(source) {
  const bom = source.startsWith('\uFEFF') ? 1 : 0;
  let replaced = null;
  const parser = parse({extensions: [mathSyntax(source, bom)]});
  const events = postprocess(parser.document().write(preprocess()(source, undefined, true)));
  const formulas = new Map();
  const inline = inlineMarkup(events, source, bom);
  const marked = [];
  let buffered = null;
  for (const event of events) {
    const [phase, token, context] = event;
    if (replaced) {
      if (phase === 'exit' && token === replaced) replaced = null;
      continue;
    }
    if (token.type === 'transcriptMath' && buffered) {
      // Alt text is part of an HTML attribute, never a place for markup.
      marked.push([phase, {...token, type: 'data'}, context]);
      continue;
    }
    if (!buffered && phase === 'enter' && (token.type === 'htmlFlow' || inline.has(token))) {
      const markup = inline.get(token) ?? tableMarkup(source, token.start.offset + bom, token.end.offset + bom);
      if (markup) {
        replaced = token;
        const replacement = {...token, type: 'transcriptMarkup', markup, block: token.type === 'htmlFlow'};
        marked.push(['enter', replacement, context], ['exit', replacement, context]);
        continue;
      }
    }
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
  const template = document.createElement('template');
  template.innerHTML = compile({htmlExtensions: [{
    enter: {
      transcriptMath(token) {
        const start = token.start.offset + bom;
        formulas.set(start, token.formula);
        this.raw(`<span data-formula data-source-start="${start}" data-source-end="${token.end.offset + bom}"></span>`);
      },
      transcriptMarkup(token) {
        if (token.block) this.lineEndingIfNeeded();
        this.raw(token.markup);
      },
      transcriptSource(token) {
        this.raw(`<span data-source-start="${token.start.offset + bom}" data-source-end="${token.end.offset + bom}">`);
      }
    },
    exit: {
      transcriptSource() { this.raw('</span>'); }
    }
  }]})(marked);

  prepareFigures(template.content, source);
  for (const marker of template.content.querySelectorAll('[data-formula]')) {
    const start = Number(marker.dataset.sourceStart);
    renderMath(marker, formulas.get(start), source.slice(start, Number(marker.dataset.sourceEnd)));
  }
  for (const link of template.content.querySelectorAll('a')) {
    if (!link.getAttribute('href')) link.removeAttribute('href');
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
  }
  return template;
}

// --- parts of an equation ----------------------------------------------------
// A typeset formula is a tree, not a line of text, and its symbols are not in
// source order. Each element that came from the TeX carries its Markdown
// offsets (see math.js). A selection inside a formula covers a unit that is
// whole TeX by itself: one element (a symbol, a scripted atom, a fraction) or
// a run of neighbours in a row, such as the a + b inside \left( \right).

// Elements whose children sit side by side in source order.
const rows = new Set(['mrow', 'mstyle', 'mpadded', 'mphantom', 'msqrt', 'menclose', 'merror', 'mtd']);

function mathParts(marker) {
  return [...marker.querySelectorAll('[data-from]')].map(element => ({
    element, from: Number(element.getAttribute('data-from')), to: Number(element.getAttribute('data-to'))
  }));
}

// Generated pieces (a fence, an accent's bar) have no TeX of their own.
// Others span the TeX of what they contain.
function extentOf(element) {
  if (element.hasAttribute('data-from')) {
    return {from: Number(element.getAttribute('data-from')), to: Number(element.getAttribute('data-to'))};
  }
  let from = Infinity, to = -Infinity;
  for (const part of element.querySelectorAll('[data-from]')) {
    from = Math.min(from, Number(part.getAttribute('data-from')));
    to = Math.max(to, Number(part.getAttribute('data-to')));
  }
  return from < to ? {from, to} : null;
}

// The outermost parts lying wholly between two offsets, in document order.
// Parts are in tree order, so whatever an accepted part contains follows it.
function partsWithin(run, start, end) {
  const outer = [];
  for (const part of run.parts) {
    if (part.from < start || part.to > end) continue;
    if (outer.length && outer.at(-1).element.contains(part.element)) continue;
    outer.push(part);
  }
  return outer;
}

function textEdge(element, last) {
  const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
  let node = walker.nextNode();
  if (last) while (walker.nextNode()) node = walker.currentNode;
  return node;
}

// An element is marked once, by the outermost part each code covers. Marks
// nest, so a part inside another coded part shows both. Its card lists every
// code on it, the formula's own included.
function markParts(run, partial, whole, makeMark) {
  const covers = (annotation, part) => annotation.start <= part.from && annotation.end >= part.to;
  const byElement = new Map(run.parts.map(part => [part.element, part]));
  for (const part of run.parts) {
    const covering = partial.filter(annotation => covers(annotation, part));
    if (!covering.length) continue;
    const parent = byElement.get(part.element.parentElement?.closest('[data-from]'));
    const own = parent ? covering.filter(annotation => !covers(annotation, parent)) : covering;
    if (!own.length) continue;
    const mark = makeMark([...covering, ...whole]);
    for (const {name, value} of mark.attributes) {
      if (name === 'class') part.element.classList.add(...mark.classList);
      else if (name !== 'style') part.element.setAttribute(name, value);
    }
    part.element.style.cssText = makeMark(own).style.cssText;
  }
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

const inlineTag = new RegExp(`</?(?:${inlineTags.join('|')})\\s*>`, 'gi');
const FORMULA = '\uFFFC';
const segmenter = globalThis.Intl?.Segmenter && new Intl.Segmenter(undefined, {granularity: 'word'});

// Where words start or end in some displayed text, as indexes. Punctuation
// touching a word can be taken with it or left out ("first" or "first."), and
// a hyphenated word stays whole.
function wordEdges(text, edge) {
  const found = new Set();
  for (const {0: chunk, index} of text.matchAll(/\S+/g)) found.add(edge === 'start' ? index : index + chunk.length);
  const words = segmenter
    ? [...segmenter.segment(text)].filter(item => item.isWordLike || item.segment.includes(FORMULA))
      .map(item => [item.index, item.index + item.segment.length])
    : [...text.matchAll(/\uFFFC|[\p{L}\p{N}\p{M}]+(?:['’][\p{L}\p{N}\p{M}]+)*/gu)]
      .map(match => [match.index, match.index + match[0].length]);
  for (const [start, end] of words) {
    const at = edge === 'start' ? start : end;
    const hyphen = edge === 'start' ? at - 1 : at;
    if (!/^[\p{L}\p{N}][-‐‑][\p{L}\p{N}]$/u.test(text.slice(hyphen - 1, hyphen + 2))) found.add(at);
  }
  return [...found].sort((a, b) => a - b);
}

export function createTranscriptText(container) {
  let runs = [];
  let byNode = new WeakMap();
  let cachedSource;
  let cachedName;
  let cachedPdf;
  const figures = new Map();
  let template;

  function render(source, groups, makeMark, name, hasPdf = false, initialPage = 1) {
    if (source !== cachedSource || name !== cachedName || hasPdf !== cachedPdf) {
      template = markdownTemplate(source);
      if (hasPdf) prepareCaptions(template.content, name);
      cachedSource = source;
      cachedName = name;
      cachedPdf = hasPdf;
      figures.clear();
    }
    const content = template.content.cloneNode(true);
    for (const slot of content.querySelectorAll('[data-caption]')) {
      const key = slot.dataset.caption;
      if (!figures.has(key)) {
        const image = document.createElement('img');
        image.alt = slot.dataset.reference ? 'Figure ' + slot.dataset.reference : '';
        image.loading = 'lazy';
        image.decoding = 'async';
        image.onerror = () => {
          if (figures.get(key) !== image) return;
          figures.set(key, null);
          image.remove();
        };
        // Hold its height from here on, so repainting the text cannot collapse it.
        image.addEventListener('load', () => {
          image.width = image.naturalWidth;
          image.height = image.naturalHeight;
        }, {once: true});
        figures.set(key, image);
        image.src = apiUrl('/api/figure?' + key);
      }
      if (figures.get(key)) slot.prepend(figures.get(key));
    }
    runs = [];
    byNode = new WeakMap();
    let groupIndex = 0;

    let page = initialPage;
    for (const marker of content.querySelectorAll('h2, [data-source-start]')) {
      if (marker.tagName === 'H2') {
        const heading = pageHeading.exec(marker.textContent.trim());
        if (heading) page = Number(heading[1]);
        continue;
      }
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
      if (marker.dataset.math) {
        // One run for the whole equation, delimiters included. Its parts map
        // a selection or a coded span inside it to source offsets.
        const node = textEdge(marker, false);
        if (!node) continue;
        const run = {node, last: textEdge(marker, true), start, end, math: marker, parts: mathParts(marker)};
        runs.push(run);
        byNode.set(marker, run);
        const touching = new Set();
        for (let i = groupIndex; i < groups.length && groups[i].start < end; i++) {
          groups[i].annotations.forEach(annotation => touching.add(annotation));
        }
        // Coding that covers only part of the formula marks those elements.
        // Anything that maps to no whole element marks the formula.
        const whole = [], partial = [];
        for (const annotation of touching) {
          const inside = annotation.start > start || annotation.end < end;
          (inside && partsWithin(run, annotation.start, annotation.end).length ? partial : whole).push(annotation);
        }
        if (partial.length) markParts(run, partial, whole, makeMark);
        if (whole.length) {
          const mark = makeMark(whole);
          marker.before(mark);
          mark.append(marker);
        }
        continue;
      }
      if (marker.dataset.figure) {
        // Reuse loaded crops when a coding change repaints the text.
        const image = figures.get(start) || figureImage(name, marker.dataset.figure, page, value);
        if (image) {
          figures.set(start, image);
          const coded = groups[groupIndex]?.start < end;
          image.onerror = () => {
            if (figures.get(start) !== image) return;
            figures.delete(start);
            if (coded) image.remove();
            else image.replaceWith(value || 'Figure unavailable');
          };
          if (!coded) {
            marker.replaceWith(image);
            continue;
          }
          // Keep previously coded image descriptions visible and selectable.
          marker.before(image);
        }
      }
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
    // Inside a formula, begin and end in the text of its outermost parts so
    // the range has a caret position to anchor a popover on.
    const first = from.math && from.start < start ? partsWithin(from, start, end)[0] : null;
    const last = to.math && end < to.end ? partsWithin(to, start, end).at(-1) : null;
    const firstText = first && textEdge(first.element, false);
    const lastText = last && textEdge(last.element, true);
    if (firstText) range.setStart(firstText, 0);
    else if (first) range.setStartBefore(first.element);
    else range.setStart(from.node, from.math ? 0 : textPosition(from, start, 'start'));
    if (lastText) range.setEnd(lastText, lastText.length);
    else if (last) range.setEndAfter(last.element);
    else if (to.math) range.setEnd(to.last, to.last.length);
    else range.setEnd(to.node, textPosition(to, end, 'end'));
    return range;
  }

  // The formula an offset falls strictly inside, past its opening delimiter.
  function mathRunAt(offset) {
    const run = runs[firstRun(item => item.end > offset)];
    return run?.math && run.start < offset ? run : null;
  }

  function mathRunOf(node) {
    const element = node.nodeType === Node.ELEMENT_NODE ? node : node.parentElement;
    return byNode.get(element?.closest('[data-math]')) ?? null;
  }

  // The part a boundary inside a formula touches, or null for the formula's
  // own wrapping.
  function partAt(run, node, index, edge) {
    let target = node;
    if (node.nodeType === Node.ELEMENT_NODE) target = node.childNodes[edge === 'start' ? index : index - 1] ?? node;
    const element = target.nodeType === Node.ELEMENT_NODE ? target : target.parentElement;
    const part = element?.closest('[data-from]');
    return part && run.math.contains(part) ? extentOf(part) : null;
  }

  // The smallest whole-TeX unit holding start..end inside one formula. All of
  // its content means the formula, delimiters included.
  function mathUnit(run, start, end, larger = false) {
    let cover = null;
    for (const part of run.parts) {
      if (part.from > start || part.to < end || (larger && part.from === start && part.to === end)) continue;
      if (!cover || part.to - part.from <= cover.to - cover.from) cover = part;
    }
    if (!cover) return {start: run.start, end: run.end};
    let unit = {start: cover.from, end: cover.to};
    if (!larger && rows.has(cover.element.localName)) {
      // Narrow to the neighbours touched, unless the selection takes in the
      // row's own TeX around them, such as \left( or a brace.
      const kids = [...cover.element.children].map(extentOf).filter(Boolean);
      const touched = kids.filter(kid => kid.to > start && kid.from < end);
      if (touched.length && start >= kids[0].from && end <= kids.at(-1).to) {
        unit = {start: touched[0].from, end: touched.at(-1).to};
      }
    }
    const content = run.parts[0];
    if (unit.start <= content.from && unit.end >= content.to) return {start: run.start, end: run.end};
    return unit;
  }

  // Widen a span so it never cuts a formula's TeX in two: one that runs out of
  // a formula takes all of it, one within a formula takes a whole unit.
  function snap(start, end) {
    const first = mathRunAt(start), last = mathRunAt(end);
    if (first && first === last) return mathUnit(first, start, end);
    return {start: first ? first.start : start, end: last ? last.end : end};
  }

  // Source offsets for a DOM range, snapped as above, or null. `math` says the
  // span is all or part of one formula, whose typeset text is out of order.
  function spanFor(range) {
    let start = offsetAt(range.startContainer, range.startOffset, 'start');
    let end = offsetAt(range.endContainer, range.endOffset, 'end');
    if (start === null || end === null || start >= end) return null;
    ({start, end} = snap(start, end));
    const run = runs[firstRun(item => item.end > start)];
    return {start, end, math: Boolean(run?.math && run.start <= start && end <= run.end)};
  }

  // The unit for a tap on a node in a formula, and the next one out from a
  // span: from a symbol to its script, fraction and on to the formula.
  function mathUnitAt(node) {
    const run = node && container.contains(node) ? mathRunOf(node) : null;
    if (!run) return null;
    const element = node.nodeType === Node.ELEMENT_NODE ? node : node.parentElement;
    const part = element.closest('[data-from]');
    if (!part || !run.math.contains(part)) return {start: run.start, end: run.end};
    const {from, to} = extentOf(part);
    return mathUnit(run, from, to);
  }

  // Null once the span is the whole formula, or is not inside one.
  function widen(start, end) {
    const run = mathRunAt(start);
    return run && end <= run.end ? mathUnit(run, start, end, true) : null;
  }

  function offsetAt(node, index, edge) {
    if (!node || !container.contains(node)) return null;
    const run = byNode.get(node);
    const math = run?.math ? run : mathRunOf(node);
    if (math) {
      const part = partAt(math, node, index, edge);
      if (!part) return edge === 'start' ? math.start : math.end;
      // A boundary at the far end of a symbol's text takes none of it.
      const past = node.nodeType === Node.TEXT_NODE && node.length > 0
        && index === (edge === 'start' ? node.length : 0);
      return (edge === 'start') !== past ? part.from : part.to;
    }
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
      if (run.math) return run.end;
      const at = textPosition(run, offset, 'start');
      const width = run.node.data.codePointAt(at) > 0xffff ? 2 : 1;
      return sourcePosition(run, at + width, 'end');
    }
    const run = runs[firstRun(item => item.start >= offset) - 1];
    if (!run) return offset;
    if (run.math) return run.start;
    const at = textPosition(run, offset, 'end');
    const width = at >= 2 && /[\uDC00-\uDFFF]/.test(run.node.data[at - 1]) ? 2 : 1;
    return sourcePosition(run, at - width, 'start');
  }

  // Whether a run continues the line of text before it. Formatting can change
  // within a word; a new line, table cell or <br> always ends one.
  function continues(index) {
    const gap = cachedSource.slice(runs[index - 1].end, runs[index].start);
    return !/[\n<|]/.test(gap.replace(inlineTag, ''));
  }

  function wordEdgesIn(from, to, edge) {
    const bases = [];
    let text = '';
    for (let i = from; i < to; i++) {
      bases.push(text.length);
      text += runs[i].math ? FORMULA : runs[i].node.data;
    }
    let at = 0;
    return wordEdges(text, edge).map(index => {
      while (at + 1 < bases.length && (edge === 'start' ? bases[at + 1] <= index : bases[at + 1] < index)) at++;
      const run = runs[from + at];
      if (run.math) return edge === 'start' ? run.start : run.end;
      return sourcePosition(run, index - bases[at], edge);
    });
  }

  // The nearest places a span can start (or end) on a whole word, at or before
  // an offset and at or after it. Null where there is none. An offset inside a
  // formula stays as it is: its parts are not words.
  function wordStops(offset, edge) {
    if (!runs.length || mathRunAt(offset)) return {before: offset, after: offset};
    let from = Math.min(firstRun(run => run.end >= offset), runs.length - 1);
    let to = from + 1;
    while (from > 0 && continues(from)) from--;
    while (to < runs.length && continues(to)) to++;
    const stops = wordEdgesIn(from, to, edge);
    let before = stops.findLast(stop => stop <= offset) ?? null;
    let after = stops.find(stop => stop >= offset) ?? null;
    while (before === null && from > 0) {
      const end = from--;
      while (from > 0 && continues(from)) from--;
      before = wordEdgesIn(from, end, edge).at(-1) ?? null;
    }
    while (after === null && to < runs.length) {
      const start = to++;
      while (to < runs.length && continues(to)) to++;
      after = wordEdgesIn(start, to, edge)[0] ?? null;
    }
    return {before, after};
  }

  function characterAt(offset) {
    const run = runs[firstRun(item => item.end > offset)] || runs.at(-1);
    if (!run) return null;
    const range = document.createRange();
    if (run.math) {
      range.selectNodeContents(run.math);
      return range;
    }
    const at = Math.min(textPosition(run, offset, 'start'), run.node.length - 1);
    range.setStart(run.node, at);
    range.setEnd(run.node, at + 1);
    return range;
  }

  // Every figure the rendered document shows, loaded or not, as absolute URLs.
  function figureSources() {
    return [...new Set([...figures.values()].filter(Boolean).map(image => image.src))];
  }

  return {render, rangeFor, offsetAt, spanFor, snap, mathUnitAt, widen, step, wordStops, characterAt,
    figureSources, get runs() { return runs; }};
}
