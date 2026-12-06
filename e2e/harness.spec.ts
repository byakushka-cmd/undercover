import { expect } from "@playwright/test";
import { test } from "./pilot";

test("a capped run shows its to-do list ticking off and the sections read", async ({
  page,
  pilot,
}) => {
  await page.goto("/");
  await expect(
    page.getByRole("heading", { name: "No runs yet" }),
  ).toBeVisible();

  const gate = pilot.gate();
  const running = pilot.runQueue(2, gate.path);
  const list = page.getByRole("list", { name: "To-do list" });
  try {
    await expect(page.getByText("Running", { exact: true })).toBeVisible();
    await expect(list.getByRole("listitem")).toHaveText([
      "To doWork CLM-1001",
      "To doWork CLM-1013",
    ]);
  } finally {
    await gate.release();
    await running;
  }
  await expect(list.getByRole("listitem")).toHaveText([
    "DoneWork CLM-1001",
    "DoneWork CLM-1013",
  ]);
  await expect(page.getByText("Finished", { exact: true })).toBeVisible();
  await expect(
    page.getByText("Decided 2 claims in a scripted run."),
  ).toBeVisible();
  const counts = page.getByLabel("Run counts");
  await expect(counts).toContainText("Worked2");
  await expect(counts).toContainText("Decided2");
  const statuses = page.getByLabel("Claims by status");
  await expect(statuses).toContainText("Waiting23");

  await page.getByRole("link", { name: "CLM-1001" }).click();
  await expect(
    page.getByText("Read Claims manual 10. Meals without receipts"),
  ).toBeVisible();
  await expect(
    page.getByText("Read Policy wording 3. Trip Delay"),
  ).toBeVisible();
});
