import {
    parseFenceStart,
    parseDisplayMathStart,
    matchesDisplayMathClose,
    isHorizontalRuleLine,
    parseHeading,
    isBlockquoteLine,
    detectListItem,
    findNextListItem,
    parseTaskListState,
    isTableStart,
    looksLikeTableRow,
    splitTableRow,
    normalizeTableCells,
    parseTableAlignments,
    isMarkdownBlockStart,
} from "./markdown-blocks.js";

import {
    normalizeImageUrl,
    normalizeLinkUrl,
    parseImageToken,
    parseLinkToken,
    parseAngleAutolinkToken,
    parseBareUrlToken,
    parseCodeSpanToken,
    parseInlineMathToken,
    parseEscapeToken,
    parseWrappedToken,
    findNextInlineSpecialIndex,
} from "./markdown-inline.js";

let markdownT = (key) => key;

export function configureMarkdownI18n(options = {}) {
    if (typeof options.t === "function") {
        markdownT = options.t;
    }
}

export function buildMarkdownFragment(markdownText, depth = 0) {
    const normalizedText = String(markdownText || "").replace(/\r\n?/g, "\n");
    const lines = normalizedText.split("\n");
    return buildBlocks(lines, 0, depth).fragment;
}

function buildBlocks(lines, startIndex, depth = 0) {
    const fragment = document.createDocumentFragment();
    let index = startIndex;

    while (index < lines.length) {
        if (!lines[index].trim()) {
            index += 1;
            continue;
        }

        const fence = parseFenceStart(lines[index]);
        if (fence) {
            const codeBlock = collectCodeBlock(lines, index, fence);
            fragment.appendChild(
                createCodeBlockElement(codeBlock.content, codeBlock.language),
            );
            index = codeBlock.nextIndex;
            continue;
        }

        const displayMath = parseDisplayMathStart(lines[index]);
        if (displayMath) {
            const mathBlock = collectDisplayMathBlock(lines, index, displayMath);
            fragment.appendChild(createMathElement(mathBlock.content, true));
            index = mathBlock.nextIndex;
            continue;
        }

        if (isHorizontalRuleLine(lines[index])) {
            fragment.appendChild(document.createElement("hr"));
            index += 1;
            continue;
        }

        const heading = parseHeading(lines[index]);
        if (heading) {
            fragment.appendChild(createHeadingElement(heading.level, heading.text));
            index += 1;
            continue;
        }

        if (isBlockquoteLine(lines[index])) {
            const blockquote = collectBlockquote(lines, index);
            fragment.appendChild(createBlockquoteElement(blockquote.lines, depth));
            index = blockquote.nextIndex;
            continue;
        }

        if (isTableStart(lines, index)) {
            const table = collectTable(lines, index);
            fragment.appendChild(table.element);
            index = table.nextIndex;
            continue;
        }

        const listItem = detectListItem(lines[index]);
        if (listItem) {
            const list = collectList(lines, index, listItem.indent);
            fragment.appendChild(list.element);
            index = list.nextIndex;
            continue;
        }

        const paragraph = collectParagraph(lines, index);
        fragment.appendChild(createParagraphElement(paragraph.lines));
        index = paragraph.nextIndex;
    }

    return {
        fragment: fragment,
        nextIndex: index,
    };
}

