import { tenantOwnerUserId } from './mailflare-owner-identity.ts'

type D1Statement = {
  bind: (...values: unknown[]) => D1Statement
  first: <T = Record<string, unknown>>() => Promise<T | null>
  all: <T = Record<string, unknown>>() => Promise<{ results?: T[] }>
  run: () => Promise<unknown>
}

export type MailflareD1 = { prepare: (query: string) => D1Statement }

const sha256 = async (value: string) => {
  const bytes = new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(value)))
  return [...bytes].map((byte) => byte.toString(16).padStart(2, '0')).join('')
}

const insertId = async (prefix: string, value: string) => `${prefix}_${(await sha256(value)).slice(0, 32)}`

/**
 * One tenant has one mailbox: the one at its registered address.
 *
 * A mailbox id is derived from its address, and the tenant service account is
 * derived from the tenant id alone, so every address a tenant has ever held is
 * one mailbox row owned by that same service account. When the registered
 * address moves (platform domain to custom domain, or custom domain to another
 * one) provisioning used to add a mailbox for the new address and leave the
 * previous one addressable: the owner then had two inboxes under one site and
 * opened whichever the list returned first, which is empty while new mail
 * arrives at the other.
 *
 * So the previous identities are folded into the registered mailbox here:
 * folders are recreated, messages re-pointed, the old address kept as an alias
 * so it still delivers into that one mailbox, and the superseded mailbox loses
 * its access grants and is disabled. Nothing is dropped, and the operation is
 * idempotent, so a failed pass is completed by the next one.
 */
async function foldSupersededTenantMailboxes({
  database,
  mailboxId,
  serviceUserId,
  now,
}: {
  database: MailflareD1
  mailboxId: string
  serviceUserId: string
  now: number
}) {
  const superseded = await database.prepare(
    'SELECT id, domain_id, local_part FROM mailboxes WHERE user_id = ? AND id != ? AND disabled = 0 LIMIT 100',
  ).bind(serviceUserId, mailboxId).all<{ id: string; domain_id: string; local_part: string }>()
  for (const mailbox of superseded.results ?? []) {
    const folders = await database.prepare(
      'SELECT id, name, color FROM folders WHERE mailbox_id = ? LIMIT 200',
    ).bind(mailbox.id).all<{ id: string; name: string; color: string }>()
    for (const folder of folders.results ?? []) {
      await database.prepare(
        'INSERT OR IGNORE INTO folders (id, user_id, mailbox_id, name, color, created_at) VALUES (?, ?, ?, ?, ?, ?)',
      ).bind(await insertId('ha_folder', `${mailboxId}:${folder.name}`), serviceUserId, mailboxId, folder.name, folder.color, now).run()
      const target = await database.prepare(
        'SELECT id FROM folders WHERE mailbox_id = ? AND name = ? LIMIT 1',
      ).bind(mailboxId, folder.name).first<{ id: string }>()
      if (!target?.id) throw new Error('Mailflare could not fold a superseded mailbox folder')
      await database.prepare(
        'UPDATE messages SET mailbox_id = ?, folder_id = ? WHERE mailbox_id = ? AND folder_id = ?',
      ).bind(mailboxId, target.id, mailbox.id, folder.id).run()
    }
    await database.prepare(
      'UPDATE messages SET mailbox_id = ?, folder_id = NULL WHERE mailbox_id = ?',
    ).bind(mailboxId, mailbox.id).run()
    await database.prepare('DELETE FROM mailbox_access WHERE mailbox_id = ?').bind(mailbox.id).run()
    await database.prepare('DELETE FROM folders WHERE mailbox_id = ?').bind(mailbox.id).run()
    // The previous address keeps delivering, into the one mailbox the tenant
    // has, instead of becoming a second inbox or bouncing its mail.
    await database.prepare(
      'INSERT OR IGNORE INTO mailbox_aliases (id, mailbox_id, domain_id, local_part, created_at) VALUES (?, ?, ?, ?, ?)',
    ).bind(
      await insertId('ha_alias', `${mailbox.domain_id}:${mailbox.local_part}`),
      mailboxId,
      mailbox.domain_id,
      mailbox.local_part,
      now,
    ).run()
    await database.prepare(
      'UPDATE mailboxes SET disabled = 1 WHERE id = ? AND user_id = ?',
    ).bind(mailbox.id, serviceUserId).run()
  }
}

