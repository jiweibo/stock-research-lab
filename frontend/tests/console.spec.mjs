import { readFileSync, readdirSync, statSync } from "node:fs";
import { expect, test } from "@playwright/test";

const button = (page, name) => page.getByRole("button", { name, exact: true });

test("overview and empty editor stay light until a result needs a chart", async ({ page }) => {
  const paths = [];
  page.on("request", request => paths.push(new URL(request.url()).pathname));
  await page.goto("/");
  await expect(page.getByText("运行正常")).toBeVisible();
  expect(paths).not.toContain("/api/demo/inputs");
  await button(page, "进入策略研究").click();
  await expect(page.locator("textarea")).toHaveValue(/"candidates"/);
  const scripts = () => paths.filter(path => path.endsWith(".js"));
  expect(scripts()).toHaveLength(1);
  expect(statSync("dist" + scripts()[0]).size).toBeLessThan(300_000);
  for (const name of readdirSync("dist/assets").filter(name => name.endsWith(".js"))) {
    expect(statSync("dist/assets/" + name).size, name).toBeLessThan(500_000);
  }

  await button(page, "运行合成示例").click();
  const canvas = page.locator(".chart-panel canvas");
  await expect(canvas).toBeVisible();
  await expect(page.locator("tbody").first().getByRole("row")).toHaveCount(4);
  await expect(page.getByText("滚动验证汇总")).toBeVisible();
  await canvas.hover({ position: { x: 100, y: 130 } });
  await expect(page.locator(".chart-panel")).toContainText("0.00%");
  expect(scripts().filter(path => path.includes("HoldoutChart-"))).toHaveLength(1);
  expect(scripts().filter(path => path.includes("zrender-"))).toHaveLength(1);
  const loaded = scripts();
  await button(page, "研究总览").click();
  await button(page, "策略研究").click();
  await expect(canvas).toBeVisible();
  expect(scripts()).toEqual(loaded);
});

test("uploaded snapshot and edited candidates reach the verified HTML report", async ({ page, request }) => {
  const { snapshot, config } = await (await request.get("/api/demo/inputs")).json();
  await page.goto("/");
  await button(page, "策略研究").click();
  config.candidates[0].id = "custom-sma";
  await page.locator("textarea").fill(JSON.stringify(config));
  await page.locator('input[type="file"]').setInputFiles({
    name: "snapshot.json", mimeType: "application/json", buffer: Buffer.from(JSON.stringify(snapshot)),
  });
  await button(page, "运行我的评估").click();
  await expect(page.locator("tbody").first()).toContainText("custom-sma");
  await expect(page.locator(".chart-panel canvas")).toBeVisible();
  const download = page.waitForEvent("download");
  await button(page, "导出 HTML").click();
  const report = readFileSync(await (await download).path(), "utf8");
  expect(report).toContain("最终样本外累计净收益");
  expect(report).toContain("custom-sma");
});

test("a slow or unavailable chart does not block metrics or export", async ({ page }) => {
  let release;
  const blocked = new Promise(resolve => { release = resolve; });
  await page.route("**/HoldoutChart-*.js", async route => {
    await blocked;
    await route.abort();
  });
  await page.goto("/");
  await button(page, "运行合成评估").click();
  await expect(page.getByRole("status")).toContainText("正在加载收益曲线");
  await expect(page.getByText("策略指标对比")).toBeVisible();
  release();
  await expect(page.getByRole("alert")).toContainText("图表加载失败");
  await expect(page.locator("tbody").first()).toContainText("momentum");
  const download = page.waitForEvent("download");
  await button(page, "导出 HTML").click();
  expect(await (await download).failure()).toBeNull();
});

test("a late response for editor defaults cannot overwrite user input", async ({ page }) => {
  let release;
  const pending = new Promise(resolve => { release = resolve; });
  await page.route("**/api/demo/inputs", async route => {
    const response = await route.fetch();
    await pending;
    await route.fulfill({ response });
  });
  await page.goto("/");
  const requested = page.waitForRequest("**/api/demo/inputs");
  await button(page, "策略研究").click();
  const defaults = await requested;
  const aborted = page.waitForEvent("requestfailed", req => req === defaults);
  const editor = page.locator("textarea");
  await editor.fill('{"markets":["CN"]}');
  release();
  await aborted;
  await button(page, "研究总览").click();
  await button(page, "策略研究").click();
  await expect(editor).toHaveValue('{"markets":["CN"]}');
});
