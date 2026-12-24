import * as esbuild from "esbuild";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const checkOnly = process.argv.includes("--check");
const readSource = name => fs.readFileSync(path.join(here, name), "utf8").replace(/\r\n?/g, "\n");
if (checkOnly) {
  const uiVersion = readSource("version.ts").match(/export\s+const\s+UI_VERSION\s*=\s*["']([^"']+)["']/)?.[1];
  for (const file of ["package.json", "../plugin.json"]) {
    if (!uiVersion || JSON.parse(readSource(file)).version !== uiVersion) {
      throw new Error(`Version mismatch between version.ts and ${file}`);
    }
  }
}
// The bundle is a browser ESM, not a Node program. Keep implicit host names explicit.
const globals = new Set(`
  AbortController Array ArrayBuffer BigInt Boolean CSS Date Element Error Event EventTarget HTMLButtonElement
  HTMLElement HTMLInputElement IntersectionObserver Intl JSON Map Math MutationObserver Number Object Promise RangeError
  RegExp ResizeObserver Set String Symbol TextDecoder TextEncoder TypeError URL URLSearchParams
  Uint8Array WeakMap WeakSet atob btoa cancelAnimationFrame clearInterval clearTimeout console crypto
  decodeURIComponent document encodeURIComponent fetch getComputedStyle globalThis history isNaN
  location matchMedia navigator parseFloat parseInt performance queueMicrotask requestAnimationFrame
  sessionStorage setInterval setTimeout structuredClone undefined window NaN Infinity
`.trim().split(/\s+/));
const keywords = new Set(`
  break case catch class const continue debugger default delete do else enum export extends false
  finally for function if import in instanceof new null return super switch this throw true try
  typeof var void while with
`.trim().split(/\s+/));
const identifiers = /[$_\p{ID_Start}][$\u200c\u200d\p{ID_Continue}]*/gu;

async function checkUndeclaredSymbols(entry) {
  const result = await esbuild.build({
    entryPoints: [path.join(here, entry)],
    bundle: true,
    treeShaking: false,
    minifyIdentifiers: true,
    minifySyntax: false,
    minifyWhitespace: false,
    charset: "utf8",
    format: "esm",
    target: ["es2020"],
    external: ["@modelcontextprotocol/ext-apps", "zod"],
    write: false,
  });
  const code = result.outputFiles[0].text;
  // The first parse resolves imports and declarations without renaming free names.
  // Over-collect words here; the second parse's define pass
  // tags free references only, skipping bound names, member keys, comments, strings,
  // template text and regexes while still handling template substitutions.
  let marker = "__agy_ui_free_identifier__";
  while (code.includes(marker)) marker += "_";
  const define = Object.fromEntries([...new Set(code.match(identifiers) ?? [])]
    .filter((name) => !globals.has(name) && !keywords.has(name))
    .map((name) => [name, `${marker}.${name}`]));
  const checked = await esbuild.transform(code, {
    loader: "js", format: "esm", target: "es2020", charset: "utf8", define,
  });
  const marked = new RegExp(`${marker}\\.([$_\\p{ID_Start}][$\\u200c\\u200d\\p{ID_Continue}]*)`, "gu");
  const missing = [...new Set(Array.from(checked.code.matchAll(marked), (match) => match[1]))].sort();
  if (missing.length) throw new Error(`Undeclared UI symbols in ${entry}: ${missing.join(", ")}`);
}

for (const [entry, templateName, outputName] of [
  ["main.ts", "index.html", "app.html"],
  ["progress.ts", "progress.html", "progress.html"],
]) {
  await checkUndeclaredSymbols(entry);
  const result = await esbuild.build({
    entryPoints: [path.join(here, entry)],
    bundle: true,
    minify: true,
    charset: "utf8",
    format: "esm",
    target: ["es2020"],
    write: false,
  });

  const template = readSource(templateName);
  const script = result.outputFiles[0].text.replace(/<\/(script)/gi, "<\\/$1");
  // HTML 解析先于 JS 解析。不能盲改注释起始符，否则会破坏 Unicode 正则。
  if (/<\/script/i.test(script) || script.includes("<!--")) throw new Error(`Unsafe inline script in ${entry}`);
  let bundledHtml = template.replace(
    '<script type="module" src="./bundle.js"></script>',
    () => `<script type="module">
${script}
</script>`,
  );
  if (bundledHtml === template) throw new Error(`Missing bundle placeholder in ${templateName}`);
  if (templateName === "index.html") {
    const css = readSource("styles.css");
    if (/<\/style/i.test(css)) throw new Error("Unsafe inline stylesheet");
    const beforeCss = bundledHtml;
    bundledHtml = bundledHtml.replace(
      '<link rel="stylesheet" href="./styles.css" />',
      () => `<style>
${css}
</style>`,
    );
    if (bundledHtml === beforeCss) throw new Error("Missing stylesheet placeholder in index.html");
  }

  const bytes = Buffer.byteLength(bundledHtml, "utf8");
  if (entry === "progress.ts") {
    const sourceBytes = Buffer.byteLength(readSource(entry), "utf8") + Buffer.byteLength(template, "utf8");
    if (bytes >= 380 * 1024 || sourceBytes >= 20 * 1024) {
      throw new Error(`Progress card exceeds its size budget (${bytes} bundled, ${sourceBytes} source bytes)`);
    }
  }

  const outHtmlPath = path.resolve(here, "../assets", outputName);
  if (checkOnly) {
    if (!fs.readFileSync(outHtmlPath).equals(Buffer.from(bundledHtml, "utf8"))) {
      throw new Error(`Stale UI asset: ${outputName}. Run npm run build.`);
    }
  } else {
    fs.mkdirSync(path.dirname(outHtmlPath), { recursive: true });
    fs.writeFileSync(outHtmlPath, bundledHtml, "utf8");
  }
  console.log(`${checkOnly ? "Checked" : "Built"} ${outHtmlPath} (${(bytes / 1024).toFixed(1)} KiB)`);
}
