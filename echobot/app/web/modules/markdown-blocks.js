export function parseFenceStart(line) {
    const match = line.match(/^\s*(`{3,}|~{3,})(.*)$/);
    if (!match) {
        return null;
    }

    const language = match[2].trim().split(/\s+/)[0] || "";
    return {
        marker: match[1][0],
        length: match[1].length,
        language: language,
    };
}

export function parseDisplayMathStart(line) {
    const trimmed = line.trim();
    if (trimmed.startsWith("$$")) {
        if (trimmed.endsWith("$$") && trimmed.length > 4) {
            return {
                closingMarker: "$$",
                content: trimmed.slice(2, -2).trim(),
                isSingleLine: true,
            };
        }

        return {
            closingMarker: "$$",
            content: trimmed.slice(2).trim(),
            isSingleLine: false,
        };
    }

    if (trimmed.startsWith("\\[")) {
        if (trimmed.endsWith("\\]") && trimmed.length > 4) {
            return {
                closingMarker: "\\]",
                content: trimmed.slice(2, -2).trim(),
                isSingleLine: true,
            };
        }

        return {
            closingMarker: "\\]",
            content: trimmed.slice(2).trim(),
            isSingleLine: false,
        };
    }

    return null;
}

export function matchesDisplayMathClose(line, marker) {
    return line === marker || line.endsWith(marker);
}

export function isHorizontalRuleLine(line) {
    return /^\s*(?:-{3,}|\*{3,}|_{3,})\s*$/.test(line);
}

export function parseHeading(line) {
    const match = line.match(/^\s*(#{1,6})\s+(.*)$/);
    if (!match) {
        return null;
    }

    return {
        level: match[1].length,
        text: match[2].trim(),
    };
}

export function isBlockquoteLine(line) {
    return /^\s*>\s?/.test(line);
}

export function detectListItem(line) {
    const match = line.match(/^([ \t]*)([-*+]|\d+[.)])\s+(.*)$/);
    if (!match) {
        return null;
    }

    const marker = match[2];
    const isOrdered = /^\d/.test(marker);

    return {
        indent: measureIndent(match[1]),
        listType: isOrdered ? "ordered" : "unordered",
        startNumber: isOrdered ? Number.parseInt(marker, 10) : 1,
        content: match[3],
    };
}

export function findNextListItem(lines, startIndex) {
    for (let index = startIndex; index < lines.length; index += 1) {
        if (!lines[index].trim()) {
            continue;
        }

        const listItem = detectListItem(lines[index]);
        if (!listItem) {
            return null;
        }

        return {
            index: index,
            item: listItem,
        };
    }

    return null;
}

export function parseTaskListState(text) {
    const match = String(text || "").match(/^\[( |x|X)\]\s+(.*)$/);
    if (!match) {
        return null;
    }

    return {
        checked: match[1].toLowerCase() === "x",
        content: match[2],
    };
}

export function isTableStart(lines, startIndex) {
    if (startIndex + 1 >= lines.length) {
        return false;
    }

    if (!looksLikeTableRow(lines[startIndex])) {
        return false;
    }

    const headerCells = splitTableRow(lines[startIndex]);
    const separatorCells = splitTableRow(lines[startIndex + 1]);
    if (headerCells.length < 2 || headerCells.length !== separatorCells.length) {
        return false;
    }

    return separatorCells.every((cell) => /^:?-{3,}:?$/.test(cell.replace(/\s+/g, "")));
}

export function looksLikeTableRow(line) {
    return line.includes("|");
}

export function splitTableRow(line) {
    let source = String(line || "").trim();
    if (source.startsWith("|")) {
        source = source.slice(1);
    }
    if (source.endsWith("|")) {
        source = source.slice(0, -1);
    }

    const cells = [];
    let currentCell = "";
    let escaped = false;

    for (const character of source) {
        if (escaped) {
            currentCell += character;
            escaped = false;
            continue;
        }

        if (character === "\\") {
            escaped = true;
            continue;
        }

        if (character === "|") {
            cells.push(currentCell.trim());
            currentCell = "";
            continue;
        }

        currentCell += character;
    }

    cells.push(currentCell.trim());
    return cells;
}

export function normalizeTableCells(cells, columnCount) {
    const normalizedCells = [...cells];
    while (normalizedCells.length < columnCount) {
        normalizedCells.push("");
    }
    return normalizedCells.slice(0, columnCount);
}

export function parseTableAlignments(separatorCells) {
    return separatorCells.map((cell) => {
        const compactCell = cell.replace(/\s+/g, "");
        if (compactCell.startsWith(":") && compactCell.endsWith(":")) {
            return "center";
        }
        if (compactCell.endsWith(":")) {
            return "right";
        }
        return "left";
    });
}

export function isMarkdownBlockStart(lines, index) {
    const line = lines[index];
    return Boolean(
        parseFenceStart(line)
        || parseDisplayMathStart(line)
        || isHorizontalRuleLine(line)
        || parseHeading(line)
        || isBlockquoteLine(line)
        || detectListItem(line)
        || isTableStart(lines, index)
    );
}

function measureIndent(text) {
    return String(text || "").replace(/\t/g, "    ").length;
}