export async function provisionTenantMailflareMailbox({
  database,
  tenantId,
  address,
  zoneId,
  routingStatus,
  displayName,
}: {
  database: MailflareD1
  tenantId: string
  address: string
  zoneId: string
  routingStatus: string
  /**
   * What a recipient sees beside the address. The tenant's own site name, so
   * mail arrives from the business rather than from a product label. Omitted
   * by callers that have no site name to offer.
   */
  displayName?: string
}) {
  const normalizedAddress = address.trim().toLowerCase()
  // A display name reaches a recipient's mail client as the sender, so it must
  // be a real label or nothing at all; a blank or control-character value falls
  // back rather than producing `"" <hello@example.com>`.
  const senderName = String(displayName || '').replace(/\s+/g, ' ').trim().slice(0, 120)
  const separator = normalizedAddress.lastIndexOf('@')
  const localPart = normalizedAddress.slice(0, separator)
  const hostname = normalizedAddress.slice(separator + 1)
  if (!/^[a-z0-9][a-z0-9._+-]{0,63}$/.test(localPart)
    || !/^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$/.test(hostname)
    || !zoneId.trim()
    || !/^[a-z0-9-]{1,63}$/.test(tenantId)
    || !routingStatus.trim()) {
    throw new Error('The Mailflare tenant mailbox configuration is invalid')
  }

  const serviceUserId = await insertId('ha_service', tenantId)
  const domainId = await insertId('ha_domain', hostname)
  const mailboxId = await insertId('ha_mailbox', normalizedAddress)
  // Every timestamp column in the Mailflare schema is unix seconds.
  const now = Math.floor(Date.now() / 1000)
  const serviceEmail = `${serviceUserId}@identity.helloada.invalid`
  const existingService = await database.prepare(
    'SELECT id, email, disabled FROM users WHERE id = ? LIMIT 1',
  ).bind(serviceUserId).first<{ id: string; email: string; disabled: number }>()
  if (!existingService) {
    // A fresh mailbox database holds the tenant service account and the tenant's
    // owner account, nothing else. Any other account means this database belongs
    // to something this provisioning does not understand, which is a migration
    // decision rather than something to overwrite.
    const ownerUserId = await tenantOwnerUserId(tenantId)
    const existingUser = await database
      .prepare('SELECT id FROM users WHERE id != ? LIMIT 1')
      .bind(ownerUserId)
      .first<{ id: string }>()
    if (existingUser && existingUser.id !== serviceUserId) {
      throw new Error('Mailflare contains an unlinked account; explicit mailbox migration is required')
    }
    await database.prepare(
      'INSERT OR IGNORE INTO users (id, email, password_hash, name, role, is_primary_admin, can_manage_mailboxes, can_manage_domains, can_manage_users, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
    ).bind(serviceUserId, serviceEmail, '!helloada-service-account-disabled', 'HelloAda mailbox service', 'user', 0, 0, 0, 0, now).run()
  } else if (existingService.email !== serviceEmail || existingService.disabled) {
    throw new Error('Mailflare service account does not match the tenant identity')
  }
  const confirmedService = await database.prepare(
    'SELECT id, email, disabled FROM users WHERE id = ? LIMIT 1',
  ).bind(serviceUserId).first<{ id: string; email: string; disabled: number }>()
  if (!confirmedService || confirmedService.email !== serviceEmail || confirmedService.disabled) {
    throw new Error('Mailflare service account does not match the tenant identity')
  }

  const existingDomain = await database.prepare(
    'SELECT id, user_id FROM domains WHERE hostname = ? LIMIT 1',
  ).bind(hostname).first<{ id: string; user_id: string }>()
  if (existingDomain && (existingDomain.id !== domainId || existingDomain.user_id !== serviceUserId)) {
    throw new Error('Mailflare domain is already owned by a different account')
  }
  await database.prepare(
    'INSERT OR IGNORE INTO domains (id, user_id, hostname, zone_id, status, routing_status, sending_provider, receiving_provider, sending_requested, sending_enabled, routing_enabled, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
  ).bind(domainId, serviceUserId, hostname, zoneId, 'active', routingStatus, 'cloudflare', 'cloudflare', 1, 1, 1, now).run()
  await database.prepare(
    'UPDATE domains SET zone_id = ?, status = ?, routing_status = ?, sending_provider = ?, receiving_provider = ?, sending_requested = 1, sending_enabled = 1, routing_enabled = 1 WHERE id = ? AND user_id = ?',
  ).bind(zoneId, 'active', routingStatus, 'cloudflare', 'cloudflare', domainId, serviceUserId).run()

  const existingMailbox = await database.prepare(
    'SELECT id, user_id, domain_id, local_part FROM mailboxes WHERE domain_id = ? AND local_part = ? LIMIT 1',
  ).bind(domainId, localPart).first<{ id: string; user_id: string; domain_id: string; local_part: string }>()
  if (existingMailbox && (existingMailbox.id !== mailboxId || existingMailbox.user_id !== serviceUserId)) {
    throw new Error('Mailflare mailbox is already owned by a different account')
  }
  await database.prepare(
    'INSERT OR IGNORE INTO mailboxes (id, user_id, domain_id, local_part, display_name, type, use_all_domains, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
  ).bind(mailboxId, serviceUserId, domainId, localPart, senderName || 'Business inbox', 'shared', 1, now).run()
  // The display name is what a recipient sees beside the address, so it is the
  // tenant's own name and never a product label. Re-provisioning replaces the
  // placeholder this template used to write, but it never overwrites a name
  // the owner has since chosen.
  await database.prepare(
    "UPDATE mailboxes SET display_name = CASE WHEN display_name IS NULL OR display_name = '' OR display_name = 'Business inbox' THEN ? ELSE display_name END, type = ?, use_all_domains = 1, disabled = 0 WHERE id = ? AND user_id = ? AND domain_id = ? AND local_part = ?",
  ).bind(senderName || 'Business inbox', 'shared', mailboxId, serviceUserId, domainId, localPart).run()

  const [domain, mailbox] = await Promise.all([
    database.prepare('SELECT id, user_id, status, zone_id FROM domains WHERE id = ? LIMIT 1')
      .bind(domainId).first<{ id: string; user_id: string; status: string; zone_id: string }>(),
    database.prepare('SELECT id, user_id, domain_id, local_part, disabled FROM mailboxes WHERE id = ? LIMIT 1')
      .bind(mailboxId).first<{ id: string; user_id: string; domain_id: string; local_part: string; disabled: number }>(),
  ])
  if (domain?.user_id !== serviceUserId || domain.status !== 'active' || domain.zone_id !== zoneId
    || mailbox?.user_id !== serviceUserId || mailbox.domain_id !== domainId
    || mailbox.local_part !== localPart || mailbox.disabled) {
    throw new Error('Mailflare did not confirm the exact tenant mailbox configuration')
  }
  await foldSupersededTenantMailboxes({ database, mailboxId, serviceUserId, now })
  return { address: normalizedAddress, domain: hostname, domainId, mailboxId, serviceUserId }
}
