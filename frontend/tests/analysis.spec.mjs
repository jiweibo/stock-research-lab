import {readFileSync} from "node:fs";
import {expect, test} from "@playwright/test";

const button = (page, name) => page.getByRole("button", {name, exact:true});

test("single stock is lazy, inspectable and exported independently of the strategy chart", async ({page}) => {
  const scripts = [];
  page.on("request", r => { if (r.resourceType() === "script") scripts.push(r.url()); });
  await page.goto("/");
  expect(scripts.some(path => path.includes("StockAnalysis-"))).toBe(false);
  await button(page, "单股分析").click();
  const response = page.waitForResponse(res => res.url().endsWith("/api/analysis"));
  await button(page, "查看合成示例").click();
  await expect(page.getByText("US:DEMO", {exact:true})).toBeVisible();
  await expect(page.locator(".stock-tag")).toHaveText("合成示例");
  await expect(page.locator(".stock-votes > div")).toHaveCount(4);
  await expect(page.locator("tbody tr")).toHaveCount(4);
  await expect(page.locator(".stock-legend time")).toHaveText("2025-05-23");
  const slider = page.getByRole("slider", {name: "逐日查看行情"});
  await slider.press("Home");
  await expect(page.locator(".stock-legend time")).toHaveText("2025-01-06");
  const download = page.waitForEvent("download");
  await button(page,"导出 JSON").click();
  const content = readFileSync(await (await download).path(),"utf8");
  expect(content).toEqual(await (await response).text());
  const report = JSON.parse(content);
  expect(report.executable).toBe(false);
  expect(report.synthetic).toBe(true);
  expect(report.symbol).toBe("US:DEMO");
  expect(report.prices).toHaveLength(100);
  expect(scripts.some(path => path.includes("HoldoutChart-"))).toBe(false);
});

test("phone navigation and editing clear prior stock results even on failure", async ({page}) => {
  await page.setViewportSize({width:390,height:844});
  await page.goto("/");
  await button(page,"单股分析").click();
  await page.getByLabel("当前仓位 %").fill("7.5");
  await button(page,"查看合成示例").click();
  await expect(page.locator(".stock-summary")).toContainText("7.50%");
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  await page.getByLabel("股票代码").fill("AAPL");
  await expect(page.locator(".stock-results")).toHaveCount(0);
  await page.route("**/api/analysis", route => route.fulfill({status:422,json:{detail:"缺少交易日"}}));
  await button(page,"分析本地行情").click();
  await expect(page.getByRole("alert")).toContainText("缺少交易日");
  await expect(button(page,"导出 JSON")).toHaveCount(0);
  await button(page,"策略研究").click();
  await expect(page.getByRole("heading",{name:"策略研究工作台"})).toBeVisible();
});

test("online quote request needs explicit selection, no implicit refresh or retries", async ({page}) => {
  const requests = [];
  await page.route("**/api/overview", route => route.fulfill({json:{market_data_network_access:true}}));
  await page.route("**/api/analysis", route => {
    requests.push(route.request());
    return route.fulfill({status:422,json:{detail:"行情过期"}});
  });
  await page.goto("/");
  await button(page,"单股分析").click();
  await page.getByRole("checkbox",{name:"美股联网查询"}).check();
  expect(requests).toHaveLength(0);
  await button(page,"联网分析").click();
  await expect(page.getByRole("alert")).toContainText("行情过期");
  expect(requests).toHaveLength(1);
  expect(requests[0].headers()["x-stocklab-quotes"]).toBe("once");
  expect(requests[0].postDataJSON()).toMatchObject({symbol:"MU",mode:"online",facts:null});
});

test("policy controls and report use the same price-only configuration", async ({page}) => {
  await page.goto("/");
  await button(page, "单股分析").click();
  await page.locator(".stock-policy summary").click();
  await page.getByLabel("筛选范围").selectOption("price_only");
  await page.getByLabel("一票减仓规则").selectOption("fixed_target");
  await page.getByLabel("固定目标比例").fill("0.1");
  await page.getByLabel("RSI 周期").fill("7");
  const response = page.waitForResponse(r => r.url().endsWith("/api/analysis"));
  await button(page,"查看合成示例").click();
  expect((await (await response).json()).policy.config).toMatchObject({
    scope:"price_only", reduce_mode:"fixed_target", reduce_target_exposure:"0.1", rsi_period:7
  });
  await expect(page.locator(".stock-summary")).toContainText("仅价格 · 不含财务筛选");
  await expect(page.locator(".stock-metrics").first()).toContainText("RSI 7");
});
