from pathlib import Path
import subprocess


def test_markdown_tokens_support_nested_links_tables_and_inline_math():
    subprocess.run(["node", "--input-type=module", "-e", r"""
        import assert from "node:assert/strict";
        import * as tokens from "./echobot/app/web/modules/markdown-inline.js";
        import * as blocks from "./echobot/app/web/modules/markdown-blocks.js";
        import { buildMarkdownFragment } from "./echobot/app/web/modules/markdown.js";
        assert.equal(typeof buildMarkdownFragment, "function");
        globalThis.window = { location: { origin: "https://example.org" } };
        assert.equal(tokens.parseAngleAutolinkToken("<https://example.org>", 0).url, "https://example.org");
        assert.equal(tokens.parseAngleAutolinkToken("<javascript:void(0)>", 0), null);
        assert.equal(tokens.parseLinkToken("[中文](https://example.org/a(b))", 0).url, "https://example.org/a(b)");
        assert.equal(tokens.parseImageToken("![圖說](a.png)", 0).alt, "圖說");
        assert.equal(tokens.parseBareUrlToken("https://example.org/test.", 0).url, "https://example.org/test");
        assert.equal(tokens.parseInlineMathToken("$x+y$", 0).content, "x+y");
        assert.equal(tokens.parseCodeSpanToken("`abc`", 0).content, "abc");
        assert.equal(tokens.parseLinkToken("[unfinished](", 0), null);
        assert.deepEqual(blocks.splitTableRow("| 一\\|二 | 三 |"), ["一|二", "三"]);
        assert.deepEqual(blocks.parseTableAlignments(["---", ":--:", "--:"]), ["left", "center", "right"]);
        assert.equal(blocks.parseFenceStart("~~~js").language, "js");
        assert.equal(blocks.isTableStart(["|a|b|", "|---|---|"], 0), true);
    """], cwd=Path(__file__).resolve().parents[1], check=True, timeout=10)
