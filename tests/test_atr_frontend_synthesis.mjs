import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";

const html = readFileSync("frontend/index.html", "utf8");
const start = html.indexOf("function _compositeStrength(");
const end = html.indexOf("\nfunction _formatSynAction", start);
assert.ok(start >= 0 && end > start, "analysis decision functions must be present");
const context = {};
vm.runInNewContext(
  html.slice(start, end) + "\nthis.synthesizeDecision = synthesizeDecision;",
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
assert.equal(decide("关注买入", "持有", "观望", allLayers, 4).text, "观望");
assert.equal(decide("关注买入", "买入", "三层一致，初始建仓", allLayers, 4).level, "buy");
assert.equal(decide("关注卖出", "卖出", "卖侧确认", allLayers, 3).level, "sell");
console.log("ATR frontend decision synthesis: 8 scenarios passed");
