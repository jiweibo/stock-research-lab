import { defineConfig } from "@playwright/test";

const baseURL = "http://127.0.0.1:18763";
const chromiumProject = process.env.CHROMIUM_PATH
  ? { name: "chromium", use: { browserName: "chromium", launchOptions: { executablePath: process.env.CHROMIUM_PATH } } }
  : { name: "chromium", use: { browserName: "chromium" } };

export default defineConfig({
  testDir: "./tests",
  use: { baseURL },
  projects: [
    chromiumProject,
    { name: "webkit", use: { browserName: "webkit" } },
  ],
  webServer: {
    command: "python ../tests/web_calibration_fixture.py",
    url: baseURL + "/api/health",
  },
});
