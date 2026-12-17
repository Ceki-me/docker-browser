#!/usr/bin/env python3
"""
E2E — WS screencast fallback (branch feat/transports-scale-and-price-cap).

Feature under test (extension 0.6.350, `ae63e6e`):
  "feat(offscreen): deliver screencast frames over WS when P2P never opens"

What a renter used to see when P2P did not come up: Page.startScreencast was
forwarded to the page CDP session (fails -32000 "Not attached to an active
page"), so the rent canvas stayed black. Now the extension intercepts
Page.startScreencast, starts capture-bridge, and pushes every frame to the
renter over the signaling WS as a CDP `Page.screencastFrame` event.

This script reproduces the renter scenario end to end:
  1. rent a real dev provider through the JS SDK browser bundle,
  2. Page.startScreencast over the session (WS transport path),
  3. assert the command itself succeeds (intercept answers {}),
  4. count Page.screencastFrame events that arrive on the renter's WS,
  5. decode one frame and assert it is a real picture (PNG/JPEG magic + size),
  6. Page.stopScreencast → frames must stop.

It does NOT require P2P to be broken: on a P2P session frames arrive on the
ceki-capture DC instead. Pass WS_ONLY=1 to exercise the WS-only path
deterministically — it disables P2P on the client (`client._p2pEnabled =
false`). FORCE_WS is a no-op in the browser bundle: the SDK reads
`process.env.CEKI_FORCE_WS` and the browser has no `process`.

CEKI_API_URL is the API ORIGIN, not the API path — the SDK appends
`/api/ice-servers` itself, so `https://host/api` would call
`/api/api/ice-servers` (404 → STUN-only → P2P never opens).

Run:
  USER_TOKEN=... CEKI_API_URL=https://api.example.com \
  CEKI_RELAY_URL=wss://relay.example.com/ws/agent BROWSER_ID=12345 \
  WS_ONLY=1 python3 scripts/e2e-ws-screencast-fallback.py
"""
import asyncio
import json
import os
import sys

try:
    from playwright.async_api import async_playwright
except ImportError:
    print("FATAL: pip install playwright")
    sys.exit(2)


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


TOKEN = env("USER_TOKEN")
API = env("CEKI_API_URL")
RELAY = env("CEKI_RELAY_URL")
BROWSER_ID = int(env("BROWSER_ID", "48475"))
SDK = env("CEKI_SDK_DIST", "../../js-sdk/dist/browser.js")
FORCE_WS = env("FORCE_WS", "") in ("1", "true", "yes")
WS_ONLY = env("WS_ONLY", "") in ("1", "true", "yes")
if FORCE_WS and not WS_ONLY:
    # CEKI_FORCE_WS is read from process.env, which does not exist in the
    # browser bundle — the flag never did anything there. WS_ONLY is the one
    # that actually disables P2P; treat the old name as an alias.
    print("[warn] FORCE_WS has no effect in the browser bundle — use WS_ONLY=1")
    WS_ONLY = True
CAPTURE_MS = int(env("CAPTURE_MS", "8000"))
HEADED = env("HEADED", "") != ""

if not TOKEN or not API or not RELAY:
    print("FATAL: USER_TOKEN, CEKI_API_URL, CEKI_RELAY_URL must be set")
    sys.exit(2)

