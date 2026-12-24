import { esc } from "./ui.js";

const ALLOWED_LINK = /^(https?:\/\/|mailto:|#|\/(?!\/)|\.\.?\/)/i;

function inline(raw, options = {}) {
  const tokens = [];
  const stash = (html) => {
    tokens.push(html);
    return `\u0000${tokens.length - 1}\u0000`;
  };
  let text = esc(raw);

  text = text.replace(/`([^`\n]+)`/g, (_match, code) => stash(`<code>${code}</code>`));

  text = text.replace(
    /!\[([^\]]*)\]\(([^)\s]+)(?:\s+&quot;[^)]*&quot;)?\)/g,
    (_match, alt, source) => {
      const clean = source.replace(/^<|>$/g, "");
      const basename = clean.split(/[\\/]/).pop().split(/[?#]/)[0];
      const asset = (options.assets || []).find((item) => item.name === basename);
      if (asset) {
        return stash(
          `<figure class="md-figure"><img src="${esc(asset.url)}" alt="${alt}" loading="lazy">` +
            `<figcaption>${alt || esc(asset.name)}</figcaption></figure>`,
        );
      }
      return stash(`<span class="md-image-missing">[图片：${alt || esc(basename)}]</span>`);
    },
  );

  text = text.replace(
    /\[([^\]]+)\]\(([^)\s]+)(?:\s+&quot;[^)]*&quot;)?\)/g,
    (_match, label, href) => {
      const rawHref = href.replaceAll("&amp;", "&");
      if (!ALLOWED_LINK.test(rawHref)) return label;
      const external = /^https?:\/\//i.test(rawHref);
      return stash(
        `<a href="${href}"${external ? ' target="_blank" rel="noopener noreferrer"' : ""}>${label}</a>`,
      );
    },
  );

  text = text.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
  text = text.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, "$1<em>$2</em>");
  text = text.replace(/~~([^~\n]+)~~/g, "<del>$1</del>");
  text = text.replace(
    /\[((?:SNAP|VER|RPT|AUD|RUN|MON)-[A-Za-z0-9]+|AN\d{6,}|P[123]-[A-Z])\]/g,
    '<span class="cite">[$1]</span>',
  );

  return text.replace(/\u0000(\d+)\u0000/g, (_match, index) => tokens[Number(index)] ?? "");
}

function splitRow(line) {
  let value = line.trim();
  if (value.startsWith("|")) value = value.slice(1);
  if (value.endsWith("|")) value = value.slice(0, -1);
  return value.split("|").map((cell) => cell.trim());
}

function isTableSeparator(line) {
  const cells = splitRow(line);
  return cells.length > 0 && cells.every((cell) => /^:?-{3,}:?$/.test(cell));
}

function alignmentOf(cell) {
  const left = cell.startsWith(":");
  const right = cell.endsWith(":");
  if (left && right) return "center";
  if (right) return "right";
  return "";
}

function listMatch(line) {
  const unordered = line.match(/^\s{0,3}[-+*]\s+(.*)$/);
  if (unordered) return { type: "ul", content: unordered[1] };
  const ordered = line.match(/^\s{0,3}\d+[.)]\s+(.*)$/);
  if (ordered) return { type: "ol", content: ordered[1] };
  return null;
}

function isBlockStart(line, nextLine) {
  return (
    /^\s{0,3}#{1,6}\s+/.test(line) ||
    /^\s{0,3}```/.test(line) ||
    /^\s{0,3}>\s?/.test(line) ||
    /^\s{0,3}([-*_])(?:\s*\1){2,}\s*$/.test(line) ||
    Boolean(listMatch(line)) ||
    (line.includes("|") && nextLine !== undefined && isTableSeparator(nextLine))
  );
}

