/** Full page navigations, kept apart from components so tests can replace them. */

/** Leave the app for another URL. */
export function goTo(url: string): void {
  window.location.assign(url)
}

/**
 * Load the page again. Cloudflare Access guards the page itself, so a reload is
 * what sends a signed-out user to the login page.
 */
export function reloadPage(): void {
  window.location.reload()
}
