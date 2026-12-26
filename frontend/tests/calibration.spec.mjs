import { readFileSync } from "node:fs";
import { expect, test } from "@playwright/test";

const button = (page, name) => page.getByRole("button", { name, exact: true });
const runPath = "**/api/calibration/run";

async function open(page) {
  await page.goto("/");
  await button(page, "单股校准").click();
  await expect(page.getByRole("heading", { name: "已准入批次" })).toBeVisible();
}

async function download(page, label, mode) {
  const pending = page.waitForEvent("download");
  await button(page, "导出 " + label).click();
  const file = await pending;
  expect(file.suggestedFilename()).toContain("MU-" + mode + "-");
  return readFileSync(await file.path(), "utf8");
}

test("admitted actions, fold comparison and downloads use one verified run", async ({ page, request }) => {
  const { items } = await (await request.get("/api/calibration/admissions")).json();
  const batch = items.find(item => item.corporate_actions === "total-return");
  await open(page);
  const submit = button(page, "运行正式校准");
  await expect(submit).toBeDisabled();
  await page.getByLabel("数据来源与口径").selectOption(batch.admission_sha256);
  await expect(page.getByText(/整批分红 6 次/)).toBeVisible();
  const pin = page.getByLabel("可信准入 SHA-256");
  await pin.fill("f".repeat(64));
  await expect(submit).toBeDisabled();
  await pin.fill(batch.admission_sha256);
  await page.getByLabel("验证天数").fill("90");
  await page.getByLabel("训练期选参目标").selectOption("total_return");
  await page.getByLabel("固定目标上限").fill("0.25");
  const response = page.waitForResponse(runPath);
  await submit.click();
  const data = await (await response).json();
  expect(data.report.input.admission.admission_sha256).toBe(batch.admission_sha256);
  expect(data.report.config.validation.objective).toBe("total_return");
  await expect(page.getByText(/窗口内公司行动 7 次/)).toBeVisible();
  await expect(page.getByRole("img", { name: /累计净收益曲线/ })).toBeVisible();
  const comparison = page.locator("tbody").first();
  await expect(comparison.locator("tr")).toHaveCount(8);
  await expect(comparison).toContainText("上限 0.25");
  await expect(page.getByText("最终独立保留期累计净收益")).toBeVisible();
  await page.getByLabel("样本外区间").selectOption("0");
  await expect(page.getByText("策略对比 · 第 1 折")).toBeVisible();
  const fold = data.report.evaluation.books.US.walk_forward[0];
  await expect(page.locator(".chart-panel p")).toContainText(fold.evaluation.end);
  const pct = (Number(fold.results.sma.metrics.total_return) * 100).toFixed(2) + "%";
  await expect(comparison.getByRole("row").filter({ hasText: "单均线" })).toContainText(pct);
  expect(JSON.parse(await download(page, "JSON", "formal"))).toEqual(data.report);
  expect(await download(page, "Markdown", "formal")).toEqual(data.markdown);
  expect(await download(page, "HTML", "formal")).toEqual(data.html);
  await page.getByLabel("训练天数").fill("100");
  await expect(page.locator(".cal-results")).toHaveCount(0);
  await page.getByLabel("数据来源与口径").selectOption(items.find(i => i.corporate_actions === "raw").admission_sha256);
  await expect(pin).toHaveValue("");
  await pin.fill(items.find(i => i.corporate_actions === "raw").admission_sha256);
  await submit.click();
  await expect(page.getByRole("alert")).toContainText("不支持窗口内公司行动");
  await expect(button(page, "导出 HTML")).toHaveCount(0);
});

test("phone demo is explicitly synthetic, usable without admissions and cleared on switch", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.route("**/api/calibration/admissions", route => route.fulfill({ json: { items: [], invalid: 0 } }));
  await open(page);
  await expect(page.getByText(/暂无已准入批次/)).toBeVisible();
  await button(page, "合成演示").click();
  await page.getByLabel("回看交易日").fill("543");
  const response = page.waitForResponse(runPath);
  await button(page, "运行合成校准").click();
  const res = await response;
  const payload = res.request().postDataJSON();
  expect(payload.mode).toBe("synthetic");
  for (const field of ["source", "admission", "corporate_actions"]) expect(payload).not.toHaveProperty(field);
  await expect(page.locator(".cal-results")).toContainText("SYNTHETIC");
  await expect(page.getByRole("img", { name: /累计净收益曲线/ })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  expect(await download(page, "HTML", "SYNTHETIC")).toContain("SYNTHETIC");
  await button(page, "正式研究").click();
  await expect(page.locator(".cal-results")).toHaveCount(0);
  await expect(button(page, "运行正式校准")).toBeDisabled();
});

test("a late demo response cannot populate formal results", async ({ page }) => {
  let release;
  const pending = new Promise(resolve => { release = resolve; });
  await page.route(runPath, async route => {
    const response = await route.fetch();
    await pending;
    await route.fulfill({ response });
  });
  await open(page);
  await button(page, "合成演示").click();
  await page.getByLabel("回看交易日").fill("543");
  const started = page.waitForRequest(runPath);
  await button(page, "运行合成校准").click();
  await started;
  await button(page, "正式研究").click();
  const finished = page.waitForResponse(runPath);
  release();
  await finished;
  await expect(page.getByLabel("数据来源与口径")).toBeVisible();
  await expect(page.locator(".cal-results")).toHaveCount(0);
  await expect(button(page, "运行正式校准")).toBeDisabled();
});
