// Measure text within a passage so a range crossing Markdown blocks does not
// pick up the blocks' full widths. Merge fragments sharing a line.
export function lineRects(range) {
  const {startContainer, endContainer, startOffset, endOffset} = range;
  const fragments = [];
  if (startContainer === endContainer) {
    fragments.push(...range.getClientRects());
  } else {
    const walker = document.createTreeWalker(range.commonAncestorContainer, NodeFilter.SHOW_TEXT);
    const part = document.createRange();
    walker.currentNode = startContainer;
    for (let node = startContainer; node; node = walker.nextNode()) {
      part.setStart(node, node === startContainer ? startOffset : 0);
      part.setEnd(node, node === endContainer ? endOffset : node.length);
      fragments.push(...part.getClientRects());
      if (node === endContainer) break;
    }
  }
  const rects = fragments
    .filter(rect => rect.width > 0 && rect.height > 0)
    .sort((a, b) => a.top - b.top || a.left - b.left);
  const lines = [];
  for (const rect of rects) {
    const line = lines[lines.length - 1];
    if (line && Math.abs(line.top - rect.top) < 2) {
      line.left = Math.min(line.left, rect.left);
      line.right = Math.max(line.right, rect.right);
      line.bottom = Math.max(line.bottom, rect.bottom);
    } else {
      lines.push({top: rect.top, bottom: rect.bottom, left: rect.left, right: rect.right});
    }
  }
  return lines.map(line => ({...line, width: line.right - line.left, height: line.bottom - line.top}));
}
