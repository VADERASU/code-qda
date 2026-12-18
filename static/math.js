import {render} from './katex.js';

// Match in micromark's text tokenizer, before Markdown can consume TeX
// escapes, emphasis or links. Code spans and fenced blocks bypass it.
function expression(source, start) {
  const text = source.slice(start, start + 8192);
  let match;
  let display = false;
  if (text.startsWith('\\[')) {
    match = /^\\\[([\s\S]+?)\\\]/.exec(text);
    display = true;
  } else if (text.startsWith('\\(')) {
    match = /^\\\(([\s\S]+?)\\\)/.exec(text);
  } else if (text.startsWith('$$')) {
    match = /^\$\$([\s\S]+?)\$\$/.exec(text);
    display = true;
  } else if (text.startsWith('$') && source[start - 1] !== '$') {
    // A space just inside either delimiter usually means currency.
    match = /^\$(?!\s)((?:\\\$|[^$\r\n])+?)(?<!\s)\$(?![\d$])/.exec(text);
  } else if (text.startsWith('[')) {
    // Some pasted equations have Markdown hard breaks after the opening
    // bracket and the formula, plus escaped subscript markers.
    match = /^\[\\?[ \t]*\r?\n([\s\S]+?)\\?[ \t]*\r?\n\]/.exec(text);
    if (!match || !/\\[a-z]+/i.test(match[1])) return null;
    match[1] = match[1].replace(/\\_(?=\{)/g, '_');
    display = true;
  }
  if (!match || !match[1].trim()) return null;
  return {end: start + match[0].length, tex: match[1].trim(), display};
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

export function renderMath(marker, formula, original) {
  try {
    render(formula.tex, marker, {
      displayMode: formula.display, output: 'mathml', trust: false,
      maxExpand: 500, maxSize: 20, strict: 'ignore', throwOnError: true
    });
    // The reader already retains the TeX. Avoid duplicate text on copy.
    marker.querySelector('annotation')?.remove();
    marker.dataset.math = formula.display ? 'display' : 'inline';
  } catch {
    // Keep malformed OCR and unsupported commands readable and selectable.
    marker.textContent = original;
  }
}
