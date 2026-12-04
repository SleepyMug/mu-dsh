// The address a request comes from. Behind a reverse proxy every connection
// comes from the proxy, which names the browser in X-Forwarded-For; the
// gateway believes that header only from the proxies config.toml trusts
// ([gateway] trusted_proxies), and only as far back as the chain is trusted.

import type { IncomingMessage } from 'node:http'
import { BlockList, isIP } from 'node:net'

/** `::ffff:10.0.0.1` (an IPv4 peer on a dual-stack socket) as `10.0.0.1`. */
export function plainAddress(address: string): string {
  const m = /^::ffff:(\d+\.\d+\.\d+\.\d+)$/i.exec(address)
  return m ? m[1] : address
}

export function trustList(networks: readonly string[]): BlockList {
  const list = new BlockList()
  for (const network of networks) {
    const [address, prefix] = network.split('/')
    const family = isIP(address) === 6 ? 'ipv6' : 'ipv4'
    if (prefix === undefined) list.addAddress(address, family)
    else list.addSubnet(address, Number(prefix), family)
  }
  return list
}

function trusted(list: BlockList, address: string): boolean {
  const family = isIP(address)
  return family !== 0 && list.check(address, family === 6 ? 'ipv6' : 'ipv4')
}

/**
 * The client: the connection's peer, unless that is a trusted proxy. Then the
 * X-Forwarded-For entries are walked from the nearest hop back, and the first
 * one not itself a trusted proxy is the client. Entries further back were
 * written by whoever sent the request and prove nothing; an entry that is not
 * an address stops the walk at the last good one.
 */
export function clientAddress(peer: string, forwardedFor: string | string[] | undefined, list: BlockList): string {
  let client = plainAddress(peer)
  if (!trusted(list, client)) return client
  const hops = (Array.isArray(forwardedFor) ? forwardedFor.join(',') : (forwardedFor ?? '')).split(',')
  for (const raw of hops.reverse()) {
    const hop = plainAddress(raw.trim())
    if (isIP(hop) === 0) break
    client = hop
    if (!trusted(list, hop)) break
  }
  return client
}

/** Client addresses under the trusted proxies the control plane currently publishes. */
export class ClientAddresses {
  readonly #networks: () => readonly string[]
  #key = ''
  #list = new BlockList()

  constructor(networks: () => readonly string[]) {
    this.#networks = networks
  }

  of(req: IncomingMessage): string {
    const networks = this.#networks()
    const key = networks.join(' ')
    if (key !== this.#key) {
      this.#list = trustList(networks)
      this.#key = key
    }
    return clientAddress(req.socket.remoteAddress ?? '', req.headers['x-forwarded-for'], this.#list)
  }
}
