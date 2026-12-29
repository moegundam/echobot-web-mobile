export function parseImageToken(text, index) {
    if (!text.startsWith("![", index)) {
        return null;
    }

    const token = parseBracketDestinationToken(text, index + 1);
    if (!token) {
        return null;
    }

    return {
        alt: token.label,
        url: token.url,
        raw: `!${token.raw}`,
        length: token.length + 1,
    };
}

export function parseLinkToken(text, index) {
    if (text[index] !== "[") {
        return null;
    }

    return parseBracketDestinationToken(text, index);
}

function parseBracketDestinationToken(text, index) {
    const labelEnd = findClosingBracket(text, index + 1);
    if (labelEnd === -1 || text[labelEnd + 1] !== "(") {
        return null;
    }

    const destinationEnd = findClosingParenthesis(text, labelEnd + 2);
    if (destinationEnd === -1) {
        return null;
    }

    const label = text.slice(index + 1, labelEnd);
    const rawDestination = text.slice(labelEnd + 2, destinationEnd).trim();
    const url = extractLinkDestination(rawDestination);
    if (!label || !url) {
        return null;
    }

    return {
        label: label,
        url: url,
        raw: text.slice(index, destinationEnd + 1),
        length: destinationEnd + 1 - index,
    };
}

function findClosingBracket(text, startIndex) {
    let depth = 0;

    for (let index = startIndex; index < text.length; index += 1) {
        if (text[index - 1] === "\\") {
            continue;
        }

        if (text[index] === "[") {
            depth += 1;
            continue;
        }

        if (text[index] !== "]") {
            continue;
        }

        if (depth === 0) {
            return index;
        }

        depth -= 1;
    }

    return -1;
}

function findClosingParenthesis(text, startIndex) {
    let depth = 0;
    let insideAngleBrackets = false;

    for (let index = startIndex; index < text.length; index += 1) {
        if (text[index - 1] === "\\") {
            continue;
        }

        if (text[index] === "<") {
            insideAngleBrackets = true;
            continue;
        }
        if (text[index] === ">" && insideAngleBrackets) {
            insideAngleBrackets = false;
            continue;
        }
        if (insideAngleBrackets) {
            continue;
        }

        if (text[index] === "(") {
            depth += 1;
            continue;
        }
        if (text[index] !== ")") {
            continue;
        }

        if (depth === 0) {
            return index;
        }

        depth -= 1;
    }

    return -1;
}

function extractLinkDestination(rawDestination) {
    const source = String(rawDestination || "").trim();
    if (!source) {
        return "";
    }

    if (source.startsWith("<") && source.endsWith(">")) {
        return source.slice(1, -1).trim();
    }

    const match = source.match(/^(\S+)/);
    return match ? match[1] : "";
}

export function parseAngleAutolinkToken(text, index) {
    if (text[index] !== "<") {
        return null;
    }

    const closingIndex = text.indexOf(">", index + 1);
    if (closingIndex === -1) {
        return null;
    }

    const url = text.slice(index + 1, closingIndex).trim();
    if (!normalizeLinkUrl(url)) {
        return null;
    }

    return {
        label: url,
        url: url,
        raw: text.slice(index, closingIndex + 1),
        length: closingIndex + 1 - index,
    };
}

export function parseBareUrlToken(text, index) {
    if (!text.startsWith("http://", index) && !text.startsWith("https://", index)) {
        return null;
    }

    const previousCharacter = text[index - 1] || "";
    if (previousCharacter && /[A-Za-z0-9/]/.test(previousCharacter)) {
        return null;
    }

    const match = text.slice(index).match(/^https?:\/\/[^\s<]+/i);
    if (!match) {
        return null;
    }

    const url = trimTrailingUrlPunctuation(match[0]);
    if (!url) {
        return null;
    }

    return {
        label: url,
        url: url,
        raw: url,
        length: url.length,
    };
}

function trimTrailingUrlPunctuation(url) {
    let trimmed = String(url || "");
    while (trimmed && /[.,!?;:]+$/.test(trimmed)) {
        trimmed = trimmed.slice(0, -1);
    }

    while (
        trimmed.endsWith(")")
        && countCharacter(trimmed, "(") < countCharacter(trimmed, ")")
    ) {
        trimmed = trimmed.slice(0, -1);
    }

    return trimmed;
}

function countCharacter(text, character) {
    let count = 0;
    for (const currentCharacter of String(text || "")) {
        if (currentCharacter === character) {
            count += 1;
        }
    }
    return count;
}

