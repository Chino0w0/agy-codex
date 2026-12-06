import * as esbuild from "esbuild";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const checkOnly = process.argv.includes("--check");

for (const [entry, templateName, outputName] of [
  ["main.ts", "index.html", "app.html"],
  ["progress.ts", "progress.html", "progress.html"],
]) {
  const result = await esbuild.build({
    entryPoints: [path.join(here, entry)],
    bundle: true,
    minify: true,
    format: "esm",
    target: ["es2020"],
    write: false,
  });

  const template = fs.readFileSync(path.join(here, templateName), "utf8");
  let bundledHtml = template.replace(
    '<script type="module" src="./bundle.js"></script>',
    () => `<script type="module">
${result.outputFiles[0].text}
</script>`,
  );
  if (bundledHtml === template) throw new Error(`Missing bundle placeholder in ${templateName}`);
  if (templateName === "index.html") {
    const css = fs.readFileSync(path.join(here, "styles.css"), "utf8");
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
    const sourceBytes = fs.statSync(path.join(here, entry)).size + Buffer.byteLength(template, "utf8");
    if (bytes >= 380 * 1024 || sourceBytes >= 20 * 1024) {
      throw new Error(`Progress card exceeds its size budget (${bytes} bundled, ${sourceBytes} source bytes)`);
    }
  }

  const outHtmlPath = path.resolve(here, "../assets", outputName);
  if (!checkOnly) {
    fs.mkdirSync(path.dirname(outHtmlPath), { recursive: true });
    fs.writeFileSync(outHtmlPath, bundledHtml, "utf8");
  }
  console.log(`${checkOnly ? "Checked" : "Built"} ${outHtmlPath} (${(bytes / 1024).toFixed(1)} KiB)`);
}
