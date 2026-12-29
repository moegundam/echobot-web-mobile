// Build offline-ready, content-addressed ES modules. Keep the original HTML usable.
import { build } from "esbuild";
import { mkdir, readFile, readdir, writeFile } from "node:fs/promises";
import { resolve, relative } from "node:path";
import { fileURLToPath } from "node:url";

const web = fileURLToPath(new URL("../echobot/app/web/", import.meta.url));
const output = resolve(web, "dist");
const localeRoot = resolve(web, "i18n");
const scopes = JSON.parse(await readFile(resolve(localeRoot, "pages.json"), "utf8"));
const shell = await readFile(resolve(web, "shell-i18n.js"), "utf8");
const catalogSymbols = { en: "en", "zh-Hant": "zhHant", "zh-Hans": "zhHans" };

// Compose each locale at build time. Never ship deferred languages in the initial module.
const localePlugin = {
    name: "page-locales",
    setup(builder) {
        builder.onResolve({filter: /^\.\/shell-i18n\.js\?/}, args => {
            const scope = new URLSearchParams(args.path.split("?")[1]).get("scope");
            if (!Object.hasOwn(scopes, scope)) throw new Error("Missing page locale scope: " + args.importer);
            return { path: resolve(web, "shell-i18n.js"), suffix: "?scope=" + scope, pluginData: scope };
        });
        builder.onLoad({filter: /\/shell-i18n\.js$/}, ({ pluginData: scope }) => ({
            contents: shell.replaceAll("./i18n/catalog-", "./i18n/" + scope + "/catalog-"),
            resolveDir: web,
        }));
        builder.onLoad({filter: /\/i18n\/[a-z-]+\/catalog-[\w-]+\.js$/}, async args => {
            const [, scope, language] = args.path.match(/\/i18n\/([a-z-]+)\/catalog-([\w-]+)\.js$/);
            const catalog = {};
            for (const group of ["shared", ...scopes[scope]]) {
                const file = resolve(localeRoot, language, group + ".json");
                const strings = JSON.parse(await readFile(file, "utf8"));
                for (const key in strings) {
                    if (Object.hasOwn(catalog, key)) throw new Error("Duplicate translation " + key);
                    catalog[key] = strings[key];
                }
            }
            return { contents: "export const " + catalogSymbols[language] + " = " + JSON.stringify(catalog) };
        });
    },
};

async function assembleConsole(shell) {
    const parts = resolve(web, "console-parts");
    const order = JSON.parse(await readFile(resolve(parts, "order.json"), "utf8"));
    const slot = /^ *<!-- console:([a-z-]+) -->\n/gm;
    const names = Array.from(shell.matchAll(slot), match => match[1]);
    if (!names.length || new Set(names).size !== names.length || JSON.stringify(names) !== JSON.stringify(order)) {
        throw new Error("Console placeholders must match the fixed section list exactly once");
    }
    const contents = new Map();
    for (const name of names) contents.set(name, await readFile(resolve(parts, name + ".html"), "utf8"));
    const html = shell.replace(slot, (_, name) => contents.get(name));
    if (html.includes("<!-- console:")) throw new Error("Unexpected or nested Console placeholder");
    return html;
}

const pages = new Map();
const entries = new Set();
const asset = /((?:href|src)="\/web\/assets\/)([^"?]+\.(?:js|css))(?:\?[^"]*)?"/g;
for (const name of (await readdir(web)).sort()) {
    if (!name.endsWith(".html")) continue;
    const sourceHtml = await readFile(resolve(web, name), "utf8");
    const html = name === "index.html" ? await assembleConsole(sourceHtml) : sourceHtml;
    pages.set(name, html);
    for (const [, , source] of html.matchAll(asset)) {
        if (!source.startsWith("vendor/")) entries.add(source);
    }
}
const { metafile } = await build({
    absWorkingDir: web, entryPoints: [...entries], outdir: output, outbase: web,
    bundle: true, format: "esm", target: "es2022", splitting: true,
    minify: true, metafile: true, outExtension: { ".js": ".mjs" },
    entryNames: "assets/[name]-[hash]", chunkNames: "assets/chunk-[hash]",
    // Older HTML uses query versions. All imports of the same store must share one instance.
    plugins: [localePlugin, {
        name: "local-module-identity",
        setup(builder) {
            builder.onResolve({filter: /^\..*\?/}, args => ({
                path: resolve(args.resolveDir, args.path.split("?")[0]),
            }));
        },
    }],
});
const files = new Map();
const localeMap = {};
for (const [file, info] of Object.entries(metafile.outputs)) {
    if (info.entryPoint) files.set(info.entryPoint, relative(web, resolve(web, file)));
    if (file.endsWith(".mjs")) {
        localeMap["/web/assets/" + file] = Object.entries(info.inputs)
            .filter(([name]) => name.startsWith("i18n/"))
            .reduce((total, [, input]) => total + input.bytesInOutput, 0);
    }
}
const evidence = fileURLToPath(new URL("../ci-output/", import.meta.url));
await mkdir(evidence, { recursive: true });
await writeFile(resolve(evidence, "locale-map.json"), JSON.stringify(localeMap));
for (const source of entries) {
    if (!files.has(source)) throw new Error("Missing entry point " + source);
}
for (const [name, html] of pages) {
    const compiled = html.replace(asset, (match, prefix, source) =>
        files.has(source) ? prefix + files.get(source) + '"' : match);
    await writeFile(resolve(output, name), compiled);
}
console.log("Compiled", pages.size, "pages and", entries.size, "entry points");