export function parseCodeSpanToken(text, index) {
    const markerMatch = text.slice(index).match(/^(`+)/);
    if (!markerMatch) {
        return null;
    }

    const marker = markerMatch[1];
    const closingIndex = text.indexOf(marker, index + marker.length);
    if (closingIndex === -1) {
        return null;
    }

    return {
        content: text.slice(index + marker.length, closingIndex),
        length: closingIndex + marker.length - index,
    };
}

export function parseInlineMathToken(text, index) {
    if (text.startsWith("\\(", index)) {
        const closingIndex = findClosingEscapedDelimiter(text, "\\)", index + 2);
        if (closingIndex === -1) {
            return null;
        }

        const content = text.slice(index + 2, closingIndex).trim();
        if (!content) {
            return null;
        }

        return {
            content: content,
            length: closingIndex + 2 - index,
        };
    }

    if (text[index] !== "$" || text[index + 1] === "$") {
        return null;
    }

    const nextCharacter = text[index + 1] || "";
    if (!nextCharacter || /\s/.test(nextCharacter)) {
        return null;
    }

    const closingIndex = findClosingSingleDollar(text, index);
    if (closingIndex === -1) {
        return null;
    }

    const content = text.slice(index + 1, closingIndex);
    if (!content.trim() || /\s/.test(content.at(-1) || "")) {
        return null;
    }

    return {
        content: content,
        length: closingIndex + 1 - index,
    };
}

function findClosingEscapedDelimiter(text, delimiter, startIndex) {
    let searchIndex = startIndex;

    while (searchIndex < text.length) {
        const foundIndex = text.indexOf(delimiter, searchIndex);
        if (foundIndex === -1) {
            return -1;
        }

        if (text[foundIndex - 1] === "\\") {
            searchIndex = foundIndex + delimiter.length;
            continue;
        }

        return foundIndex;
    }

    return -1;
}

function findClosingSingleDollar(text, startIndex) {
    let searchIndex = startIndex + 1;

    while (searchIndex < text.length) {
        const foundIndex = text.indexOf("$", searchIndex);
        if (foundIndex === -1) {
            return -1;
        }

        if (text[foundIndex - 1] === "\\") {
            searchIndex = foundIndex + 1;
            continue;
        }
        if (!text[foundIndex - 1] || /\s/.test(text[foundIndex - 1])) {
            searchIndex = foundIndex + 1;
            continue;
        }

        return foundIndex;
    }

    return -1;
}

export function parseEscapeToken(text, index) {
    if (text[index] !== "\\") {
        return null;
    }

    const escapedCharacter = text[index + 1] || "";
    if (!escapedCharacter || !/[[\](){}\\`*_#+.!|~$<>-]/.test(escapedCharacter)) {
        return null;
    }

    return {
        content: escapedCharacter,
        length: 2,
    };
}

export function parseWrappedToken(text, index, delimiter) {
    if (!text.startsWith(delimiter, index)) {
        return null;
    }

    const contentStart = index + delimiter.length;
    const closingIndex = findClosingDelimiter(text, delimiter, contentStart);
    if (closingIndex <= contentStart) {
        return null;
    }

    const content = text.slice(contentStart, closingIndex);
    if (!content.trim()) {
        return null;
    }

    return {
        content: content,
        length: closingIndex + delimiter.length - index,
    };
}

function findClosingDelimiter(text, delimiter, startIndex) {
    let searchIndex = startIndex;

    while (searchIndex < text.length) {
        const foundIndex = text.indexOf(delimiter, searchIndex);
        if (foundIndex === -1) {
            return -1;
        }

        if (text[foundIndex - 1] === "\\") {
            searchIndex = foundIndex + delimiter.length;
            continue;
        }

        if (delimiter.length === 1) {
            const previousCharacter = text[foundIndex - 1] || "";
            const nextCharacter = text[foundIndex + 1] || "";
            if (previousCharacter === delimiter || nextCharacter === delimiter) {
                searchIndex = foundIndex + 1;
                continue;
            }
        }

        return foundIndex;
    }

    return -1;
}

export function findNextInlineSpecialIndex(text, startIndex) {
    for (let index = startIndex; index < text.length; index += 1) {
        const character = text[index];
        if (
            character === "!"
            || character === "["
            || character === "<"
            || character === "`"
            || character === "*"
            || character === "_"
            || character === "~"
            || character === "$"
            || character === "\\"
            || text.startsWith("http://", index)
            || text.startsWith("https://", index)
        ) {
            return index;
        }
    }
    return -1;
}


export function normalizeLinkUrl(url) {
    const trimmed = String(url || "").trim();
    if (!trimmed) {
        return "";
    }
    if (trimmed.startsWith("/") || trimmed.startsWith("#")) {
        return trimmed;
    }

    try {
        const parsed = new URL(trimmed, window.location.origin);
        if (
            parsed.protocol === "http:"
            || parsed.protocol === "https:"
            || parsed.protocol === "mailto:"
        ) {
            return parsed.href;
        }
    } catch (_error) {
        return "";
    }

    return "";
}

export function normalizeImageUrl(url) {
    const trimmed = String(url || "").trim();
    if (!trimmed) {
        return "";
    }

    try {
        const parsed = new URL(trimmed, window.location.origin);
        if (parsed.protocol === "http:" || parsed.protocol === "https:" || parsed.protocol === "blob:") {
            return parsed.href;
        }
        if (parsed.protocol === "data:" && trimmed.startsWith("data:image/")) {
            return trimmed;
        }
    } catch (_error) {
        return "";
    }

    return "";
}
