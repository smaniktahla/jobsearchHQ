// Author: Claude (Claude Code on AI1). Staging-only Cloudflare Email Worker.
//
// Cheap edge validation + signed relay of inbound mail to the JSHQ-side
// relay_service.py (transport/relay_service.py). Does NOT parse MIME, does
// NOT touch JSHQ's app or database, and trusts nothing from the message
// except what Cloudflare itself attests to (its own ARC verdict, message.to,
// message.rawSize). Never follows forwarding-confirmation links found in a
// received message, per docs/job-inbox.md's existing guidance.
//
// NOTE ON DURABILITY (see docs/inbound-email-transport-rd.md "Retry /
// durability" section): message.setReject() always produces a permanent
// SMTP failure (5xx) -- it cannot be used to ask the sender's MTA to retry.
// If RELAY_BASE_URL is unreachable, this Worker enqueues the raw message to
// a Cloudflare Queue instead of rejecting, so a separate queue consumer can
// retry delivery to the relay with backoff once JSHQ is back. That queue
// consumer is Workers-Paid functionality and is NOT enabled in this
// staging template -- see wrangler.toml.example's commented-out binding.

const RECIPIENT_PATTERN = /^jobs-[a-z0-9]{1,64}@inbound\.staging\.invalid$/;
const MAX_RAW_BYTES = 512 * 1024; // keep in lock-step with relay_service.py RAW_LIMIT

async function hmacHex(secret, message) {
  const key = await crypto.subtle.importKey(
    "raw",
    new TextEncoder().encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"],
  );
  const sig = await crypto.subtle.sign("HMAC", key, message);
  return [...new Uint8Array(sig)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

export default {
  async email(message, env, ctx) {
    // 1. Cheap, pre-parse rejection. Reserved-subdomain literal address
    //    pattern only (Cloudflare Email Routing catch-all does not work on
    //    a subdomain -- see docs/inbound-email-transport-rd.md section 4).
    const to = message.to.toLowerCase();
    if (!RECIPIENT_PATTERN.test(to)) {
      message.setReject("Unknown recipient");
      return;
    }
    if (message.rawSize > MAX_RAW_BYTES) {
      message.setReject("Message too large");
      return;
    }

    // 2. Read Cloudflare's own ARC verdict; never trust a bare
    //    Authentication-Results header that could originate upstream of
    //    Cloudflare (e.g. inserted by an earlier forwarder).
    const arcHeader = message.headers.get("ARC-Authentication-Results") || "";
    const authenticated = /spf=pass/i.test(arcHeader) && /dkim=pass/i.test(arcHeader);

    // 3. Read the capped raw MIME exactly once (ReadableStream is single-use).
    const reader = message.raw.getReader();
    const chunks = [];
    let total = 0;
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > MAX_RAW_BYTES) {
        message.setReject("Message too large");
        return;
      }
      chunks.push(value);
    }
    const raw = new Uint8Array(total);
    let offset = 0;
    for (const chunk of chunks) {
      raw.set(chunk, offset);
      offset += chunk.byteLength;
    }

    const envelope = JSON.stringify({
      recipient: to,
      sender: message.from.toLowerCase(),
      authenticated,
    });
    const stamp = Math.floor(Date.now() / 1000).toString();
    const signature = await hmacHex(env.JSHQ_RELAY_SECRET, new TextEncoder().encode(stamp + "." + raw));

    try {
      const resp = await fetch(env.RELAY_BASE_URL + "/relay/inbound", {
        method: "POST",
        headers: {
          "content-type": "application/octet-stream",
          "x-relay-envelope": envelope,
          "x-relay-time": stamp,
          "x-relay-signature": signature,
        },
        body: raw,
      });
      if (resp.status === 413 || resp.status === 400) {
        // Edge/relay agree the message itself is malformed -- permanent reject.
        message.setReject("Message rejected");
        return;
      }
      if (!resp.ok) {
        throw new Error("relay returned " + resp.status);
      }
      // Accepted -- implicit success, no reply/forward needed.
    } catch (err) {
      // JSHQ or the relay is unreachable. Do NOT setReject() here: that is
      // a permanent 5xx with no sender retry (see file header note). If a
      // QUEUE binding is configured (Workers Paid), hand off for async
      // retry instead of losing the message or hard-bouncing a real sender.
      if (env.RETRY_QUEUE) {
        await env.RETRY_QUEUE.send({ envelope, stamp, raw: Array.from(raw) });
      } else {
        // No paid Queue in this staging template: fail closed with a
        // permanent reject rather than silently dropping mail. Document
        // this as a known gap to close before any live cutover.
        message.setReject("Temporarily unable to process this message");
      }
    }
  },

  // Optional consumer, only relevant once RETRY_QUEUE is bound (Workers Paid).
  // Not enabled in this staging template -- see wrangler.toml.example.
  async queue(batch, env, ctx) {
    for (const msg of batch.messages) {
      const { envelope, stamp, raw } = msg.body;
      const sig = await hmacHex(env.JSHQ_RELAY_SECRET, new TextEncoder().encode(stamp + "." + new Uint8Array(raw)));
      try {
        const resp = await fetch(env.RELAY_BASE_URL + "/relay/inbound", {
          method: "POST",
          headers: {
            "content-type": "application/octet-stream",
            "x-relay-envelope": envelope,
            "x-relay-time": stamp,
            "x-relay-signature": sig,
          },
          body: new Uint8Array(raw),
        });
        if (!resp.ok) throw new Error("retry failed: " + resp.status);
        msg.ack();
      } catch {
        msg.retry();
      }
    }
  },
};
