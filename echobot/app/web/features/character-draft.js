export function profileSources(draft, active) {
    return ["llm_model_id", "voice_profile_id", "live2d_model_id"].map(field => ({
        field,
        value: draft[field] || draft.model_profile_id || active || "",
        source: draft[field] ? "override" : draft.model_profile_id ? "base" : "active",
    }));
}

export function changedFields(original, draft) {
    return Object.keys(draft).filter(key => JSON.stringify(original[key]) !== JSON.stringify(draft[key]));
}

// Prompts are private. Keep undo snapshots in the current editor only.
export function draftHistory() {
    const history = new Map();
    return {
        record(name, snapshot) {
            const versions = history.get(name) || [];
            versions.unshift(structuredClone(snapshot));
            history.set(name, versions.slice(0, 5));
        },
        previous(name, index = 0) {
            return structuredClone(history.get(name)?.[index]);
        },
        count(name) { return history.get(name)?.length || 0; },
        forget(name) { history.delete(name); },
    };
}

export function characterEditor({dom, state, t, profiles, maps, renderMaps, renderOptions, selected, create, guard, request}) {
    const el = id => document.getElementById("draft-" + id);
    const fields = {
        name: [dom.name, "name"], prompt: [dom.prompt, "prompt"],
        model_profile_id: [dom.modelProfile, "modelProfile"],
        llm_model_id: [dom.llmModel, "llmModel"],
        voice_profile_id: [dom.voiceProfile, "voiceProfile"],
        live2d_model_id: [dom.live2dProfile, "live2dProfile"],
        default_channel_type: [dom.defaultChannelType, "defaultChannelType"],
        default_channel_integration_id: [dom.defaultChannelIntegration, "defaultChannelIntegration"],
        emotion_maps: [null, "emotionMapTitle"],
    };
    const history = draftHistory();
    let original = {};
    let generation = 0;
    let audioUrl;
    function read() {
        return Object.fromEntries(Object.entries(fields).map(
            ([key, [input]]) => [key, input ? input.value.trim() : maps()],
        ));
    }
    const label = key => t(`characters.${fields[key][1]}`);
    function sources(draft) {
        return profileSources(draft, state.payload?.active_model_profile_id).map(item => ({
            ...item, profile: profiles().find(p => p.profile_id === item.value),
        }));
    }
    function preview() {
        const draft = read();
        const [model, voice, visual] = sources(draft);
        const resolved = [model.profile?.chat?.model, voice.profile?.tts?.voice, visual.profile?.live2d?.selection_key];
        el("sources").replaceChildren(...[model, voice, visual].map((item,i) => {
            const row = document.createElement("li");
            row.textContent = [label(item.field), t(`draft.${item.source}`), item.value,
                resolved[i] || t("runtimeContext.notSet")].filter(Boolean).join(" · ");
            return row;
        }));
        const changes = changedFields(original, draft);
        const compare = changes.includes("prompt");
        el("comparison").hidden = !compare;
        el("before").textContent = compare ? original.prompt || "—" : "";
        el("after").textContent = compare ? draft.prompt || "—" : "";
        el("changes").textContent = changes.length
            ? changes.map(key => {
                if (key === "prompt") return label(key) + " · " + original.prompt.length + " → " + draft.prompt.length;
                if (key === "emotion_maps") return label(key) + " · " + original[key].length + " → " + draft[key].length;
                return label(key) + " · " + (original[key] || "—") + " → " + (draft[key] || "—");
            }).join("\n") : t("draft.clean");
    }
    function fill(draft) {
        for (const [key,[input]] of Object.entries(fields)) {
            if (!input) continue;
            if (input instanceof HTMLSelectElement && draft[key] &&
                !Array.from(input.options).some(o => o.value === draft[key])) {
                input.add(new Option(draft[key], draft[key]));
            }
            input.value = draft[key] || "";
        }
        renderMaps(draft);
        guard.markDirty();
        preview();
    }
    function clearTest() {
        generation++;
        el("result").textContent = "";
        el("sessions").replaceChildren();
        el("audio").pause();
        el("audio").hidden = true;
        el("audio").removeAttribute("src");
        if (audioUrl) URL.revokeObjectURL(audioUrl);
        audioUrl = null;
    }
    function reset() {
        clearTest();
        el("comparison").open = false;
        original = read();
        const name = selected()?.name;
        const count = history.count(name);
        el("versions").replaceChildren(...Array.from({length:count}, (_,i) =>
            new Option(t("draft.version",{n:i+1}), String(i))));
        el("undo").hidden = !count;
        el("copy").disabled = !name || state.busy;
        el("check").disabled = state.busy || (!name && !state.isCreating);
        preview();
    }
    el("copy").addEventListener("click", () => {
        if (state.busy || !selected()) return;
        const draft = read();
        if (!guard.confirmDiscard()) return;
        create();
        fill({...draft, name:""});
        dom.name.focus();
    });
    el("restore").addEventListener("click", () => {
        const draft = history.previous(selected()?.name, Number(el("versions").value));
        if (!draft || state.busy || !guard.confirmDiscard()) return;
        clearTest();
        fill(draft);
        dom.name.focus();
    });
    el("check").addEventListener("click", async () => {
        clearTest();
        const token = generation;
        const draft = read();
        const [model, voice, visual] = sources(draft);
        const missing = [];
        if (!draft.name) missing.push(label("name"));
        if (!draft.prompt) missing.push(label("prompt"));
        if (!model.profile?.chat?.model) missing.push(label(model.field));
        if (!voice.profile?.tts?.provider) missing.push(label(voice.field));
        const selection = visual.profile?.live2d?.selection_key;
        if (!selection) missing.push(label(visual.field));
        if (selection) renderOptions({live2d_selection_key:selection});
        el("result").textContent = missing.length ? t("draft.missing",{items:missing.join(" · ")}) : t("draft.ok");
        if (!selected()) return;
        try {
            const matches = (await request("/api/sessions")).filter(row => row.role_name === selected()?.name);
            if (token !== generation) return;
            el("sessions").textContent = t("editor.impact", { n: matches.length });
            for (const session of matches.slice(0,5)) {
                const link = document.createElement("a");
                link.href = "/stage?session_name=" + encodeURIComponent(session.name);
                link.target = "_blank";
                link.rel = "noopener";
                link.textContent = t("draft.stage", {name:session.name});
                el("sessions").append(link);
            }
            if (!matches.length) el("sessions").textContent = t("draft.noSession");
        } catch {
            if (token === generation) el("sessions").textContent = t("admin.unknown");
        }
    });
    el("model").addEventListener("click", async () => {
        if (state.busy) return;
        const model = sources(read())[0].profile?.chat?.model;
        if (!model) {
            el("result").textContent = t("draft.missing", {items:label("llm_model_id")});
            return;
        }
        if (!window.confirm(t("draft.modelConfirm", {model}))) return;
        clearTest();
        const token = generation;
        el("model").disabled = true;
        el("result").textContent = t("local.loading");
        try {
            const metrics = await request("/api/admin/local-models/probe", {
                method:"POST", body:JSON.stringify({model}),
            });
            if (token === generation) el("result").textContent = t("local.measured", metrics);
        } catch (error) {
            if (token !== generation) return;
            el("result").textContent = error.status === 403 ? t("local.denied") : t("local.failed");
        } finally {
            el("model").disabled = false;
        }
    });
    el("voice").addEventListener("click", async () => {
        const voice = sources(read())[1].profile?.tts;
        if (!voice?.provider || state.busy) {
            el("result").textContent = t("draft.missing",{items:label("voice_profile_id")});
            return;
        }
        if (!window.confirm(t("draft.voiceConfirm",{provider:voice.provider}))) return;
        clearTest();
        const token = generation;
        el("voice").disabled = true;
        try {
            const {synthesizeStageTts} = await import("./stage/api.js");
            const blob = await synthesizeStageTts({text:t("draft.sample"), provider:voice.provider, voice:voice.voice || undefined});
            if (token !== generation) return;
            audioUrl = URL.createObjectURL(blob);
            el("audio").src = audioUrl;
            el("audio").hidden = false;
            await el("audio").play();
        } catch {
            if (token === generation) el("result").textContent = t("draft.voiceError");
        } finally {
            el("voice").disabled = false;
        }
    });
    dom.form.addEventListener("input", event => {
        if (event.target === el("versions")) return;
        clearTest();
        preview();
    });
    dom.form.addEventListener("change", preview);
    window.addEventListener("pagehide", clearTest);
    return {
        reset, preview, read, fill,
        trialModel: () => sources(read())[0].profile?.chat?.model || "",
        remember(name, oldName) {
            history.record(name, original);
            if (oldName !== name) history.forget(oldName);
        },
        forget: history.forget,
    };
}