# Runs in-page. Collects screencastFrame events both via the public onEvent
# surface and by tapping the raw WS message stream, so a regression in either
# routing layer is visible.
PAGE_SCRIPT = r"""
(async () => {
  const out = { frames: [], dcFrames: [], rawFrames: 0, wsTypes: {}, errors: [] };

  const token = __TOKEN__;
  const t0 = Date.now();
  const client = await CekiSDK.Client.create(token, { relayUrl: __RELAY__, apiUrl: __API__ });
  out.clientCreatedMs = Date.now() - t0;
  // WS_ONLY=1: don't even attempt P2P. The relay flags a renter as P2P as
  // soon as it sends signaling (browser-relay src/ws/signaling.ts:240), and
  // src/sessions/cdp.ts then drops EVERY cdp_event for that renter — which is
  // exactly the frame path this branch added. Keeping the renter off the
  // signaling path is the scenario the fallback is meant for.
  if (__WS_ONLY__) client._p2pEnabled = false;

  // Tap every inbound relay message to see what the extension actually sends.
  // _ws is private in TS but a plain JS field at runtime; the handler is
  // _handleMessage(raw). Wrapping it keeps the SDK's own routing intact.
  const tapWs = () => {
    const sock = client._ws;
    if (!sock || sock.__cekiTapped) return false;
    sock.__cekiTapped = true;
    const seen = new Set();
    const orig = client._handleMessage.bind(client);
    client._handleMessage = function (data) {
      try {
        const m = typeof data === 'string' ? JSON.parse(data) : null;
        if (m && m.type) {
          out.wsTypes[m.type] = (out.wsTypes[m.type] || 0) + 1;
          // Count each real frame once (the SDK may route it twice).
          const key = m.type + '|' + (m.method || '') + '|' + (m.id ?? '') + '|' + (m.session_id ?? '');
          if (m.type === 'cdp_event' && m.method === 'Page.screencastFrame' && !seen.has(key)) {
            seen.add(key);
            out.rawFrames++;
            const d = (m.params && m.params.data) || '';
            if (out.rawHead === undefined) {
              out.rawHead = d.slice(0, 12);
              out.rawLen = d.length;
              out.rawParams = JSON.stringify(m.params && m.params.metadata).slice(0, 200);
            }
          }
        }
      } catch (e) {}
      return orig(data);
    };
    return true;
  };
  out.wsTapped = tapWs() || (client._ws && client._ws.__cekiTapped === true);

  const b = await client.rent(__BROWSER_ID__, {});
  out.sessionId = b.sessionId;
  out.rentMs = Date.now() - t0;

  // Public event surface — what the web front renders from.
  const onFrame = (method, params) => {
    if (method !== 'Page.screencastFrame') return;
    const d = (params && params.data) || '';
    out.frames.push({
      len: d.length,
      head: d.slice(0, 12),
      w: params && params.metadata && params.metadata.deviceWidth,
      h: params && params.metadata && params.metadata.deviceHeight,
      sid: params && params.sessionId,
    });
  };
  if (typeof b.onEvent === 'function') b.onEvent(onFrame);
  if (typeof b.on === 'function') { try { b.on('event', onFrame); } catch (e) {} }

  // Frames that travel the P2P capture DataChannel arrive as `video-frame`
  // messages, not as CDP `Page.screencastFrame` events. The public surface is
  // `onCaptureFrame`. Without this a session whose P2P is healthy reports
  // "0 frames" — the script only looked at the WS path by definition.
  const onDcFrame = (msg) => {
    const d = (msg && msg.data) || '';
    out.dcFrames.push({
      len: d.length,
      head: d.slice(0, 12),
      w: msg && msg.width,
      h: msg && msg.height,
      sid: 'dc',
    });
  };
  if (typeof b.onCaptureFrame === 'function') {
    try { b.onCaptureFrame(onDcFrame); } catch (e) { out.errors.push('onCaptureFrame: ' + String(e.message || e)); }
  }

  // Navigate first: a black NTP and a real page must be distinguishable.
  try { await b.navigate('data:text/html,<body style="background:%23ff0000">SCREENCAST CHECK</body>', 30000); out.navigateOk = true; }
  catch (e) { out.errors.push('navigate: ' + String(e.message || e)); }

  let startOk = false, startErr = null;
  try {
    const r = await b.send({ method: 'Page.startScreencast', params: { format: 'jpeg', quality: 70, maxWidth: 800, maxHeight: 600, maxFrameRate: 5 } }, 20000);
    startOk = true;
    out.startResult = JSON.stringify(r).slice(0, 200);
  } catch (e) { startErr = String(e.message || e); out.errors.push('startScreencast: ' + startErr); }
  out.startOk = startOk;

  await new Promise(r => setTimeout(r, __CAPTURE_MS__));
  out.framesDuringCapture = out.frames.length;
  out.rawFramesDuringCapture = out.rawFrames;

  try {
    await b.send({ method: 'Page.stopScreencast', params: {} }, 20000);
    out.stopOk = true;
  } catch (e) { out.errors.push('stopScreencast: ' + String(e.message || e)); }

  const afterStop = out.frames.length;
  await new Promise(r => setTimeout(r, 3000));
  out.framesAfterStop = out.frames.length - afterStop;

  // Context-menu / wheel / key: prove the WS frame path coexists with input.
  try { await b.scroll(0, 200); out.scrollOk = true; } catch (e) { out.errors.push('scroll: ' + String(e.message||e)); }

  // Second start must work after stop (a renter that toggles the canvas).
  try {
    await b.send({ method: 'Page.startScreencast', params: { format: 'jpeg', quality: 80, maxWidth: 640, maxHeight: 480, maxFrameRate: 2 } }, 20000);
    await new Promise(r => setTimeout(r, 4000));
    out.framesSecondStart = out.frames.length - afterStop;
    await b.send({ method: 'Page.stopScreencast', params: {} }, 20000);
  } catch (e) { out.errors.push('restart: ' + String(e.message||e)); }

  // Which transport actually carried the frames. The capture channel
  // (ceki-capture) carries video; the command channel (ceki-cmd) carries
  // CDP. They open independently, so reporting cmdDcOpen here labelled a
  // P2P-delivering session as "no P2P" — check both, and say which.
  //
  // Per-session transports live in `_p2pSessions` / `_p2pLast` and are read
  // through `p2pFor(sessionId)`; the old single `client._p2p` field is gone,
  // so reading it made both flags false on a session that had P2P up.
  const t = typeof client.p2pFor === 'function' && out.sessionId
    ? client.p2pFor(String(out.sessionId))
    : (client._p2p ?? null);
  out.p2pCmdDcOpen = !!(t && t.cmdDcOpen);
  out.p2pCaptureDcOpen = !!(t && t.captureDcOpen);
  out.p2pDcOpen = out.p2pCaptureDcOpen;
  try { await b.close(); } catch (e) {}
  try { await client.close(); } catch (e) {}
  return out;
})()
"""


