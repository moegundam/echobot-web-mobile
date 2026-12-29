import assert from "node:assert/strict";
import { CHANNEL_TEXT } from "../echobot/app/web/features/channel-text.js";

for (const language of ["en", "zh-Hant", "zh-Hans"]) {
    const text = CHANNEL_TEXT[language];
    assert.ok(text);
    assert.equal(typeof text.builtInTitle, "string");
    assert.equal(typeof text.descriptions.discord, "string");
    assert.ok(Array.isArray(text.rules));
    assert.ok(Array.isArray(text.channelHints.telegram));
}
assert.equal(CHANNEL_TEXT.en.descriptions.telegram, "Telegram bot polling channel.");
console.log("channel text presentation passed");