function collectCodeBlock(lines, startIndex, fence) {
    const contentLines = [];
    let index = startIndex + 1;

    while (index < lines.length) {
        const closeMatch = lines[index].match(/^\s*(`{3,}|~{3,})\s*$/);
        if (
            closeMatch
            && closeMatch[1][0] === fence.marker
            && closeMatch[1].length >= fence.length
        ) {
            return {
                content: contentLines.join("\n"),
                language: fence.language,
                nextIndex: index + 1,
            };
        }

        contentLines.push(lines[index]);
        index += 1;
    }

    return {
        content: contentLines.join("\n"),
        language: fence.language,
        nextIndex: lines.length,
    };
}

function collectDisplayMathBlock(lines, startIndex, displayMathStart) {
    if (displayMathStart.isSingleLine) {
        return {
            content: displayMathStart.content,
            nextIndex: startIndex + 1,
        };
    }

    const contentLines = [];
    if (displayMathStart.content) {
        contentLines.push(displayMathStart.content);
    }

    let index = startIndex + 1;
    while (index < lines.length) {
        const trimmed = lines[index].trim();
        if (matchesDisplayMathClose(trimmed, displayMathStart.closingMarker)) {
            const trailingContent = trimmed
                .slice(0, -displayMathStart.closingMarker.length)
                .trim();
            if (trailingContent) {
                contentLines.push(trailingContent);
            }

            return {
                content: contentLines.join("\n").trim(),
                nextIndex: index + 1,
            };
        }

        contentLines.push(lines[index]);
        index += 1;
    }

    return {
        content: contentLines.join("\n").trim(),
        nextIndex: lines.length,
    };
}

function collectBlockquote(lines, startIndex) {
    const quoteLines = [];
    let index = startIndex;

    while (index < lines.length && isBlockquoteLine(lines[index])) {
        quoteLines.push(lines[index].replace(/^\s*>\s?/, ""));
        index += 1;
    }

    return {
        lines: quoteLines,
        nextIndex: index,
    };
}

function collectList(lines, startIndex, baseIndent) {
    const firstItem = detectListItem(lines[startIndex]);
    const listElement = document.createElement(firstItem.listType === "ordered" ? "ol" : "ul");
    if (firstItem.listType === "ordered" && firstItem.startNumber !== 1) {
        listElement.start = firstItem.startNumber;
    }

    let index = startIndex;
    let previousItem = null;

    // Keep the list parser small and readable: it supports nested lists and
    // task items, but intentionally leaves multi-paragraph list items simple.
    while (index < lines.length) {
        if (!lines[index].trim()) {
            const nextListItem = findNextListItem(lines, index + 1);
            if (!nextListItem || nextListItem.item.indent < baseIndent) {
                break;
            }
            index = nextListItem.index;
            continue;
        }

        const currentItem = detectListItem(lines[index]);
        if (!currentItem) {
            break;
        }

        if (currentItem.indent < baseIndent) {
            break;
        }

        if (currentItem.indent > baseIndent) {
            if (!previousItem) {
                break;
            }

            const nestedList = collectList(lines, index, currentItem.indent);
            previousItem.appendChild(nestedList.element);
            index = nestedList.nextIndex;
            continue;
        }

        if (currentItem.listType !== firstItem.listType) {
            break;
        }

        const listItemElement = createListItemElement(currentItem.content);
        listElement.appendChild(listItemElement);
        previousItem = listItemElement;
        index += 1;
    }

    return {
        element: listElement,
        nextIndex: index,
    };
}

function createListItemElement(text) {
    const item = document.createElement("li");
    const content = document.createElement("div");
    content.className = "message-list-item-content";

    const taskState = parseTaskListState(text);
    if (taskState) {
        item.classList.add("message-task-item");

        const checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        checkbox.className = "message-task-checkbox";
        checkbox.checked = taskState.checked;
        checkbox.disabled = true;

        const taskText = document.createElement("span");
        taskText.className = "message-task-text";
        if (taskState.checked) {
            taskText.classList.add("is-checked");
        }
        appendInlineMarkdown(taskText, taskState.content);

        content.appendChild(checkbox);
        content.appendChild(taskText);
        item.appendChild(content);
        return item;
    }

    appendInlineMarkdown(content, text);
    item.appendChild(content);
    return item;
}

function collectTable(lines, startIndex) {
    const headerCells = splitTableRow(lines[startIndex]);
    const separatorCells = splitTableRow(lines[startIndex + 1]);
    const alignments = parseTableAlignments(separatorCells);
    const bodyRows = [];

    let index = startIndex + 2;
    while (index < lines.length) {
        if (!lines[index].trim()) {
            break;
        }
        if (!looksLikeTableRow(lines[index])) {
            break;
        }

        bodyRows.push(normalizeTableCells(splitTableRow(lines[index]), headerCells.length));
        index += 1;
    }

    return {
        element: createTableElement(headerCells, alignments, bodyRows),
        nextIndex: index,
    };
}

function collectParagraph(lines, startIndex) {
    const paragraphLines = [];
    let index = startIndex;

    while (index < lines.length) {
        if (!lines[index].trim()) {
            break;
        }
        if (paragraphLines.length > 0 && isMarkdownBlockStart(lines, index)) {
            break;
        }

        paragraphLines.push(lines[index].trimEnd());
        index += 1;
    }

    return {
        lines: paragraphLines,
        nextIndex: index,
    };
}

function createHeadingElement(level, text) {
    const heading = document.createElement(`h${level}`);
    appendInlineMarkdown(heading, text);
    return heading;
}

function createParagraphElement(lines) {
    const paragraph = document.createElement("p");
    appendInlineLines(paragraph, lines);
    return paragraph;
}

function createBlockquoteElement(lines, depth = 0) {
    const blockquote = document.createElement("blockquote");
    let content;
    if (depth >= 20) {
        const p = document.createElement("p");
        p.textContent = lines.join("\n").replace(/^\s*>\s?/gm, "");
        content = document.createDocumentFragment();
        content.appendChild(p);
    } else {
        content = buildMarkdownFragment(lines.join("\n"), depth + 1);
    }
    if (!content.childNodes.length) {
        const paragraph = document.createElement("p");
        blockquote.appendChild(paragraph);
        return blockquote;
    }
    blockquote.appendChild(content);
    return blockquote;
}

function createCodeBlockElement(content, language) {
    const pre = document.createElement("pre");
    pre.className = "message-code-block";
    if (language) {
        pre.dataset.language = language;
    }

    const code = document.createElement("code");
    code.textContent = content;
    pre.appendChild(code);
    return pre;
}

function createMathElement(content, display) {
    const element = document.createElement(display ? "div" : "span");
    element.className = display
        ? "message-math message-math-block"
        : "message-math message-math-inline";
    element.dataset.mathSource = String(content || "");
    element.dataset.mathDisplay = display ? "true" : "false";
    element.dataset.mathRendered = "false";
    element.textContent = String(content || "");
    return element;
}

function createTableElement(headerCells, alignments, bodyRows) {
    const wrapper = document.createElement("div");
    wrapper.className = "message-markdown-table-wrap";

    const table = document.createElement("table");
    table.className = "message-markdown-table";

    const thead = document.createElement("thead");
    const headerRow = document.createElement("tr");
    normalizeTableCells(headerCells, headerCells.length).forEach((cellText, cellIndex) => {
        const cell = document.createElement("th");
        cell.className = alignmentClassFor(alignments[cellIndex]);
        appendInlineMarkdown(cell, cellText);
        headerRow.appendChild(cell);
    });
    thead.appendChild(headerRow);
    table.appendChild(thead);

    if (bodyRows.length > 0) {
        const tbody = document.createElement("tbody");
        bodyRows.forEach((rowCells) => {
            const row = document.createElement("tr");
            rowCells.forEach((cellText, cellIndex) => {
                const cell = document.createElement("td");
                cell.className = alignmentClassFor(alignments[cellIndex]);
                appendInlineMarkdown(cell, cellText);
                row.appendChild(cell);
            });
            tbody.appendChild(row);
        });
        table.appendChild(tbody);
    }

    wrapper.appendChild(table);
    return wrapper;
}

function alignmentClassFor(alignment) {
    if (alignment === "center") {
        return "is-align-center";
    }
    if (alignment === "right") {
        return "is-align-right";
    }
    return "is-align-left";
}

function appendInlineLines(container, lines) {
    lines.forEach((line, lineIndex) => {
        if (lineIndex > 0) {
            container.appendChild(document.createElement("br"));
        }
        appendInlineMarkdown(container, line);
    });
}

function appendInlineMarkdown(container, text, depth = 0) {
    const source = String(text || "");
    if (depth >= 50) {
        container.appendChild(document.createTextNode(source));
        return;
    }
    let index = 0;

    while (index < source.length) {
        const imageToken = parseImageToken(source, index);
        if (imageToken) {
            appendImageToken(container, imageToken);
            index += imageToken.length;
            continue;
        }

        const linkToken = parseLinkToken(source, index)
            || parseAngleAutolinkToken(source, index)
            || parseBareUrlToken(source, index);
        if (linkToken) {
            appendLinkToken(container, linkToken, depth);
            index += linkToken.length;
            continue;
        }

        const codeToken = parseCodeSpanToken(source, index);
        if (codeToken) {
            const code = document.createElement("code");
            code.textContent = codeToken.content;
            container.appendChild(code);
            index += codeToken.length;
            continue;
        }

        const mathToken = parseInlineMathToken(source, index);
        if (mathToken) {
            container.appendChild(createMathElement(mathToken.content, false));
            index += mathToken.length;
            continue;
        }

        const escapeToken = parseEscapeToken(source, index);
        if (escapeToken) {
            container.appendChild(document.createTextNode(escapeToken.content));
            index += escapeToken.length;
            continue;
        }

        const strongToken = parseWrappedToken(source, index, "**")
            || parseWrappedToken(source, index, "__");
        if (strongToken) {
            const strong = document.createElement("strong");
            appendInlineMarkdown(strong, strongToken.content, depth + 1);
            container.appendChild(strong);
            index += strongToken.length;
            continue;
        }

        const strikeToken = parseWrappedToken(source, index, "~~");
        if (strikeToken) {
            const deleted = document.createElement("del");
            appendInlineMarkdown(deleted, strikeToken.content, depth + 1);
            container.appendChild(deleted);
            index += strikeToken.length;
            continue;
        }

        const emphasisToken = parseWrappedToken(source, index, "*")
            || parseWrappedToken(source, index, "_");
        if (emphasisToken) {
            const emphasis = document.createElement("em");
            appendInlineMarkdown(emphasis, emphasisToken.content, depth + 1);
            container.appendChild(emphasis);
            index += emphasisToken.length;
            continue;
        }

        const nextSpecialIndex = findNextInlineSpecialIndex(source, index + 1);
        const sliceEnd = nextSpecialIndex === -1 ? source.length : nextSpecialIndex;
        container.appendChild(document.createTextNode(source.slice(index, sliceEnd)));
        index = sliceEnd;
    }
}

function appendLinkToken(container, token, depth = 0) {
    const safeUrl = normalizeLinkUrl(token.url);
    if (!safeUrl) {
        container.appendChild(document.createTextNode(token.raw));
        return;
    }

    const link = document.createElement("a");
    link.href = safeUrl;
    link.target = "_blank";
    link.rel = "noreferrer noopener";
    appendInlineMarkdown(link, token.label, depth + 1);
    container.appendChild(link);
}

function appendImageToken(container, token) {
    const safeUrl = normalizeImageUrl(token.url);
    if (!safeUrl) {
        container.appendChild(document.createTextNode(token.raw));
        return;
    }

    const previewButton = document.createElement("button");
    previewButton.type = "button";
    previewButton.className = "message-image-link message-markdown-image-link";
    previewButton.dataset.imagePreview = "true";
    previewButton.dataset.imageUrl = safeUrl;
    previewButton.dataset.previewLabel = token.alt || "";
    previewButton.title = token.alt || markdownT("console.previewImage");
    previewButton.setAttribute("aria-label", token.alt || markdownT("console.previewImage"));

    const image = document.createElement("img");
    image.className = "message-image message-markdown-image";
    image.src = safeUrl;
    image.alt = token.alt || markdownT("console.markdownImage");
    image.loading = "lazy";

    previewButton.appendChild(image);
    container.appendChild(previewButton);
}
