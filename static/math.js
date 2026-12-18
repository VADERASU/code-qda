import {render} from './katex.js';

// Match in micromark's text tokenizer, before Markdown can consume TeX
// escapes, emphasis or links. Code spans and fenced blocks bypass it.
function expression(source, start) {
  const text = source.slice(start, start + 8192);
  let match;
  let display = false;
  let pasted = false;
  if (text.startsWith('\\[')) {
    match = /^\\\[([\s\S]+?)\\\]/d.exec(text);
    display = true;
  } else if (text.startsWith('\\(')) {
    match = /^\\\(([\s\S]+?)\\\)/d.exec(text);
  } else if (text.startsWith('$$')) {
    match = /^\$\$([\s\S]+?)\$\$/d.exec(text);
    display = true;
  } else if (text.startsWith('$') && source[start - 1] !== '$') {
    // A space just inside either delimiter usually means currency.
    match = /^\$(?!\s)((?:\\\$|[^$\r\n])+?)(?<!\s)\$(?![\d$])/d.exec(text);
  } else if (text.startsWith('[')) {
    // Some pasted equations have Markdown hard breaks after the opening
    // bracket and the formula, plus escaped subscript markers.
    match = /^\[\\?[ \t]*\r?\n([\s\S]+?)\\?[ \t]*\r?\n\]/d.exec(text);
    if (!match || !/\\[a-z]+/i.test(match[1])) return null;
    pasted = true;
    display = true;
  }
  if (!match || !match[1].trim()) return null;
  // Keep where each TeX character sits in the source, so a part of the
  // typeset formula maps back to the Markdown it came from.
  const raw = match[1];
  const first = start + match.indices[1][0] + raw.length - raw.trimStart().length;
  const body = raw.trim();
  let tex = '';
  const at = [];
  for (let i = 0; i < body.length; i++) {
    if (pasted && body.startsWith('\\_{', i)) continue;
    tex += body[i];
    at.push(first + i);
  }
  return {end: start + match[0].length, tex, at, display};
}

export function mathSyntax(source, bom) {
  const math = {
    name: 'transcriptMath',
    tokenize(effects, ok, nok) {
      const formula = expression(source, this.now().offset + bom);
      if (!formula) return nok;
      effects.enter('transcriptMath', {formula});
      effects.enter('mathLine');
      const consume = code => {
        if (code === null) return nok(code);
        // Micromark splits paragraphs into chunks at each line ending.
        // Give it one leaf token per break without printing it as text.
        effects.consume(code);
        if (code < -2) {
          effects.exit('mathLine');
          effects.enter('mathLine');
        }
        const offset = this.now().offset + bom;
        if (offset < formula.end) return consume;
        if (offset !== formula.end) return nok;
        effects.exit('mathLine');
        effects.exit('transcriptMath');
        return ok;
      };
      return consume;
    }
  };
  return {text: {36: math, 91: math, 92: math}}; // $, [, \
}

// KaTeX (patched, see tools/vendor-katex.mjs) marks each element with the TeX
// it was built from. Turn those into Markdown offsets, data-from and data-to,
// without the spaces a control word swallows after itself.
function locateParts(marker, {tex, at}) {
  // The top row stands for all of the TeX between the delimiters.
  const top = marker.querySelector('semantics > *');
  if (top) top.setAttribute('data-loc', `0 ${tex.length}`);
  for (const element of marker.querySelectorAll('[data-loc]')) {
    let [start, end] = element.getAttribute('data-loc').split(' ').map(Number);
    element.removeAttribute('data-loc');
    while (start < end && /\s/.test(tex[start])) start++;
    while (end > start && /\s/.test(tex[end - 1])) end--;
    if (!(start < end && end <= tex.length)) continue;
    element.setAttribute('data-from', at[start]);
    element.setAttribute('data-to', at[end - 1] + 1);
  }
}

export function renderMath(marker, formula, original) {
  try {
    render(formula.tex, marker, {
      displayMode: formula.display, output: 'mathml', trust: false,
      maxExpand: 500, maxSize: 20, strict: 'ignore', throwOnError: true
    });
    // The reader already retains the TeX. Avoid duplicate text on copy.
    marker.querySelector('annotation')?.remove();
    locateParts(marker, formula);
    marker.dataset.math = formula.display ? 'display' : 'inline';
  } catch {
    // Keep malformed OCR and unsupported commands readable and selectable.
    marker.textContent = original;
  }
}
