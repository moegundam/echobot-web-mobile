export function createMessengerMessageRenderer({
    messagesElement,
    emptyStateElement,
    messageRoleLabel,
    scrollThreshold,
}) {
    let conversationVersion = 0;
    const unconfirmed = [];
    if (messagesElement && typeof ResizeObserver !== "undefined") {
        let previousHeight = messagesElement.clientHeight;
        new ResizeObserver(() => {
            const { scrollHeight, scrollTop, clientHeight } = messagesElement;
            if (scrollHeight - scrollTop - previousHeight <= 2) {
                scrollMessagesToBottom();
            }
            previousHeight = clientHeight;
        }).observe(messagesElement);
    }

    function appendMessage(role, text, scrollIfNeeded) {
        const { row, bubble } = createMessageRow(role, text);
        const append = () => {
            setEmptyConversationVisible(false);
            messagesElement?.appendChild(row);
            if (role === "user" || role === "assistant") unconfirmed.push({role, bubble});
            conversationVersion += 1;
        };
        if (scrollIfNeeded) scrollIfNeeded(append);
        else append();
        return bubble;
    }

    function renderHistory(rows, earlier) {
        if (!messagesElement || !rows.length) return;
        const fragment = document.createDocumentFragment();
        for (const {role, text} of rows) fragment.append(createMessageRow(role, text).row);
        setEmptyConversationVisible(false);
        if (earlier) {
            const height = messagesElement.scrollHeight;
            const top = messagesElement.scrollTop;
            messagesElement.insertBefore(fragment, emptyStateElement?.nextSibling || null);
            messagesElement.scrollTop = top + messagesElement.scrollHeight - height;
        } else {
            messagesElement.append(fragment);
            scrollMessagesToBottom();
        }
        conversationVersion += 1;
    }

    function createMessageRow(role, text) {
        const row = document.createElement("article");
        row.className = `message message-${role}`;
        const label = document.createElement("span");
        label.className = "message-label";
        label.dataset.messageRole = role;
        label.textContent = messageRoleLabel(role);
        const bubble = document.createElement("p");
        bubble.className = "message-bubble";
        bubble.textContent = String(text || "");

        row.append(label, bubble);
        return { row, bubble };
    }

    function setEmptyConversationVisible(isVisible) {
        if (emptyStateElement) {
            emptyStateElement.hidden = !isVisible;
        }
    }

    function resetConversation() {
        if (!messagesElement) return;
        messagesElement.replaceChildren(emptyStateElement);
        unconfirmed.length = 0;
        setEmptyConversationVisible(true);
        conversationVersion += 1;
    }

    function isMessagesNearBottom(element = messagesElement) {
        if (!element) {
            return false;
        }
        return element.scrollHeight - element.scrollTop - element.clientHeight
            <= scrollThreshold;
    }

    function scrollMessagesToBottom(element = messagesElement) {
        if (element) {
            element.scrollTop = element.scrollHeight;
        }
    }

    function scrollMessagesIfNearBottom(update, element = messagesElement) {
        if (!element) {
            update?.();
            return;
        }
        const shouldScroll = isMessagesNearBottom(element);
        update?.();
        if (shouldScroll) {
            scrollMessagesToBottom(element);
        }
    }

    function refreshLocalizedLabels() {
        document.querySelectorAll("[data-message-role]").forEach((label) => {
            label.textContent = messageRoleLabel(label.dataset.messageRole);
        });
    }

    function confirmLocalMessage(role, text) {
        // Only acknowledge an optimistic row once. Identical later turns are real messages.
        const first = unconfirmed[0];
        if (first?.role !== role || first.bubble.textContent !== text) return false;
        unconfirmed.shift();
        return true;
    }

    return {
        appendMessage,
        conversationVersion: () => conversationVersion,
        confirmLocalMessage,
        isMessagesNearBottom,
        refreshLocalizedLabels,
        prependHistory: rows => renderHistory(rows, true),
        appendHistory: rows => renderHistory(rows, false),
        resetConversation,
        scrollMessagesIfNearBottom,
        scrollMessagesToBottom,
        setEmptyConversationVisible,
    };
}
