import assert from 'node:assert/strict'
import { mkdtemp, mkdir, readFile, rm, writeFile } from 'node:fs/promises'
import os from 'node:os'
import path from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

import { createPresentationInventory, discoverPresentationRoutes, writePresentationInventory } from '../scripts/presentation-inventory.mjs'

const fixture = async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), 'helloada-presentation-'))
  t.after(async () => { await rm(root, { recursive: true, force: true }) })
  return root
}

const page = async (root, route) => {
  const directory = path.join(root, route)
  await mkdir(directory, { recursive: true })
  await writeFile(path.join(directory, 'page.tsx'), 'export default function Page() { return null }\n')
}

test('committed pages become the owner-visible route inventory', async (t) => {
  const app = await fixture(t)
  await page(app, '')
  await page(app, '(frontend)/courses')
  await page(app, '(frontend)/courses/[slug]')
  await page(app, 'about/team')
  await page(app, 'api/health')
  await page(app, '(payload)/admin/[[...segments]]')
  await page(app, 'helloada-preview/[token]')
  await page(app, 'preview/listing/[slug]')
  await page(app, '_components/widget')

  assert.deepEqual(discoverPresentationRoutes(app), ['/', '/about/team', '/courses'])
})

test('the shared writer produces the inventory the release and preview both compile', async (t) => {
  const site = await fixture(t)
  const app = path.join(site, 'src/app')
  await page(app, '')
  await page(app, 'courses')
  await writeFile(path.join(site, 'src/helloada.config.ts'), [
    'export const helloAdaSite = {',
    "  routes: { workspaceApi: '/api/helloada', liveSite: '/', preview: '/tenant-preview' },",
    '}',
    '',
  ].join('\n'))
  const inventory = await writePresentationInventory(site)
  assert.deepEqual(inventory.routes, [{ path: '/' }, { path: '/courses' }])
  const written = JSON.parse(await readFile(path.join(site, 'src/generated/helloada-presentation.json'), 'utf8'))
  assert.deepEqual(written, inventory)
})

test('a built site cannot ship without an explicit preview mount', async (t) => {
  const app = await fixture(t)
  await page(app, '')
  const inventory = createPresentationInventory(app, '/tenant-preview')
  assert.deepEqual(inventory, { schema: 1, previewMount: '/tenant-preview', routes: [{ path: '/' }] })
  assert.throws(() => createPresentationInventory(app, '/'), /preview mount/)
  assert.throws(() => createPresentationInventory(app, 'tenant-preview'), /preview mount/)
  assert.throws(() => createPresentationInventory(app, '/tenant-preview/'), /preview mount/)
})
test('the shipped template is a website the release gate can accept', async () => {
  const app = path.join(fileURLToPath(new URL('..', import.meta.url)), 'src/app')
  const routes = discoverPresentationRoutes(app)
  // A fresh site declares its home route from committed source: the optional
  // catch-all that used to own "/" is gone, so "/" is a real page. The release
  // gate refuses a payload-profile site without it while websitePresent is false.
  //
  // The inventory is the list of committed pages, so a site that publishes more
  // of them — localized routes, an about page — is still a website the gate can
  // accept. The invariant is the home route, not an exact list.
  assert.ok(routes.includes('/'), 'the template must ship a committed home route')
})
