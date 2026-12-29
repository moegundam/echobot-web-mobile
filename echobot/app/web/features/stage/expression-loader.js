function normalizeExpressionBlend(blend) {
    const normalizedBlend = String(blend || "").trim().toLowerCase();
    if (normalizedBlend === "add") return "Add";
    if (normalizedBlend === "multiply") return "Multiply";
    return "Set";
}


export function createExpressionDefinitionLoader(requestExpression) {
    const definitions = new Map();

    function parse(payload) {
        const parameters = Array.isArray(payload && payload.Parameters)
            ? payload.Parameters
                .filter((item) => item && typeof item === "object")
                .map((item) => ({
                    id: String(item.Id || ""),
                    value: typeof item.Value === "number" ? item.Value : 0,
                    blend: normalizeExpressionBlend(item.Blend),
                }))
                .filter((item) => item.id)
            : [];
        return { parameters };
    }

    return {
        clear() { definitions.clear(); },
        load(url) {
            if (definitions.has(url)) return definitions.get(url);
            const pending = Promise.resolve()
                .then(() => requestExpression(url))
                .then(parse);
            definitions.set(url, pending);
            pending.catch(() => {
                if (definitions.get(url) === pending) definitions.delete(url);
            });
            return pending;
        },
    };
}
