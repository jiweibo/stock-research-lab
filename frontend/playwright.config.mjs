import { defineConfig } from "@playwright/test";

const baseURL = "http://127.0.0.1:18763";

export default defineConfig({
  testDir: "./tests",
  use: {
    baseURL,
    launchOptions: { executablePath: process.env.CHROMIUM_PATH },
  },
  webServer: {
    command: "python -m uvicorn webapp.api:app --app-dir .. --host 127.0.0.1 --port 18763",
    url: baseURL + "/api/health",
  },
});
