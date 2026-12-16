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
    command: "python -m uvicorn webapp.api:app --app-dir .. --host 127.0.0.1 --port 18763",
    url: baseURL + "/api/health",
  },
});
