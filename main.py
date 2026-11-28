import asyncio
import json
from urllib.parse import urlparse

import aiohttp
import decky

# Decky (and Steam's CEF) expose the remote debugger here.
CDP_LIST_URL = "http://127.0.0.1:8080/json"

# Targets that belong to Steam itself and must never be touched.
IGNORED_PREFIXES = (
    "https://steamloopback.host",
    "http://steamloopback.host",
    "devtools://",
    "chrome-extension://",
    "chrome://",
)

STYLE_ID = "__decky_pip_opacity"


def _site(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    return ".".join(host.split(".")[-2:])


def _apply_script(percent: int) -> str:
    return """(function () {
  var css = 'html{opacity:%s !important;background:transparent !important}';
  function apply() {
    var parent = document.head || document.documentElement;
    if (!parent) return false;
    var el = document.getElementById('%s');
    if (!el) { el = document.createElement('style'); el.id = '%s'; parent.appendChild(el); }
    el.textContent = css;
    return true;
  }
  if (!apply()) {
    var mo = new MutationObserver(function () { if (apply()) mo.disconnect(); });
    mo.observe(document, { childList: true, subtree: true });
  }
})();""" % (percent / 100.0, STYLE_ID, STYLE_ID)


RESET_SCRIPT = """(function () {
  var el = document.getElementById('%s');
  if (el) el.remove();
})();""" % STYLE_ID


class Plugin:
    async def _main(self):
        self.opacity = 100  # percent
        self.url = ""
        self.wake = asyncio.Event()
        self.task = asyncio.get_event_loop().create_task(self._run())

    async def _unload(self):
        self.task.cancel()

    # ---- called from the frontend ----------------------------------------

    async def set_opacity(self, opacity: int, url: str = ""):
        self.opacity = max(10, min(100, int(opacity)))
        self.url = url or ""
        self.wake.set()

    # ---- background worker ------------------------------------------------

    async def _run(self):
        session = None
        async with aiohttp.ClientSession() as http:
            try:
                while True:
                    try:
                        session = await self._tick(http, session)
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        decky.logger.error(f"pip opacity: {e!r}")
                        await self._close(session)
                        session = None

                    idle = session is None and self.opacity >= 100
                    try:
                        await asyncio.wait_for(self.wake.wait(), timeout=None if idle else 1.0)
                    except asyncio.TimeoutError:
                        pass
                    self.wake.clear()
            finally:
                await self._close(session)

    async def _tick(self, http, session):
        want = self.opacity

        if want >= 100:
            if session:
                await self._reset(session)
            return None

        targets = await self._targets(http)

        if session and (session["ws"].closed or not any(t["id"] == session["target_id"] for t in targets)):
            await self._close(session)
            session = None

        if session is None:
            target = self._pick(targets)
            if target is None:
                return None
            ws = await http.ws_connect(target["webSocketDebuggerUrl"], max_msg_size=0)
            session = {"ws": ws, "target_id": target["id"], "script_id": None, "applied": None, "n": 0}
            await self._rpc(session, "Emulation.setDefaultBackgroundColorOverride",
                            {"color": {"r": 0, "g": 0, "b": 0, "a": 0}})

        if session["applied"] != want:
            if session["script_id"]:
                await self._rpc(session, "Page.removeScriptToEvaluateOnNewDocument",
                                {"identifier": session["script_id"]})
            source = _apply_script(want)
            res = await self._rpc(session, "Page.addScriptToEvaluateOnNewDocument", {"source": source})
            session["script_id"] = res.get("identifier")
            await self._rpc(session, "Runtime.evaluate", {"expression": source})
            session["applied"] = want

        return session

    async def _targets(self, http):
        async with http.get(CDP_LIST_URL, timeout=aiohttp.ClientTimeout(total=3)) as resp:
            return await resp.json(content_type=None)

    def _pick(self, targets):
        pages = [
            t for t in targets
            if t.get("type") == "page"
            and t.get("webSocketDebuggerUrl")
            and not t.get("url", "").startswith(IGNORED_PREFIXES)
        ]
        site = _site(self.url)
        if site:
            matches = [t for t in pages if _site(t.get("url", "")) == site]
            if matches:
                return matches[0]
        return pages[0] if len(pages) == 1 else None

    async def _rpc(self, session, method, params=None):
        session["n"] += 1
        mid = session["n"]
        ws = session["ws"]
        await ws.send_json({"id": mid, "method": method, "params": params or {}})
        while True:
            msg = await asyncio.wait_for(ws.receive(), timeout=5)
            if msg.type != aiohttp.WSMsgType.TEXT:
                raise ConnectionError("debugger connection closed")
            data = json.loads(msg.data)
            if data.get("id") == mid:
                if "error" in data:
                    raise RuntimeError(f"{method}: {data['error']}")
                return data.get("result", {})

    async def _reset(self, session):
        try:
            if session["script_id"]:
                await self._rpc(session, "Page.removeScriptToEvaluateOnNewDocument",
                                {"identifier": session["script_id"]})
            await self._rpc(session, "Runtime.evaluate", {"expression": RESET_SCRIPT})
            await self._rpc(session, "Emulation.setDefaultBackgroundColorOverride", {})
        except Exception as e:
            decky.logger.warning(f"pip opacity reset: {e!r}")
        await self._close(session)

    async def _close(self, session):
        if session and not session["ws"].closed:
            try:
                await session["ws"].close()
            except Exception:
                pass
