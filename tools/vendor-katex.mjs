// Rebuild static/katex.js from a KaTeX release, with one change: each MathML
// element records the stretch of TeX it came from, so the reader can select,
// code and highlight part of an equation (see static/math.js).
//
//   npm pack katex@0.16.47 && tar xzf katex-0.16.47.tgz
//   node tools/vendor-katex.mjs package > static/katex.js
//
// Needs Node and npx (for terser). Every patch must match exactly once, so a
// new KaTeX release that moves the code fails here instead of shipping a
// bundle without source locations.
import {execFileSync} from 'node:child_process';
import {readFileSync} from 'node:fs';
import {join} from 'node:path';

const [packageDir] = process.argv.slice(2);
if (!packageDir) {
  console.error('usage: node tools/vendor-katex.mjs <unpacked katex package dir>');
  process.exit(2);
}
const {version} = JSON.parse(readFileSync(join(packageDir, 'package.json'), 'utf8'));
let source = readFileSync(join(packageDir, 'dist', 'katex.mjs'), 'utf8');

function patch(name, before, after) {
  const count = source.split(before).length - 1;
  if (count !== 1) throw new Error(`${name}: expected one match, found ${count}`);
  source = source.replace(before, () => after);
}

// The parser keeps the token it consumed last, so a command or a scripted
// atom can be given a location that runs to the end of its last argument.
patch('consume',
  `  consume() {
    this.nextToken = null;
  }`,
  `  consume() {
    this.consumedToken = this.nextToken;
    this.nextToken = null;
  }`);

patch('parseFunction',
  `    return this.callFunction(func, args, optArgs, token, breakOnTokenText);
  }
  /**
   * Call a function handler`,
  `    var result = this.callFunction(func, args, optArgs, token, breakOnTokenText);
    if (result && !result.loc) {
      result.loc = SourceLocation.range(token, this.consumedToken);
    }
    return result;
  }
  /**
   * Call a function handler`);

patch('parseAtom start',
  `    // \\left(x\\right)^2 work correctly.
    var base = this.parseGroup("atom", breakOnTokenText);`,
  `    // \\left(x\\right)^2 work correctly.
    var firstToken = this.fetch();
    var base = this.parseGroup("atom", breakOnTokenText);`);

// Each pass of the script loop skips spaces first. The atom ends with the
// script before them.
patch('parseAtom loop',
  `    while (true) {
      // Guaranteed in math mode, so eat any spaces first.
      this.consumeSpaces();`,
  `    var atomEnd;
    while (true) {
      atomEnd = this.consumedToken;
      // Guaranteed in math mode, so eat any spaces first.
      this.consumeSpaces();`);

patch('parseAtom supsub',
  `        type: "supsub",
        mode: this.mode,
        base: base,`,
  `        type: "supsub",
        mode: this.mode,
        loc: SourceLocation.range(firstToken, atomEnd),
        base: base,`);

// A macro's own tokens (\ne becomes \not= and more) are placed at the call,
// arguments included, so what it draws maps to what was written. Arguments
// keep their own places.
patch('consumeArgs',
  `      args.push(this.consumeArg(delimiters && delimiters[_i + 1]).tokens);`,
  `      var arg = this.consumeArg(delimiters && delimiters[_i + 1]);
      this.argsEnd = arg.end;
      args.push(arg.tokens);`);

patch('expandOnce',
  `    this.countExpansion(1);
    var tokens = expansion.tokens;
    var args = this.consumeArgs(expansion.numArgs, expansion.delimiters);`,
  `    this.countExpansion(1);
    var tokens = expansion.tokens;
    this.argsEnd = null;
    var args = this.consumeArgs(expansion.numArgs, expansion.delimiters);
    var call = topToken.loc && topToken.loc.lexer.isSource
      ? SourceLocation.range(topToken, this.argsEnd) || topToken.loc : null;
    if (call) {
      tokens = tokens.map(tok => {
        var placed = new Token(tok.text, call);
        placed.noexpand = tok.noexpand;
        placed.treatAsRelax = tok.treatAsRelax;
        return placed;
      });
    }`);