async def main() -> int:
    with open(SDK, encoding="utf-8") as f:
        bundle = f.read()
    bundle += (
        "\n globalThis.CekiSDK = { connectAsUserSession, Client, Browser,"
        " WebRTCTransport, CaptureChunkReassembler };\n"
    )

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=not HEADED)
        page = await browser.new_page()
        # The SDK logs its P2P state under `[p2p-diag]`, but its *failures*
        # come out as `p2p: ...` warnings without that tag (e.g.
        # "p2p: setRemoteDescription failed:"). Filtering on the tag alone hid
        # exactly the messages that explain a dead channel.
        p2p_log: list[str] = []

        def _on_console(msg) -> None:
            text = msg.text
            if 'p2p-diag' in text or text.lower().startswith('p2p:') or 'datachannel' in text.lower():
                p2p_log.append(text)

        page.on('console', _on_console)
        await page.add_script_tag(content=bundle, type="module")
        await page.wait_for_function(
            "() => globalThis.CekiSDK && typeof CekiSDK.Client.create === 'function'",
            timeout=20000,
        )
        src = (
            PAGE_SCRIPT.replace("__TOKEN__", json.dumps(TOKEN))
            .replace("__API__", json.dumps(API))
            .replace("__RELAY__", json.dumps(RELAY))
            .replace("__BROWSER_ID__", str(BROWSER_ID))
            .replace("__CAPTURE_MS__", str(CAPTURE_MS))
            .replace("__WS_ONLY__", "true" if WS_ONLY else "false")
        )
        res = await asyncio.wait_for(page.evaluate(f"() => {src}"), timeout=CAPTURE_MS + 240)
        res["p2pLog"] = p2p_log[-40:]
        await browser.close()

    frames = res.get("frames") or []
    dc_frames = res.get("dcFrames") or []
    print(json.dumps({k: v for k, v in res.items() if k != "frames"}, ensure_ascii=False, indent=2))
    print(f"frames via WS: {len(frames)}  |  frames via P2P DC: {len(dc_frames)}")
    # Renter-side P2P timeline. Present even on PASS — it is how you tell a
    # working DC path from a WS fallback that happened to carry the frames.
    p2p_log = res.get("p2pLog") or []
    if p2p_log:
        print(f"\n--- renter p2p log ({len(p2p_log)} lines) ---")
        for line in p2p_log:
            print(" ", line)
    if frames:
        print("first frame:", {k: v for k, v in frames[0].items() if k != 'head'}, "head=", frames[0].get("head"))

    problems = []
    if not res.get("startOk"):
        problems.append("Page.startScreencast failed")
    # A frame may reach the renter by either transport: WS (the path this
    # script exercises when P2P never opens) or the P2P capture DC. P2P being
    # up is a valid outcome — counting only WS frames reported FAIL on a
    # working session.
    all_frames = frames + dc_frames
    if not all_frames:
        problems.append("no screencast frame reached the renter (neither WS nor P2P DC)")
    else:
        # JPEG magic = /9j/ , PNG magic = iVBORw
        heads = {f.get("head", "")[:4] for f in all_frames}
        if not any(h.startswith("/9j/") or h.startswith("iVBORw") for h in heads):
            problems.append(f"frames are not JPEG/PNG (heads={sorted(heads)})")
        if any(f.get("len", 0) < 1000 for f in all_frames):
            problems.append("some frames are suspiciously small (<1000 chars)")
    if res.get("framesAfterStop", 0) > 0:
        problems.append(f"frames kept flowing after Page.stopScreencast ({res['framesAfterStop']})")

    if problems:
        print("\nVERDICT: FAIL")
        for p in problems:
            print(" -", p)
        return 1
    print("\nVERDICT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
