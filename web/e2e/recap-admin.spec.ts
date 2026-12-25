import { test, expect } from '@playwright/test';
import { forgeSessionCookie } from './fixtures/session';

// Real Next middleware, server-side JWT proxy and real disposable API. No route mocks.
test('phone admin changes the one limit; signed-out public playback', async ({ page, context, baseURL }) => {
  page.on('pageerror', error => console.error('Browser error:', error.message));
  const mp4Support = await page.evaluate(() => document.createElement('video')
    .canPlayType('video/mp4; codecs="avc1.42E01E, mp4a.40.2"'));
  expect(mp4Support, 'Media acceptance needs H.264/AAC support; install the Chrome channel.').not.toBe('');
  await page.goto('/admin');
  await expect(page).toHaveURL(/\/login/);
  await context.addCookies([await forgeSessionCookie({ baseURL: baseURL! })]);
  await page.goto('/admin');
  const limit = page.getByLabel('Monthly limit in dollars', { exact: true });
  await expect(limit).toBeVisible({ timeout: 30_000 });
  await limit.fill('41');
  await page.getByRole('button', { name: 'Save', exact: true }).tap();
  await expect(page.getByText('Saved.', { exact: true })).toBeVisible();
  await page.reload();
  await expect(limit).toHaveValue('41');
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBeTruthy();
  await page.screenshot({ path: `${process.env.RECAP_ACCEPTANCE_OUTPUT}/admin-390.png`, fullPage: true });
  await context.clearCookies();
  await page.goto(`/share/analyst/${process.env.RECAP_ACCEPTANCE_TOKEN}`);
  const video = page.locator('video');
  await expect(video).toBeVisible();
  await video.evaluate(async (element: HTMLVideoElement) => { element.muted = true; await element.play(); });
  await expect.poll(() => video.evaluate((v: HTMLVideoElement) => v.currentTime)).toBeGreaterThan(0);
  await video.evaluate((v: HTMLVideoElement) => { v.pause(); v.currentTime = v.duration / 2; });
  await expect.poll(() => video.evaluate((v: HTMLVideoElement) => !v.seeking && v.currentTime > 0)).toBeTruthy();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBeTruthy();
  await page.screenshot({ path: `${process.env.RECAP_ACCEPTANCE_OUTPUT}/public-390.png`, fullPage: true });
});