// Only the formula's own text counts. Macro bodies and a \\tag have their own
// lexers, and offsets into those would point at the wrong characters.
patch('parseTree',
  `  var parser = new Parser(toParse, settings);
`,
  `  var parser = new Parser(toParse, settings);
  parser.gullet.lexer.isSource = true;
`);

patch('buildGroup',
  `    return _mathmlGroupBuilders[group.type](group, options);
  } else {`,
  `    var node = _mathmlGroupBuilders[group.type](group, options);
    var loc = group.loc;
    // A group that adds no element of its own (braces, \\mathbf, \\text)
    // returns its body's. The outer group's TeX covers the inner one's.
    if (loc && loc.lexer.isSource && node instanceof MathNode) {
      node.setAttribute("data-loc", loc.start + " " + loc.end);
    }
    return node;
  } else {`);

// Adjacent digits, text runs and a \\not are merged into one element. It
// covers the TeX of everything merged into it.
patch('buildExpression helper',
  `var buildExpression = function buildExpression(expression, options, isOrdgroup) {`,
  `var mergeLoc = function mergeLoc(into, from) {
  var a = into.getAttribute("data-loc");
  var b = from instanceof MathNode && from.getAttribute("data-loc");
  if (!a || !b) return;
  a = a.split(" ").map(Number);
  b = b.split(" ").map(Number);
  into.setAttribute("data-loc", Math.min(a[0], b[0]) + " " + Math.max(a[1], b[1]));
};
var buildExpression = function buildExpression(expression, options, isOrdgroup) {`);

patch('merge mtext',
  `        lastGroup.children.push(..._group.children);
        continue;
        // Concatenate adjacent <mn>s`,
  `        lastGroup.children.push(..._group.children);
        mergeLoc(lastGroup, _group);
        continue;
        // Concatenate adjacent <mn>s`);

patch('merge mn',
  `        lastGroup.children.push(..._group.children);
        continue;
        // Concatenate <mn>...</mn> followed by <mi>.</mi>`,
  `        lastGroup.children.push(..._group.children);
        mergeLoc(lastGroup, _group);
        continue;
        // Concatenate <mn>...</mn> followed by <mi>.</mi>`);

patch('merge number punctuation',
  `        lastGroup.children.push(..._group.children);
        continue;
        // Concatenate <mi>.</mi> followed by <mn>...</mn>`,
  `        lastGroup.children.push(..._group.children);
        mergeLoc(lastGroup, _group);
        continue;
        // Concatenate <mi>.</mi> followed by <mn>...</mn>`);

patch('merge leading punctuation',
  `        _group.children = [...lastGroup.children, ..._group.children];
        groups.pop();`,
  `        _group.children = [...lastGroup.children, ..._group.children];
        mergeLoc(_group, lastGroup);
        groups.pop();`);

patch('merge scripted number',
  `          base.children = [...lastGroup.children, ...base.children];
          groups.pop();`,
  `          base.children = [...lastGroup.children, ...base.children];
          mergeLoc(base, lastGroup);
          mergeLoc(_group, lastGroup);
          groups.pop();`);

patch('merge not',
  `            child.text = child.text.slice(0, 1) + "\\u0338" + child.text.slice(1);
            groups.pop();`,
  `            child.text = child.text.slice(0, 1) + "\\u0338" + child.text.slice(1);
            mergeLoc(_group, lastGroup);
            groups.pop();`);

const minified = execFileSync('npx', ['-y', 'terser@5', '--module', '-c', '-m'], {
  input: source, encoding: 'utf8', maxBuffer: 16 * 1024 * 1024
});
const license = readFileSync(join(packageDir, 'LICENSE'), 'utf8').trim();
process.stdout.write(`// KaTeX ${version} (https://github.com/KaTeX/KaTeX), dist/katex.mjs minified with terser --module -c -m.
// Patched by tools/vendor-katex.mjs: MathML elements carry data-loc="start end" TeX offsets.
/*
${license}
*/
${minified.trim()}
`);