export function renderMarkdown(markdown, options = {}) {
  const lines = String(markdown || "").replace(/\r\n?/g, "\n").split("\n");
  const html = [];
  let index = 0;

  while (index < lines.length) {
    const line = lines[index];
    if (!line.trim()) {
      index += 1;
      continue;
    }

    if (/^\s{0,3}```/.test(line)) {
      const language = line.trim().slice(3).trim();
      const code = [];
      index += 1;
      while (index < lines.length && !/^\s{0,3}```/.test(lines[index])) {
        code.push(lines[index]);
        index += 1;
      }
      index += 1;
      html.push(
        `<pre class="md-code">${language ? `<span class="md-code-lang">${esc(language)}</span>` : ""}<code>${esc(code.join("\n"))}</code></pre>`,
      );
      continue;
    }

    const heading = line.match(/^\s{0,3}(#{1,6})\s+(.*)$/);
    if (heading) {
      const level = heading[1].length;
      const content = heading[2].replace(/\s+#+\s*$/, "");
      html.push(`<h${level}>${inline(content, options)}</h${level}>`);
      index += 1;
      continue;
    }

    if (/^\s{0,3}([-*_])(?:\s*\1){2,}\s*$/.test(line)) {
      html.push("<hr>");
      index += 1;
      continue;
    }

    if (/^\s{0,3}>\s?/.test(line)) {
      const quoted = [];
      while (index < lines.length && /^\s{0,3}>\s?/.test(lines[index])) {
        quoted.push(lines[index].replace(/^\s{0,3}>\s?/, ""));
        index += 1;
      }
      html.push(`<blockquote>${renderMarkdown(quoted.join("\n"), options)}</blockquote>`);
      continue;
    }

    if (line.includes("|") && index + 1 < lines.length && isTableSeparator(lines[index + 1])) {
      const headers = splitRow(line);
      const separators = splitRow(lines[index + 1]);
      const alignments = headers.map((_cell, cellIndex) =>
        alignmentOf(separators[cellIndex] || "---"),
      );
      index += 2;
      const rows = [];
      while (
        index < lines.length &&
        lines[index].trim() &&
        lines[index].includes("|") &&
        !/^\s{0,3}(#{1,6})\s+/.test(lines[index])
      ) {
        rows.push(splitRow(lines[index]));
        index += 1;
      }
      const head = headers
        .map(
          (cell, cellIndex) =>
            `<th${alignments[cellIndex] ? ` style="text-align:${alignments[cellIndex]}"` : ""}>${inline(cell, options)}</th>`,
        )
        .join("");
      const body = rows
        .map(
          (cells) =>
            `<tr>${headers
              .map(
                (_header, cellIndex) =>
                  `<td${alignments[cellIndex] ? ` style="text-align:${alignments[cellIndex]}"` : ""}>${inline(cells[cellIndex] || "", options)}</td>`,
              )
              .join("")}</tr>`,
        )
        .join("");
      html.push(
        `<div class="md-table-wrap"><table class="md-table"><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>`,
      );
      continue;
    }

    const list = listMatch(line);
    if (list) {
      const type = list.type;
      const items = [];
      while (index < lines.length) {
        const current = listMatch(lines[index]);
        if (!current || current.type !== type) break;
        let content = current.content;
        index += 1;
        while (
          index < lines.length &&
          lines[index].trim() &&
          !listMatch(lines[index]) &&
          !isBlockStart(lines[index], lines[index + 1]) &&
          /^\s{2,}/.test(lines[index])
        ) {
          content += ` ${lines[index].trim()}`;
          index += 1;
        }
        items.push(`<li>${inline(content, options)}</li>`);
      }
      html.push(`<${type}>${items.join("")}</${type}>`);
      continue;
    }

    const paragraph = [];
    while (index < lines.length) {
      const current = lines[index];
      if (!current.trim()) break;
      if (paragraph.length && isBlockStart(current, lines[index + 1])) break;
      paragraph.push(current.trim());
      index += 1;
    }
    html.push(`<p>${inline(paragraph.join(" "), options)}</p>`);
  }

  return html.join("\n");
}
