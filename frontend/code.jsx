import React from "react";
import Prism from "prismjs";
// Register the languages before CodeBlock runs. The order matters: a grammar
// may extend another one (cpp extends c, tsx extends jsx and typescript, php
// extends markup-templating), so the dependency comes first.
import "prismjs/components/prism-markup-templating";
import "prismjs/components/prism-javascript";
import "prismjs/components/prism-jsx";
import "prismjs/components/prism-typescript";
import "prismjs/components/prism-tsx";
import "prismjs/components/prism-python";
import "prismjs/components/prism-go";
import "prismjs/components/prism-rust";
import "prismjs/components/prism-java";
import "prismjs/components/prism-c";
import "prismjs/components/prism-cpp";
import "prismjs/components/prism-csharp";
import "prismjs/components/prism-ruby";
import "prismjs/components/prism-php";
import "prismjs/components/prism-swift";
import "prismjs/components/prism-kotlin";
import "prismjs/components/prism-bash";
import "prismjs/components/prism-json";
import "prismjs/components/prism-yaml";
import "prismjs/components/prism-sql";

// The dashboard highlights code itself; stop Prism from also rewriting every
// language-* element after the first frame.
Prism.manual = true;

const ALIASES = {
  js: "javascript", mjs: "javascript", cjs: "javascript", node: "javascript",
  ts: "typescript", mts: "typescript", cts: "typescript",
  py: "python", python3: "python",
  rb: "ruby",
  sh: "bash", shell: "bash", zsh: "bash", console: "bash",
  yml: "yaml",
  "c++": "cpp", cc: "cpp", cxx: "cpp", hpp: "cpp", hh: "cpp", hxx: "cpp",
  h: "c",
  cs: "csharp", "c#": "csharp",
  rs: "rust",
  golang: "go",
  html: "markup", htm: "markup", xml: "markup", svg: "markup", vue: "markup",
  kt: "kotlin", kts: "kotlin",
  jsonc: "json", json5: "json",
  psql: "sql", postgres: "sql", postgresql: "sql",
  text: null, plaintext: null, plain: null, txt: null, none: null,
};

const EXTENSIONS = {
  ".js": "javascript", ".mjs": "javascript", ".cjs": "javascript",
  ".jsx": "jsx",
  ".ts": "typescript", ".mts": "typescript", ".cts": "typescript",
  ".tsx": "tsx",
  ".py": "python", ".pyi": "python",
  ".go": "go",
  ".rs": "rust",
  ".java": "java",
  ".c": "c", ".h": "c",
  ".cc": "cpp", ".cpp": "cpp", ".cxx": "cpp", ".hpp": "cpp", ".hh": "cpp", ".hxx": "cpp",
  ".cs": "csharp",
  ".rb": "ruby",
  ".php": "php",
  ".swift": "swift",
  ".kt": "kotlin", ".kts": "kotlin",
  ".sh": "bash", ".bash": "bash", ".zsh": "bash",
  ".json": "json", ".jsonc": "json", ".json5": "json",
  ".yml": "yaml", ".yaml": "yaml",
  ".sql": "sql",
  ".html": "markup", ".htm": "markup", ".xml": "markup", ".svg": "markup",
  ".css": "css",
};

const DIFF_META = /^(?:diff --git |index |new file mode |deleted file mode |old mode |new mode |similarity index |dissimilarity index |rename from |rename to |copy from |copy to |Binary files |GIT binary patch|\\ No newline at end of file)/;

/** Resolve a fence language to a registered Prism grammar, or null. */
export function normalizeLanguage(language) {
  if (!language) return null;
  const name = String(language).trim().toLowerCase();
  if (!name) return null;
  if (Object.prototype.hasOwnProperty.call(ALIASES, name)) return ALIASES[name];
  return Prism.languages[name] ? name : null;
}

/** True when an unlabelled block is probably a unified diff rather than code. */
export function looksLikeDiff(text) {
  const lines = String(text).split("\n");
  if (lines.some(line => /^diff --git /.test(line))) return true;
  const hunk = lines.some(line => /^@@ -\d/.test(line));
  const change = lines.some(line => /^[+-](?![+-])/.test(line));
  return hunk && change;
}

/** Pick a grammar from the file path in a unified diff header. */
export function diffLanguage(lines) {
  let path = null;
  for (const line of lines) {
    if (line.startsWith("+++ ")) {
      const value = line.slice(4).split("\t")[0].trim();
      if (value && value !== "/dev/null") { path = value; break; }
    }
  }
  if (!path) {
    for (const line of lines) {
      if (line.startsWith("--- ")) {
        const value = line.slice(4).split("\t")[0].trim();
        if (value && value !== "/dev/null") { path = value; break; }
      }
    }
  }
  if (!path) return null;
  path = path.replace(/^[ab]\//, "");
  const dot = path.lastIndexOf(".");
  return dot === -1 ? null : EXTENSIONS[path.slice(dot).toLowerCase()] || null;
}

/** Split a unified diff into rows with a type, gutter marker and bare code. */
export function diffRows(text) {
  return String(text).replace(/\r\n/g, "\n").split("\n").map(raw => {
    const line = raw.replace(/\r$/, "");
    if (/^@@/.test(line)) return { type: "hunk", marker: "", content: line };
    if (DIFF_META.test(line) || line.startsWith("--- ") || line.startsWith("+++ ")) {
      return { type: "meta", marker: "", content: line };
    }
    if (line.startsWith("+")) return { type: "add", marker: "+", content: line.slice(1) };
    if (line.startsWith("-")) return { type: "del", marker: "-", content: line.slice(1) };
    if (line.startsWith(" ")) return { type: "context", marker: " ", content: line.slice(1) };
    return { type: "context", marker: "", content: line };
  });
}

function renderTokens(tokens) {
  return tokens.map((token, index) => {
    if (typeof token === "string") return token;
    const classes = ["token", token.type];
    if (token.alias) {
      classes.push(...(Array.isArray(token.alias) ? token.alias : [token.alias]));
    }
    const content = Array.isArray(token.content) ? renderTokens(token.content) : String(token.content);
    return <span key={index} className={classes.join(" ")}>{content}</span>;
  });
}

function tokenize(code, language) {
  const grammar = language && Prism.languages[language];
  return grammar ? Prism.tokenize(code, grammar) : [code];
}

function CodeLines({ code, language }) {
  return <pre className="code-block"><code>{renderTokens(tokenize(code, language))}</code></pre>;
}

function DiffLines({ code, language }) {
  const rows = diffRows(code);
  const grammar = language || diffLanguage(rows.map(row => row.content));
  return <pre className="code-block code-diff"><code>
    {rows.map((row, index) => {
      const tokens = row.type === "hunk" || row.type === "meta"
        ? [row.content]
        : tokenize(row.content, grammar);
      return <span key={index} className={`diff-line diff-${row.type}`}>
        {row.marker && <span className="diff-marker">{row.marker}</span>}
        {renderTokens(tokens)}
      </span>;
    })}
  </code></pre>;
}

/**
 * Fenced code from markdown. A `diff` fence, or an unlabelled block that looks
 * like one, colours added and removed rows and still highlights the code that
 * follows each + or -.
 */
export function CodeBlock({ code, language }) {
  const name = language ? String(language).trim().toLowerCase() : "";
  if (name === "diff" || name === "patch" || (!normalizeLanguage(name) && looksLikeDiff(code))) {
    return <DiffLines code={code} language={null}/>;
  }
  return <CodeLines code={code} language={normalizeLanguage(name)}/>;
}
