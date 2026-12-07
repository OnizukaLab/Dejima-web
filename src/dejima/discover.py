"""Read-only UI discovery (Phase 5).

Opens a *headed* browser with the persistent local profile. The user logs in
by hand (no credentials pass through this tool) and navigates to the screen
of interest; on Enter the tool saves, under the local state directory only:

* the ARIA snapshot (roles + accessible names) of the page,
* a structural summary: counts of roles, labelled inputs, test ids and
  ``data-*`` attribute names — *no* cell texts.

Nothing is written to the shared folder and nothing is printed except counts
and the output path, so personal data on the screen does not leave the PC
(and does not enter an LLM context if an assistant runs the command).
Turning the observations into a manifest is a separate, reviewed step; the
saved files must be anonymised before they are shared.
"""
from __future__ import annotations

import json
from pathlib import Path

from .adapter import Context, now
from .dsl import Project, substitute

_SUMMARY_JS = """
() => {
  const count = (arr) => arr.reduce((m, k) => (m[k] = (m[k] || 0) + 1, m), {});
  const all = Array.from(document.querySelectorAll('*'));
  const roles = all.map(e => e.getAttribute('role') || e.tagName.toLowerCase())
                   .filter(r => ['button','a','link','input','select','textarea','table','tr','li','form',
                                 'dialog','menu','menuitem','tab','grid','row','gridcell','status','alert'].includes(r));
  const dataAttrs = all.flatMap(e => Array.from(e.attributes).map(a => a.name).filter(n => n.startsWith('data-')));
  const testids = all.map(e => e.getAttribute('data-testid')).filter(Boolean);
  return {
    url_path: location.pathname,
    element_counts: count(roles),
    data_attribute_names: count(dataAttrs),
    distinct_testids: Array.from(new Set(testids)).length,
    labelled_inputs: document.querySelectorAll('input[aria-label], input[id]').length,
    iframes: document.querySelectorAll('iframe').length,
  };
}
"""


class DiscoveryError(Exception):
    pass


def discovery_url(proj: Project, view: str, params: dict) -> str:
    if view not in proj.views:
        raise DiscoveryError(f"unknown view {view}")
    v = proj.views[view]
    page_ref = next((s.page_ref for s in v.read.steps if s.page_ref), None)
    if not page_ref or not v.manifest:
        raise DiscoveryError("view has no page to discover")
    try:
        return substitute(proj.manifests[v.manifest].pages[page_ref].url, params)
    except KeyError as e:
        raise DiscoveryError(f"parameter ${{{e.args[0]}}} not set (params.yaml / DEJIMA_PARAM_{e.args[0]})") from None


def discover(proj: Project, view: str, home: Path, page_url: str | None = None, *, config_dir: Path | None = None,
             params: dict | None = None, headless: bool = False, wait=input) -> int:
    from .cli import load_params

    if params is None:
        params = load_params(home, config_dir)
    if page_url is None:
        try:
            page_url = discovery_url(proj, view, params)
        except DiscoveryError as e:
            print(e)
            return 2
    out_dir = home / "discovery"
    out_dir.mkdir(parents=True, exist_ok=True)
    ctx = Context(params=params, state_dir=home, headless=headless, browser_profile=home / "browser-profile",
                  timeout_ms=60000)
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        bctx = pw.chromium.launch_persistent_context(str(ctx.browser_profile), headless=ctx.headless)
        page = bctx.pages[0] if bctx.pages else bctx.new_page()
        page.goto(page_url)
        print("A browser window was opened (read-only discovery).")
        print("1) Log in yourself if needed.  2) Navigate to the screen for view", view)
        print("3) Do NOT click save/submit/finalize.  4) Press Enter here to capture; type q + Enter to abort.")
        if wait().strip().lower() == "q":
            bctx.close()
            return 1
        stamp = now().strftime("%Y%m%dT%H%M%S")
        base = out_dir / f"{view}-{stamp}"
        aria = page.locator("body").aria_snapshot()
        summary = page.evaluate(_SUMMARY_JS)
        base.with_suffix(".aria.yaml").write_text(aria, encoding="utf-8")
        base.with_suffix(".summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
        bctx.close()
    print(f"saved locally: {base}.aria.yaml / .summary.json  (contains on-screen data: anonymise before sharing)")
    print("element counts:", json.dumps(summary["element_counts"]))
    return 0
