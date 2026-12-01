// @ts-check
const { test, expect } = require('@playwright/test');

/**
 * Navigation consistency tests.
 * Every page must have the same desktop + mobile nav links.
 */

const PAGES = [
  '/',
  '/web/',
  '/works/',
  '/edge/',
  '/contact/',
  '/ai-automation/',
  '/blog/',
  '/free-audit/',
  '/grader/',
];

const EXPECTED_DESKTOP_LINKS = [
  '/works/',
  '/edge/',
  '/blog/',
  '/grader/',
  '/free-audit/',
  '/about/',
  '/contact/',
];

const EXPECTED_MOBILE_LINKS = [
  '/works/',
  '/edge/',
  '/blog/',
  '/grader/',
  '/free-audit/',
  '/about/',
  '/contact/',
];

const EXPECTED_SUBDOMAIN_URLS = [
  'https://ai.ajayadesign.com/',
  'https://web.ajayadesign.com/',
  'https://3d-print.ajayadesign.com/',
  'https://drones.ajayadesign.com/',
];

for (const pagePath of PAGES) {
  test(`${pagePath} has consistent desktop nav links`, async ({ page }) => {
    await page.goto(pagePath, { waitUntil: 'domcontentloaded' });

    const desktopData = await page.evaluate(() => {
      const nav = document.querySelector('nav#navbar');
      if (!nav) return { paths: [], hrefs: [] };
      const desktopUl = nav.querySelector('ul.hidden.md\\:flex, ul[class*="hidden md:flex"]');
      if (!desktopUl) return { paths: [], hrefs: [] };
      const anchors = Array.from(desktopUl.querySelectorAll('a[href]'));
      return {
        paths: anchors
          .filter(a => a.origin === window.location.origin)
          .map(a => new URL(a.href).pathname)
          .filter(h => h !== '/'),
        hrefs: anchors.map(a => a.href),
      };
    });

    const uniqueLinks = [...new Set(desktopData.paths)].sort();
    for (const link of EXPECTED_DESKTOP_LINKS) {
      expect(uniqueLinks, `Page ${pagePath} missing desktop nav link: ${link}`).toContain(link);
    }
    for (const url of EXPECTED_SUBDOMAIN_URLS) {
      expect(desktopData.hrefs, `Page ${pagePath} missing subdomain link in desktop nav: ${url}`).toContain(url);
    }
  });

  test(`${pagePath} has mobile menu with toggle`, async ({ page }, testInfo) => {
    const isMobile = testInfo.project.name === 'Mobile Chrome';
    if (!isMobile) { test.skip(); return; }

    await page.goto(pagePath, { waitUntil: 'domcontentloaded' });

    const menuBtn = page.locator('#mobile-menu-btn');
    await expect(menuBtn).toBeVisible();

    await menuBtn.click();
    const mobileMenu = page.locator('#mobile-menu');
    await expect(mobileMenu).toBeVisible();

    const mobileData = await page.evaluate(() => {
      const menu = document.getElementById('mobile-menu');
      if (!menu) return { paths: [], hrefs: [] };
      const anchors = Array.from(menu.querySelectorAll('a[href]'));
      return {
        paths: anchors
          .filter(a => a.origin === window.location.origin)
          .map(a => new URL(a.href).pathname)
          .filter(h => h !== '/'),
        hrefs: anchors.map(a => a.href),
      };
    });

    const uniqueMobile = [...new Set(mobileData.paths)].sort();
    for (const link of EXPECTED_MOBILE_LINKS) {
      expect(uniqueMobile, `Page ${pagePath} missing mobile nav link: ${link}`).toContain(link);
    }
    for (const url of EXPECTED_SUBDOMAIN_URLS) {
      expect(mobileData.hrefs, `Page ${pagePath} missing subdomain link in mobile nav: ${url}`).toContain(url);
    }
  });

  test(`${pagePath} has "Start Free" CTA button`, async ({ page }) => {
    await page.goto(pagePath, { waitUntil: 'domcontentloaded' });

    const ctaBtn = page.locator('nav#navbar a:has-text("Start Free")');
    const count = await ctaBtn.count();
    expect(count, `Page ${pagePath} missing "Start Free" CTA in nav`).toBeGreaterThanOrEqual(1);
  });

  test(`${pagePath} has "More" dropdown in desktop nav`, async ({ page }, testInfo) => {
    const isMobile = testInfo.project.name === 'Mobile Chrome';
    if (isMobile) { test.skip(); return; }

    await page.goto(pagePath, { waitUntil: 'domcontentloaded' });

    const moreBtn = page.locator('nav#navbar button:has-text("More")');
    await expect(moreBtn).toBeVisible();
  });
}
