import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";

const html = readFileSync("frontend/index.html", "utf8");
const start = html.indexOf("function _compositeStrength(");
const end = html.indexOf("\n// === 更新结果 ===", start);
assert.ok(start >= 0 && end > start, "analysis decision functions must be present");
const context = {};
vm.runInNewContext(
  html.slice(start, end) + "\nthis.synthesizeDecision = synthesizeDecision; this.formatSynAction = _formatSynAction;",
  context,
);
const decide = context.synthesizeDecision;
const allLayers = {
  system: { "通过": true },
  tool: { "通过": true },
  timing: { "通过": true },
};

assert.equal(decide("", "轻仓试错", "ATR偏高，轻仓试错", allLayers, 4).level, "light");
assert.equal(decide("关注买入", "轻仓试错", "ATR偏高，轻仓试错", allLayers, 4).level, "light");
assert.equal(decide("", "观望", "ATR极高，暂停新开仓", allLayers, 4).level, "wait");
assert.equal(decide("关注买入", "观望", "ATR极高，暂停新开仓", allLayers, 4).level, "wait");
assert.equal(decide("", "轻仓试错", "ATR极高，暂停新开仓", allLayers, 4).level, "wait");
assert.equal(decide("关注买入", "持有", "ATR偏高，暂停加仓", allLayers, 4).level, "wait");
assert.equal(decide("关注买入", "持有", "高波动约束：暂停加仓，已有仓位持有观察", allLayers, 4).text, "观望偏多：看板有买侧关注，三层尚未齐备，等待结构对齐");
assert.equal(decide("关注买入", "买入", "三层一致，初始建仓", allLayers, 4).text, "可关注买入（看板买侧 + 三层/主信号同向）");
assert.equal(decide("关注买入", "买入", "三层一致，初始建仓", allLayers, 4).level, "buy");
assert.equal(decide("关注卖出", "卖出", "卖侧确认", allLayers, 3).level, "sell");

assert.equal(
  decide("关注买入", "买入", "高波动约束：暂停新开仓，等待波动回落", allLayers, 4).text,
  "观望偏多：看板有买侧关注，三层尚未齐备，等待结构对齐",
);
assert.equal(
  decide("关注卖出", "买入", "高波动约束：暂停加仓，已有仓位持有观察", { system: { "通过": true }, tool: { "通过": false }, timing: { "通过": true } }, 4).text,
  "关注减仓/兑现（看板卖侧）",
);
assert.equal(
  decide("观望", "买入", "高波动约束：暂停新开仓，等待波动回落", allLayers, 4).text,
  "观望（看板与分析均未给出明确动手信号）",
);
const decisionSource = html.slice(start, end);
assert.ok(!/risk_warning/.test(decisionSource), "ATR risk_warning must remain outside composite signal synthesis");
assert.match(html, /data\.risk_warning\s*\?/,
  "ATR risk warning must be rendered from its independent risk_warning field");

// PR #150 signal-copy contract: original recommendation text is immutable.
// Later features may change the numeric strength, but must not rewrite these labels.
const baselineLayers = {
  system: { "通过": true },
  tool: { "通过": true },
  timing: { "通过": true },
};
const partialLayers = {
  system: { "通过": true },
  tool: { "通过": false },
  timing: { "通过": true },
};
const copyCases = [
  ["", "买入", "原动作", baselineLayers, null, "分析偏多（当前无看板操盘动作可对照，仍建议结合自选节奏）"],
  ["", "卖出", "原动作", partialLayers, null, "分析偏空/减仓向（无看板对照）"],
  ["关注买入", "买入", "原动作", baselineLayers, null, "可关注买入（看板买侧 + 三层/主信号同向）"],
  ["关注买入", "持有", "原动作", partialLayers, null, "观望偏多：看板有买侧关注，三层尚未齐备，等待结构对齐"],
  ["关注卖出", "买入", "原动作", baselineLayers, { direction: "up", count: 7 }, "观望（结构偏多且有止跌确认，上涨九转未完成，先不动）"],
  ["关注卖出", "买入", "原动作", baselineLayers, null, "以卖/减为先（看板卖侧与分析买向冲突，优先看板节奏）"],
  ["关注卖出", "持有", "原动作", partialLayers, null, "关注减仓/兑现（看板卖侧）"],
  ["观望", "买入", "原动作", baselineLayers, null, "观望（结构尚可，等看板出现关注买入）"],
  ["观望", "卖出", "原动作", partialLayers, null, "观望/偏空：看板观望且分析偏卖，不宜新开多"],
  ["观望", "持有", "原动作", partialLayers, null, "观望（看板与分析均未给出明确动手信号）"],
];
for (const [board, signal, action, layers, nineTurn, expected] of copyCases) {
  assert.equal(decide(board, signal, action, layers, 3, nineTurn).text, expected);
}
assert.equal(decide("", "持有", "持有观察，不盲目加仓", partialLayers, 0).text, "持有观察，不盲目加仓");

const originalBuyCopy = "可关注买入（看板买侧 + 三层/主信号同向）";
assert.equal(context.formatSynAction({ text: originalBuyCopy, level: "buy", strength: 2 }), originalBuyCopy + " ·2");
assert.equal(context.formatSynAction({ text: originalBuyCopy, level: "buy", strength: 5 }), originalBuyCopy + " ·5");
assert.equal(context.formatSynAction({ text: "观望（看板与分析均未给出明确动手信号）", level: "wait", strength: 0 }), "观望（看板与分析均未给出明确动手信号）");
console.log("ATR frontend decision synthesis: 9 original scenarios + 10 immutable-copy cases + strength-only suffix checks passed");
