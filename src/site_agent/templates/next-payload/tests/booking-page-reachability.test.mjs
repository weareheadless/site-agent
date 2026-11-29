import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'

const read = (path) => readFileSync(new URL(`../${path}`, import.meta.url), 'utf8')

/**
 * A tenant's public booking page is reachable without a per-tenant flag.
 *
 * Two separate things used to hide it: a static presentation answered undeclared
 * paths with its 404 document (fixed by reserving /booking in
 * static-website.ts), and this page itself returned notFound() when the site's
 * own `features.bookings` was false. The second gate meant a tenant with valid
 * availability and a working booking API still served 404, and the only cure was
 * editing that customer's repository.
 */
test('the public booking page does not depend on a site feature flag', () => {
  const page = read('src/app/(booking)/booking/[type]/page.tsx')
  // Strip comments: the explanation names the flag on purpose.
  const code = page.replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '')
  assert.doesNotMatch(code, /features\.bookings/, 'a working booking page must not be gated on site config')
  // The type id is still validated, so a nonsense path is still a 404.
  assert.match(page, /if \(!\/\^ha_booking_\[a-f0-9\]\{32\}\$\/\.test\(type\)\) notFound\(\)/)
})

test('a published booking block is the owner declaration, not a feature flag', () => {
  const sections = read('src/components/site/TenantSections.tsx')
  const block = sections.slice(sections.indexOf("case 'helloAdaBooking'"))
  const body = block.slice(0, 700).replace(/^\s*\/\/.*$/gm, '')
  assert.doesNotMatch(body, /features\.bookings/)
  assert.match(body, /\^ha_booking_\[a-f0-9\]\{32\}\$/, 'a published block must still name a real booking type')
})

test('the static presentation still reserves the booking base', () => {
  const source = read('src/lib/static-website.ts')
  assert.match(source, /admin\|api\|mail\|booking\|_next/, '/booking must stay a reserved platform path')
})
