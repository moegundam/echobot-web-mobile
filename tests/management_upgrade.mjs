import assert from "node:assert/strict";
import { profileSources, changedFields, draftHistory } from "../echobot/app/web/features/character-draft.js";
const original = {name:"demo",prompt:"first",model_profile_id:"x",llm_model_id:"y",emotion_maps:[]};
const draft = {...original, prompt:"next"};
assert.deepEqual(changedFields(original,draft),["prompt"]);
assert.deepEqual(profileSources(original,"a").map(x=>[x.value,x.source]), [
    ["y","override"], ["x","base"], ["x","base"],
]);
assert.equal(profileSources({},"a")[0].source,"active");
const history = draftHistory();
history.record("demo",original);
original.prompt="modified";
assert.equal(history.previous("demo").prompt,"first");
assert.equal(history.previous("other"),undefined);
history.forget("demo");
assert.equal(history.previous("demo"),undefined);
